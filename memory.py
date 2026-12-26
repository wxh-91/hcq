import json
import os
import threading
import logging
import sqlite3
import hashlib
import uuid
from datetime import datetime
from dataclasses import dataclass, asdict, field
from cl import MEMORY_FILE, DEFAULT_ADMIN

from memory_record import (
    DECAY_HALF_LIFE_DAYS, DORMANT_THRESHOLD, FORGET_THRESHOLD, CLEANUP_GRACE_DAYS, ACCESS_BOOST, INITIAL_CONFIDENCE, MAX_CONFIDENCE, MemoryRecord,
)

logger = logging.getLogger(__name__)
from config_center import get_config

DEFAULT_MEMORY = {
    "admin_list": [DEFAULT_ADMIN],
    "group_chat_enabled": False,
    "admin_mode": False,
    "news_count": 0,
    "news_history": [],
    "news_enabled": True,
    "last_talk": "",
}

PROFILE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "profile.md")


def load_profile() -> str:
    """读取 profile.md，返回全文（去掉首尾空白）。文件缺失或读取失败返回空字符串。"""
    try:
        with open(PROFILE_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        logger.warning(f"profile.md 不存在: {PROFILE_FILE}")
        return ""
    except IOError as e:
        logger.error(f"读取 profile.md 失败: {e}", exc_info=True)
        return ""


class Memory:
    _instance = None
    _file_lock = threading.Lock()
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._data = None
        return cls._instance
    
    def load(self):
        if self._data is not None:
            return self._data
        with self._file_lock:
            try:
                with open(MEMORY_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
            except (FileNotFoundError, json.JSONDecodeError):
                data = DEFAULT_MEMORY.copy()
            # 补全缺失字段
            for k, v in DEFAULT_MEMORY.items():
                if k not in data:
                    data[k] = v
            self._data = data
            return data
    
    def save(self, data=None):
        if data is None:
            data = self._data
        if data is None:
            data = DEFAULT_MEMORY.copy()
        with self._file_lock:
            tmp_file = MEMORY_FILE + '.tmp'
            try:
                with open(tmp_file, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                os.replace(tmp_file, MEMORY_FILE)
                self._data = data
            except Exception as e:
                # 写入失败时清理临时文件
                if os.path.exists(tmp_file):
                    try:
                        os.remove(tmp_file)
                    except OSError:
                        pass
                logger.error(f"保存 memory 数据失败: {e}", exc_info=True)
                raise RuntimeError(f"保存数据失败: {str(e)}")

    def reload(self):
        self._data = None
        return self.load()
    
    def get(self, key, default=None):
        return self.load().get(key, default)
    
    def set(self, key, value):
        data = self.load()
        data[key] = value
        # 保护管理员列表
        if key == "admin_list":
            if DEFAULT_ADMIN not in value:
                value.append(DEFAULT_ADMIN)
                data[key] = value
        self.save(data)
    
    def is_admin(self, user_id: str) -> bool:
        admins = self.get('admin_list', [])
        if not admins:
            return str(user_id) == DEFAULT_ADMIN
        return str(user_id) in admins
    
    def is_admin_mode(self) -> bool:
        return self.get('admin_mode', False)

    # ========== 长期记忆生命周期辅助方法 ==========
    def _now_str(self) -> str:
        return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")

    def _migrate_memories(self, raw_list: list) -> list:
        """兼容旧格式：纯字符串 → MemoryRecord 字典；已是字典则补全字段"""
        now = self._now_str()
        result = []
        for item in raw_list:
            if isinstance(item, str):
                result.append(MemoryRecord.from_legacy(item, now).to_dict())
            elif isinstance(item, dict) and "content" in item:
                item.setdefault("created_at", now)
                item.setdefault("last_accessed_at", item["created_at"])
                item.setdefault("access_count", 0)
                item.setdefault("confidence", INITIAL_CONFIDENCE)
                item.setdefault("status", "active")
                item.setdefault("kind", "fact")
                item.setdefault("source", "legacy")
                item.setdefault("updated_at", item["created_at"])
                item.setdefault("supersedes", "")
                if not item.get("id"):
                    item["id"] = "m_" + hashlib.sha1(
                        (str(item["content"]) + "|" + str(item["created_at"])).encode("utf-8")
                    ).hexdigest()[:16]
                result.append(item)
        return result

    def _apply_decay(self, records: list) -> list:
        """对每条记录应用指数时间衰减，并更新 status"""
        now = datetime.now()
        for r in records:
            if r.get("status") == "superseded":
                continue
            try:
                last = datetime.fromisoformat(r["last_accessed_at"])
            except (ValueError, TypeError, KeyError):
                last = now
            days = (now - last).total_seconds() / 86400.0
            if days <= 0:
                continue
            factor = 0.5 ** (days / DECAY_HALF_LIFE_DAYS)
            r["confidence"] = round(r.get("confidence", INITIAL_CONFIDENCE) * factor, 4)
            if r["confidence"] < FORGET_THRESHOLD:
                r["status"] = "fading"
            elif r["confidence"] < DORMANT_THRESHOLD:
                r["status"] = "dormant"
            else:
                r["status"] = "active"
        return records

    def _cleanup_forgotten(self, records: list) -> list:
        """物理删除 fading 状态且超过 grace 期的记录"""
        now = datetime.now()
        kept = []
        for r in records:
            if r.get("status") == "fading":
                try:
                    last = datetime.fromisoformat(r["last_accessed_at"])
                    if (now - last).days > CLEANUP_GRACE_DAYS:
                        continue
                except (ValueError, TypeError, KeyError):
                    pass
            kept.append(r)
        return kept

    # ========== 长期记忆相关 ==========
    def add_memory(self, memory_text: str, kind: str = "fact",
                   source: str = "manual", supersedes: str = "",
                   state_text: str = "", tags=None, importance: float = 0.5,
                   fingerprint: str = "", meta=None) -> str:
        """新增或更新长期记忆；显式取代旧条时保留旧条，不做静默覆盖。

        统一汇入层会传入 state_text/tags/importance/fingerprint；旧的直接调用
        方式保持兼容，缺省字段使用默认值。
        """
        text = str(memory_text or "").strip()
        if not text:
            raise ValueError("记忆内容不能为空")
        kind = str(kind or "fact").strip().lower()
        if kind not in {"fact", "preference", "sop", "lesson", "event", "state"}:
            raise ValueError("未知记忆类型: " + kind)
        state_text = str(state_text or "").strip()
        tags = list(tags or [])
        try:
            importance = max(0.0, min(1.0, float(importance)))
        except Exception:
            importance = 0.5
        meta_dict = dict(meta or {})
        raw_archive_id = str(meta_dict.get("raw_archive_id") or "").strip()
        if raw_archive_id:
            raw_ids = list(meta_dict.get("raw_archive_ids") or [])
            if raw_archive_id not in raw_ids:
                raw_ids.append(raw_archive_id)
            meta_dict["raw_archive_ids"] = raw_ids
        raw = self.get('memories', [])
        records = self._migrate_memories(raw)
        records = self._apply_decay(records)
        records = self._cleanup_forgotten(records)
        now = self._now_str()
        normalized = " ".join(text.split())
        incoming_fp = str(fingerprint or "").strip()
        try:
            from memory_unify import fingerprint as _fp_fn, semantic_key, similarity_metrics
            if not incoming_fp:
                incoming_fp = _fp_fn(normalized)
        except Exception:
            _fp_fn = semantic_key = similarity_metrics = None

        # 完全相同或高度相近的有效记忆只刷新/合并，不制造重复条目。
        if not supersedes:
            for r in records:
                if r.get("status") == "superseded":
                    continue
                old_content = " ".join(str(r.get("content") or "").split())
                exact = old_content == normalized
                same = exact
                jaccard = containment = 0.0
                if not same and semantic_key is not None:
                    try:
                        if semantic_key(old_content) == semantic_key(normalized):
                            same = True
                        else:
                            jaccard, containment = similarity_metrics(old_content, normalized)
                            shorter = min(len(old_content), len(normalized))
                            longer = max(len(old_content), len(normalized))
                            same = (jaccard >= 0.72 or
                                    (containment >= 0.90 and longer and (longer - shorter) / longer <= 0.25))
                    except Exception:
                        same = False
                if same:
                    r.update({
                        "kind": kind, "source": str(source or "manual"),
                        "updated_at": now, "last_accessed_at": now,
                        "status": "active", "confidence": INITIAL_CONFIDENCE,
                        "state_text": state_text or str(r.get("state_text") or ""),
                        "tags": sorted(set(list(r.get("tags") or []) + tags)),
                        "importance": max(float(r.get("importance") or 0.5), importance),
                        "fingerprint": incoming_fp or str(r.get("fingerprint") or ""),
                    })
                    if meta_dict:
                        merged_meta = dict(r.get("meta") or {})
                        old_ids = list(merged_meta.get("raw_archive_ids") or [])
                        legacy_id = str(merged_meta.get("raw_archive_id") or "").strip()
                        if legacy_id and legacy_id not in old_ids:
                            old_ids.append(legacy_id)
                        for aid in meta_dict.get("raw_archive_ids") or []:
                            if aid and aid not in old_ids:
                                old_ids.append(aid)
                        merged_meta.update(meta_dict)
                        if old_ids:
                            merged_meta["raw_archive_ids"] = old_ids
                        r["meta"] = merged_meta
                    self.set('memories', records)
                    return (f"已更新记忆：{old_content}（id={r.get('id', '')}）" if exact
                            else f"已合并记忆：{old_content}（id={r.get('id', '')}）")

        if supersedes:
            old = next((r for r in records if r.get("id") == supersedes), None)
            if old is None:
                raise ValueError("要被取代的记忆不存在: " + supersedes)
            if old.get("status") == "superseded":
                raise ValueError("该记忆已被取代: " + supersedes)
            old["status"] = "superseded"
            old["updated_at"] = now

        record_id = "m_" + uuid.uuid4().hex[:16]
        records.append(MemoryRecord(
            content=text,
            created_at=now,
            last_accessed_at=now,
            id=record_id,
            kind=kind,
            source=str(source or "manual"),
            updated_at=now,
            supersedes=supersedes,
            state_text=state_text,
            tags=tags,
            importance=importance,
            fingerprint=incoming_fp,
            meta=meta_dict,
        ).to_dict())
        # 上限只约束未取代记录；被取代的历史链始终保留。
        _max_records = get_config("MAX_MEMORY_RECORDS", 100)
        current = [r for r in records if r.get("status") != "superseded"]
        excess = max(0, len(current) - _max_records)
        if excess:
            remove_ids = {id(r) for r in current[:excess]}
            records = [r for r in records if id(r) not in remove_ids]
        self.set('memories', records)
        return f"已记住：{text}（id={record_id}）"

    def search_memory_records(self, query: str, kinds=None,
                              include_superseded: bool = False) -> list[dict]:
        """按关键词召回结构化记录；默认排除已被取代的旧结论。"""
        raw = self.get('memories', [])
        if not raw:
            return []
        records = self._migrate_memories(raw)
        records = self._apply_decay(records)
        records = self._cleanup_forgotten(records)

        import re
        keywords = re.split(r'[\s，。、！？,;.!?\s]+', query)
        keywords = [kw for kw in keywords if len(kw) >= 2]
        if not keywords:
            self.set('memories', records)
            return []

        allowed = {str(k) for k in kinds} if kinds else None
        now_str = self._now_str()
        matched = []
        scored = []
        for r in records:
            if not include_superseded and r.get("status") == "superseded":
                continue
            if allowed is not None and r.get("kind") not in allowed:
                continue
            content = str(r.get("content", "") or "")
            state_text = str(r.get("state_text", "") or "")
            haystack = content + " " + state_text
            keyword_hit = any(kw in haystack for kw in keywords)
            semantic_score = 0.0
            if not keyword_hit:
                try:
                    from memory_unify import similarity_metrics
                    jaccard, containment = similarity_metrics(query, haystack)
                    if containment >= 0.25 and jaccard >= 0.02:
                        semantic_score = 0.5 + containment
                    elif jaccard >= 0.08:
                        semantic_score = jaccard
                except Exception:
                    semantic_score = 0.0
            if not keyword_hit and semantic_score <= 0.0:
                continue
            if r.get("status") != "superseded":
                r["access_count"] = r.get("access_count", 0) + 1
                r["last_accessed_at"] = now_str
                r["confidence"] = min(
                    MAX_CONFIDENCE,
                    r.get("confidence", INITIAL_CONFIDENCE) + ACCESS_BOOST
                )
                if r.get("status") in ("dormant", "fading"):
                    r["status"] = "active"
            matched.append(r)
            scored.append((1.0 if keyword_hit else semantic_score, r))

        self.set('memories', records)
        if scored:
            scored.sort(
                key=lambda item: (item[0], item[1].get("confidence", 0.0),
                                   item[1].get("importance", 0.5),
                                   item[1].get("access_count", 0)),
                reverse=True,
            )
            matched = [r for _, r in scored]
        return matched

    def search_memories(self, query: str, kinds=None,
                        include_superseded: bool = False) -> list[str]:
        """兼容旧调用：返回正文；需要 id/类型时用 search_memory_records。"""
        return [r.get("content", "") for r in self.search_memory_records(
            query, kinds=kinds, include_superseded=include_superseded,
        )]

    def get_current_states(self, limit: int = 8) -> list[str]:
        """返回统一记忆中的当前现状（人格/经历叙事的归一结果）。"""
        raw = self.get('memories', [])
        if not raw:
            return []
        records = self._cleanup_forgotten(self._apply_decay(self._migrate_memories(raw)))
        states = [
            r for r in records
            if r.get("status") not in ("superseded", "fading")
            and (r.get("state_text") or r.get("kind") == "state")
        ]
        states.sort(
            key=lambda r: (float(r.get("importance") or 0.5),
                           float(r.get("confidence") or 0.0),
                           int(r.get("access_count") or 0)),
            reverse=True,
        )
        out = []
        for r in states:
            text = str(r.get("state_text") or r.get("content") or "").strip()
            if text and text not in out:
                out.append(text)
            if len(out) >= max(1, int(limit or 8)):
                break
        return out

    def forget_memory(self, keyword: str) -> str:
        """删除包含关键词的记忆（模糊匹配）"""
        raw = self.get('memories', [])
        if not raw:
            return "当前没有记忆可删除"
        records = self._migrate_memories(raw)
        original_len = len(records)
        new_records = [r for r in records if keyword not in r.get("content", "")]
        if len(new_records) == original_len:
            return f"未找到包含「{keyword}」的记忆"
        self.set('memories', new_records)
        return f"已删除包含「{keyword}」的记忆"

from knowledge_db import KnowledgeDB

knowledge_db = KnowledgeDB()
