# -*- coding: utf-8 -*-
"""主记忆统一汇入策略层（2026-12-25 口径）。

用户 2026-12-25 最终裁定：
- 取消记忆写入审批：工作记忆与娱乐/主人 QQ 记忆统一汇入同一个记忆点；
- 汇入前做统一处理（归一化、低价值过滤、去重合并、人格叙事转“现状”、标签/重要度）；
- 群聊他人、其他用户私聊仍不得写入主人主记忆（取消审批不等于开放所有来源）。

入口约束：
- 所有运行时长期记忆写入应经 ``submit_memory_write``；
- ``Memory.add_memory`` 为底层落盘接口；
- 旧 ``workspace/memory_approvals/requests`` 仅作历史记录读取与兼容，不再生成新审批单。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

try:  # Linux / WSL
    import fcntl  # type: ignore
except Exception:  # pragma: no cover
    fcntl = None

from memory_unify import VALID_KINDS, process_memory
from memory_raw_archive import archive_submission, archive_summary, finalize_submission

logger = logging.getLogger("memory_policy")

_SANDBOX_PREFIX = "test_sandbox_123_"
_OWNER_FALLBACK = "1556998894"
_REQUESTS_DIR = Path("workspace") / "memory_approvals" / "requests"


def _root(root: Optional[Any] = None) -> Path:
    if root is not None:
        return Path(root)
    env = str(os.environ.get("PROJECT_ROOT") or "").strip()
    return Path(env) if env else Path(__file__).resolve().parent


def _requests_dir(root: Optional[Any] = None) -> Path:
    path = _root(root) / _REQUESTS_DIR
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    return path


def _owner_qq() -> str:
    env = str(os.environ.get("HCQ_OWNER_QQ") or "").strip()
    if env:
        return env
    try:
        from cl import DEFAULT_ADMIN
        return str(DEFAULT_ADMIN or _OWNER_FALLBACK).strip()
    except Exception:
        return _OWNER_FALLBACK


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _safe_request_id(request_id: str) -> str:
    rid = str(request_id or "").strip()
    if not rid or any(ch in rid for ch in ("/", "\\", "..")) or len(rid) > 96:
        raise ValueError("无效的审批编号")
    return rid


def classify_session(session_id: Any) -> str:
    """把会话键归类为 qq_owner / qq_other / qq_group / work。

    兼容 QQ Bridge 经 /api/model_chat 传入的实际键形态：
    private_test_sandbox_123_qq:<QQ>、private_qq:<QQ>、private_<QQ>、
    group_<群号>_qq_group:<群号>:user:<QQ> 等。
    """
    raw = str(session_id or "").strip()
    if not raw:
        return "work"
    if raw.startswith("group_") or "qq_group:" in raw:
        return "qq_group"
    s = raw
    changed = True
    while changed:
        changed = False
        for prefix in ("private_", _SANDBOX_PREFIX):
            if s.startswith(prefix):
                s = s[len(prefix):]
                changed = True
    owner = _owner_qq()
    if s.startswith("qq:"):
        qq = s[3:].split(":", 1)[0].strip()
        return "qq_owner" if qq and qq == owner else "qq_other"
    if s.isdigit():
        return "qq_owner" if s == owner else "qq_other"
    return "work"


def _audit(*, action: str, actor: str, decision: str, reason: str = "",
           meta: Optional[Dict[str, Any]] = None, root: Optional[Any] = None) -> None:
    try:
        from governance.evidence import append_event
        append_event(
            kind="memory_write",
            action=action,
            actor=actor,
            capability="main_memory",
            decision=decision,
            reason=reason,
            meta=meta or {},
            root=_root(root),
        )
    except Exception as exc:  # 审计失败不阻断主写入路径，但必须留日志
        logger.warning("[memory_policy] 治理证据写入失败: %s", exc)


def _fingerprint(session_id: str, kind: str, source: str, text: str) -> str:
    raw = "\x1f".join((str(session_id), str(kind), str(source), str(text)))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


_MEMORY_ID_RE = re.compile(r"id=(m_[0-9a-f]+)")


def _classify_write_message(message: str) -> tuple:
    """从 Memory.add_memory 的返回文案识别实际操作：merged/applied 与实际动作。"""
    msg = str(message or "")
    if msg.startswith("已合并记忆"):
        return "merged", "merged_similar"
    if msg.startswith("已更新记忆"):
        return "merged", "updated_exact"
    if msg.startswith("已记住"):
        return "applied", "created"
    return "applied", "unknown"


def _memory_id_from_message(message: str) -> str:
    match = _MEMORY_ID_RE.search(str(message or ""))
    return match.group(1) if match else ""


def _request_path(request_id: str, root: Optional[Any] = None) -> Path:
    return _requests_dir(root) / (_safe_request_id(request_id) + ".json")


def submit_memory_write(session_id: Any, text: str, kind: str = "fact",
                        source: str = "manual", supersedes: str = "",
                        entry: str = "explicit", meta: Optional[Dict[str, Any]] = None,
                        root: Optional[Any] = None) -> Dict[str, Any]:
    """运行时长期记忆写入的唯一策略入口（统一汇入，无人工审批）。

    返回 dict：
    - status=applied：主人 QQ 或工作会话均直写统一记忆；
    - status=skipped：低价值内容在汇入前被过滤，不落盘；
    - status=denied：群聊/非主人 QQ 私聊，拒绝写入主人主记忆。
    """
    raw_original = str(text if text is not None else "")
    content = raw_original.strip()
    if not content:
        raise ValueError("记忆内容不能为空")
    kind_norm = str(kind or "fact").strip().lower()
    if kind_norm not in VALID_KINDS:
        raise ValueError("未知记忆类型: " + kind_norm)
    source_norm = str(source or "manual").strip() or "manual"
    entry_norm = str(entry or "explicit").strip() or "explicit"
    sid = str(session_id or "").strip()
    classification = classify_session(sid)
    base = _root(root)
    channel = str((meta or {}).get("channel") or "")
    base_meta = {"session_id": sid, "entry": entry_norm, "kind": kind_norm,
                 "source": source_norm, "channel": channel}

    if classification in ("qq_other", "qq_group"):
        _audit(action="deny", actor="system", decision="deny",
               reason="non_owner_main_memory_isolated",
               meta=dict(base_meta, classification=classification, chars=len(content)),
               root=base)
        return {"ok": False, "status": "denied", "classification": classification,
                "mode": "deny", "error": "NON_OWNER_MAIN_MEMORY_ISOLATED",
                "message": "当前会话不写入主人主记忆。", "request_id": ""}

    # 不丢原始：先在任何过滤/去重/改写之前把原文写入不可变原始归档；
    # 归档失败直接抛错，不允许绕过原始留痕继续写主记忆。
    archive_row = archive_submission(
        raw_original, session_id=sid, classification=classification,
        entry=entry_norm, kind_input=kind_norm, source=source_norm,
        channel=channel, meta=meta or {}, root=base,
    )
    archive_id = str(archive_row.get("archive_id") or "")
    if not archive_id:
        raise RuntimeError("原始记忆归档失败：未返回归档编号")
    try:
        processed = process_memory(content, kind=kind_norm, entry=entry_norm)
    except Exception:
        finalize_submission(
            archive_id, status="error", reason="process_error",
            operation="process_memory", normalized_text=content, root=base,
        )
        raise

    if processed.get("skip"):
        finalize_submission(
            archive_id, status="skipped",
            reason=str(processed.get("reason") or "low_value"),
            operation="low_value_filter",
            normalized_text=str(processed.get("content") or ""),
            fingerprint=str(processed.get("fingerprint") or ""),
            root=base,
        )
        _audit(action="skip", actor=classification, decision="skip",
               reason=str(processed.get("reason") or "low_value"),
               meta=dict(base_meta, classification=classification, chars=len(content),
                         raw_archive_id=archive_id,
                         fingerprint=processed.get("fingerprint", "")),
               root=base)
        return {"ok": True, "status": "skipped", "classification": classification,
                "mode": "unified_direct", "request_id": "",
                "raw_archive_id": archive_id,
                "message": "内容属于低价值/寒暄信息，已在汇入前过滤，不写入长期记忆。",
                "processed": processed}

    from memory import Memory
    try:
        applied_message = Memory().add_memory(
            processed["content"],
            kind=processed["kind"],
            source=source_norm,
            supersedes=supersedes,
            state_text=processed.get("state_text", ""),
            tags=processed.get("tags") or [],
            importance=processed.get("importance", 0.5),
            fingerprint=processed.get("fingerprint", ""),
            meta=dict(meta or {}, original_kind=kind_norm, entry=entry_norm,
                      channel=channel, session_id=sid,
                      raw_archive_id=archive_id,
                      raw_sha256=str(archive_row.get("raw_sha256") or "")),
        )
    except Exception:
        finalize_submission(
            archive_id, status="error", reason="store_error",
            operation="add_memory",
            normalized_text=str(processed.get("content") or ""),
            stored_kind=str(processed.get("kind") or ""),
            stored_content=str(processed.get("content") or ""),
            state_text=str(processed.get("state_text") or ""),
            fingerprint=str(processed.get("fingerprint") or ""),
            root=base,
        )
        raise

    status, operation = _classify_write_message(applied_message)
    memory_id = _memory_id_from_message(applied_message)
    operation_reason = ""
    if status == "merged":
        operation_reason = "exact_or_semantic_dedupe"
    elif processed.get("narrative"):
        operation_reason = "narrative_to_state"
        operation = "narrative_to_state_created"
    finalize_submission(
        archive_id, status=status, reason=operation_reason,
        operation=operation,
        normalized_text=str(processed.get("content") or ""),
        stored_kind=str(processed.get("kind") or ""),
        stored_content=str(processed.get("content") or ""),
        state_text=str(processed.get("state_text") or ""),
        fingerprint=str(processed.get("fingerprint") or ""),
        memory_id=(memory_id if status == "applied" else ""),
        target_memory_id=(memory_id if status == "merged" else ""),
        root=base,
    )
    _audit(action="ingest_direct", actor=("qq:%s" % _owner_qq()) if classification == "qq_owner" else classification,
           decision="allow", reason="unified_memory_no_approval",
           meta=dict(base_meta, classification=classification, chars=len(content),
                     stored_kind=processed["kind"], narrative=bool(processed.get("narrative")),
                     state_text=processed.get("state_text", ""),
                     fingerprint=processed.get("fingerprint", ""),
                     raw_archive_id=archive_id, memory_id=memory_id,
                     operation=operation),
           root=base)
    hub_result = _mirror_to_memory_hub(
        base, archive_id=archive_id, raw_original=raw_original,
        content=processed["content"], kind=processed["kind"],
        source=source_norm, session_id=sid, classification=classification,
        entry=entry_norm, channel=channel,
        state_text=str(processed.get("state_text") or ""),
        importance=float(processed.get("importance", 0.5)),
        tags=list(processed.get("tags") or []),
        fingerprint=str(processed.get("fingerprint") or ""),
        supersedes=supersedes, meta=meta,
    )
    return {"ok": True, "status": "applied", "classification": classification,
            "mode": "unified_direct", "message": applied_message, "request_id": "",
            "raw_archive_id": archive_id, "memory_id": memory_id,
            "operation": operation, "processed": processed,
            "memory_hub": hub_result}


def _mirror_to_memory_hub(base: Path, *, archive_id: str, raw_original: str,
                          content: str, kind: str, source: str, session_id: str,
                          classification: str, entry: str, channel: str,
                          state_text: str, importance: float, tags: List[str],
                          fingerprint: str, supersedes: str,
                          meta: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """兼容镜像：把已通过旧策略层处理的记忆同步写入新 memory_hub。

    新中心是独立 SQLite（不复用 memory.json 结构）；旧 Memory 继续作为兼容读路径。
    镜像失败只告警、不回滚旧写入，避免运行期因新库异常中断主流程。
    """
    if str(os.environ.get("HCQ_MEMORY_HUB_DISABLE") or "").strip().lower() in ("1", "true", "yes", "on"):
        return None
    try:
        from memory_hub.service import MemoryHub
        hub = MemoryHub(root=base)
        hub_meta = dict(meta or {})
        hub_meta["legacy_supersedes"] = str(supersedes or "")
        # 旧 supersedes 是 memory.json 的记忆 id，与新 hub 的 id 空间不通用，仅作为元信息保留。
        return hub.record(
            content, kind=kind, source=source, session_id=session_id,
            classification=classification, entry=entry, channel=channel,
            state_text=state_text, importance=importance, tags=tags,
            fingerprint=fingerprint, meta=hub_meta, raw_text=raw_original,
            archive_id=archive_id, finalize=False,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[memory_hub] 兼容镜像写入失败（旧存储已成功）: %s", exc)
        return None


def list_requests(status: str = "", limit: int = 50, root: Optional[Any] = None) -> List[Dict[str, Any]]:
    """读取历史审批记录（兼容旧数据；新流程不再生成 pending）。"""
    rdir = _requests_dir(root)
    want = str(status or "").strip().lower()
    rows: List[Dict[str, Any]] = []
    for path in rdir.glob("*.json"):
        rec = _read_json(path)
        if not rec:
            continue
        if want and str(rec.get("status") or "").lower() != want:
            continue
        rows.append(rec)
    rows.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")), reverse=True)
    limit = max(1, min(int(limit or 50), 200))
    return rows[:limit]


def policy_summary(root: Optional[Any] = None) -> Dict[str, Any]:
    pending = list_requests(status="pending", limit=200, root=root)
    return {
        "enabled": True,
        "mode": "unified_direct",
        "approval_required": False,
        "owner_qq": _owner_qq(),
        "rules": {
            "work": "direct_allow",
            "qq_owner": "direct_allow",
            "qq_other": "deny_isolated",
            "qq_group": "deny_isolated",
        },
        "processing": {
            "entry": "memory_unify.process_memory",
            "pipeline": ["raw_archive", "normalize", "low_value_filter", "dedupe_merge",
                         "narrative_to_state", "tags", "importance"],
            "retrieval": "keyword+char_bigram_hybrid",
            "state_injection": True,
            "lossless_raw": True,
        },
        "raw_archive": archive_summary(root),
        "storage": str(_requests_dir(root)),
        "unified_store": "memory.json",
        "pending_count": len(pending),
    }


def decide_request(request_id: str, decision: str, actor: str = "", note: str = "",
                   root: Optional[Any] = None) -> Dict[str, Any]:
    """旧审批单兼容处理入口。

    2026-12-25 起不再产生新审批单；此入口仅用于清理旧 pending 记录。
    """
    rid = _safe_request_id(request_id)
    dec = str(decision or "").strip().lower()
    if dec in ("approve", "approved", "allow"):
        action = "approve"
    elif dec in ("reject", "rejected", "deny"):
        action = "reject"
    else:
        raise ValueError("decision 必须是 approve 或 reject")
    if not str(actor or "").strip():
        raise ValueError("actor 不能为空")

    base = _root(root)
    path = _request_path(rid, base)
    with _file_lock(_requests_dir(base) / ".lock"):
        rec = _read_json(path)
        if not rec:
            return {"ok": False, "error": "NOT_FOUND", "message": "审批请求不存在"}
        cur = str(rec.get("status") or "")
        want_status = "approved" if action == "approve" else "rejected"
        if cur == want_status:
            return {"ok": True, "duplicate": True, "status": cur, "request": rec,
                    "message": "该审批已有相同结果，未重复执行"}
        if cur != "pending":
            return {"ok": False, "error": "ALREADY_DECIDED", "status": cur,
                    "message": "该审批已有结果：%s" % cur, "request": rec}

        ts = _now()
        if action == "approve":
            from memory import Memory
            legacy_classification = classify_session(rec.get("session_id") or "work")
            legacy_archive_id = ""
            try:
                if legacy_classification not in ("qq_other", "qq_group"):
                    legacy_archive = archive_submission(
                        rec.get("text") or "",
                        session_id=rec.get("session_id") or "",
                        classification=legacy_classification,
                        entry=rec.get("entry") or "explicit",
                        kind_input=rec.get("kind") or "fact",
                        source=rec.get("source") or "manual",
                        channel="legacy_approval",
                        meta={"request_id": rid}, root=base,
                    )
                    legacy_archive_id = str(legacy_archive.get("archive_id") or "")
                processed = process_memory(rec.get("text") or "", kind=rec.get("kind") or "fact",
                                           entry=rec.get("entry") or "explicit")
                if processed.get("skip"):
                    applied = "历史内容被低价值过滤，未写入长期记忆"
                    if legacy_archive_id:
                        finalize_submission(
                            legacy_archive_id, status="skipped",
                            reason=str(processed.get("reason") or "low_value"),
                            operation="low_value_filter",
                            normalized_text=str(processed.get("content") or ""),
                            fingerprint=str(processed.get("fingerprint") or ""),
                            root=base,
                        )
                else:
                    legacy_meta = {"legacy_request_id": rid}
                    if legacy_archive_id:
                        legacy_meta.update(raw_archive_id=legacy_archive_id,
                                           raw_sha256=str(legacy_archive.get("raw_sha256") or ""))
                    applied = Memory().add_memory(
                        processed["content"], kind=processed["kind"],
                        source=rec.get("source") or "manual",
                        supersedes=rec.get("supersedes") or "",
                        state_text=processed.get("state_text", ""),
                        tags=processed.get("tags") or [],
                        importance=processed.get("importance", 0.5),
                        fingerprint=processed.get("fingerprint", ""),
                        meta=legacy_meta,
                    )
                    if legacy_archive_id:
                        w_status, w_operation = _classify_write_message(applied)
                        w_memory_id = _memory_id_from_message(applied)
                        finalize_submission(
                            legacy_archive_id, status=w_status,
                            reason=("exact_or_semantic_dedupe" if w_status == "merged"
                                    else ("narrative_to_state" if processed.get("narrative") else "")),
                            operation=w_operation,
                            normalized_text=str(processed.get("content") or ""),
                            stored_kind=str(processed.get("kind") or ""),
                            stored_content=str(processed.get("content") or ""),
                            state_text=str(processed.get("state_text") or ""),
                            fingerprint=str(processed.get("fingerprint") or ""),
                            memory_id=(w_memory_id if w_status == "applied" else ""),
                            target_memory_id=(w_memory_id if w_status == "merged" else ""),
                            root=base,
                        )
            except Exception as exc:
                if legacy_archive_id:
                    try:
                        finalize_submission(
                            legacy_archive_id, status="error", reason="legacy_apply_error",
                            operation="legacy_approve", root=base,
                        )
                    except Exception:
                        pass
                return {"ok": False, "error": "APPLY_FAILED",
                        "message": str(exc)[:200], "request": rec}
            rec.update({
                "status": "approved",
                "updated_at": ts,
                "decided_at": ts,
                "decided_by": str(actor)[:128],
                "decision_note": str(note or "")[:300],
                "applied_message": str(applied),
                "applied_raw_archive_id": legacy_archive_id,
            })
            _write_json(path, rec)
            _audit(action="legacy_approve", actor=str(actor), decision="allow",
                   reason=str(note or "")[:200],
                   meta={"request_id": rid, "session_id": rec.get("session_id") or "",
                         "entry": rec.get("entry") or "", "kind": rec.get("kind") or ""},
                   root=base)
            return {"ok": True, "status": "approved", "request": rec,
                    "message": str(applied or "已批准并写入长期记忆")}

        rec.update({
            "status": "rejected",
            "updated_at": ts,
            "decided_at": ts,
            "decided_by": str(actor)[:128],
            "decision_note": str(note or "")[:300],
        })
        _write_json(path, rec)
        _audit(action="legacy_reject", actor=str(actor), decision="reject",
               reason=str(note or "")[:200],
               meta={"request_id": rid, "session_id": rec.get("session_id") or "",
                     "entry": rec.get("entry") or "", "kind": rec.get("kind") or ""},
               root=base)
        return {"ok": True, "status": "rejected", "request": rec,
                "message": "已拒绝，该条内容未写入长期记忆"}