# -*- coding: utf-8 -*-
"""Application service for the new memory center.

Design boundaries (concept-level units agreed on 2026-12-26):
- raw archive: delegated to memory_raw_archive (never altered here)
- processing/policy: caller or memory_policy decides text/kind/state_text
- long-term memory store: this module (separate SQLite, new schema)
- provenance/audit: memory_provenance + memory_events + legacy_imports
- recall/state projection/trace: exposed here
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional

import memory_raw_archive
from .store import connect, db_path

VALID_KINDS = {"fact", "preference", "sop", "lesson", "event", "state"}
VALID_STATUS = {"active", "dormant", "fading", "superseded", "forgotten"}
INITIAL_CONFIDENCE = 0.8
MAX_CONFIDENCE = 1.0


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _normalize(text: Any) -> str:
    return " ".join(str(text or "").split())


def _fingerprint(text: str) -> str:
    try:
        from memory_unify import fingerprint
        return fingerprint(text)
    except Exception:
        return hashlib.sha1(_normalize(text).encode("utf-8")).hexdigest()


def _similarity(a: str, b: str):
    try:
        from memory_unify import semantic_key, similarity_metrics
        if semantic_key(a) == semantic_key(b):
            return 1.0, 1.0, True
        j, c = similarity_metrics(a, b)
        shorter = min(len(a), len(b))
        longer = max(len(a), len(b))
        same = j >= 0.72 or (c >= 0.90 and longer and (longer - shorter) / longer <= 0.25)
        return j, c, same
    except Exception:
        same = a == b
        return (1.0, 1.0, True) if same else (0.0, 0.0, False)


def _row(row) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    d = dict(row)
    for key, out in (("tags_json", "tags"), ("metadata_json", "metadata")):
        raw = d.pop(key, "[]" if key == "tags_json" else "{}")
        try:
            d[out] = json.loads(raw or ("[]" if out == "tags" else "{}"))
        except Exception:
            d[out] = [] if out == "tags" else {}
    return d


class MemoryHub:
    """New central long-term memory service (does not use memory.json schema)."""

    def __init__(self, root: Optional[Any] = None):
        self.root = root
        self.path = str(db_path(root))
        conn = connect(root)
        conn.close()

    # ---------- helpers ----------
    @staticmethod
    def _link(conn, memory_id: str, archive_id: str, relation: str, detail: Optional[dict] = None):
        if not archive_id:
            return
        conn.execute(
            "INSERT OR IGNORE INTO memory_provenance(memory_id, archive_id, relation, created_at, detail_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (memory_id, archive_id, relation, _now(), json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)),
        )

    @staticmethod
    def _event(conn, memory_id: str, event_type: str, detail: Optional[dict] = None):
        conn.execute(
            "INSERT INTO memory_events(memory_id, event_type, detail_json, created_at) VALUES (?, ?, ?, ?)",
            (memory_id, event_type, json.dumps(detail or {}, ensure_ascii=False, sort_keys=True), _now()),
        )

    def archive_raw(
        self,
        raw_text: Any,
        *,
        session_id: str = "",
        classification: str = "",
        entry: str = "",
        kind_input: str = "",
        source: str = "",
        channel: str = "",
        meta: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """Archive the immutable original before any filter/merge. Raises on failure."""
        return memory_raw_archive.archive_submission(
            raw_text,
            session_id=session_id,
            classification=classification,
            entry=entry,
            kind_input=kind_input,
            source=source,
            channel=channel,
            meta=meta or {},
            root=self.root,
        )

    # ---------- write path ----------
    def record(
        self,
        text: str,
        *,
        kind: str = "fact",
        source: str = "manual",
        session_id: str = "",
        classification: str = "",
        entry: str = "",
        channel: str = "",
        state_text: str = "",
        importance: float = 0.5,
        confidence: float = INITIAL_CONFIDENCE,
        supersedes: str = "",
        tags: Optional[Iterable[str]] = None,
        fingerprint: str = "",
        meta: Optional[dict] = None,
        raw_text: Optional[str] = None,
        archive_id: str = "",
        finalize: bool = True,
    ) -> Dict[str, Any]:
        """Write a memory; raw text is archived first and links are always recorded.

        `finalize=False` is used by the legacy-compatible mirror in memory_policy:
        that caller already owns the raw submission lifecycle and will finalize the
        archive itself, so the hub must not finalize the same archive a second time.
        """
        raw_text = str(text if raw_text is None else raw_text)
        kind_n = str(kind or "fact").strip().lower()
        if kind_n not in VALID_KINDS:
            raise ValueError("未知记忆类型: " + kind_n)
        text_n = str(text or "").strip()
        if not text_n:
            raise ValueError("记忆内容不能为空")
        norm = _normalize(text_n)
        fp = str(fingerprint or _fingerprint(norm))
        tags_list = sorted(set(str(t) for t in (tags or []) if str(t)))
        meta_dict = dict(meta or {})
        try:
            importance = max(0.0, min(1.0, float(importance)))
            confidence = max(0.0, min(MAX_CONFIDENCE, float(confidence)))
        except Exception:
            importance, confidence = 0.5, INITIAL_CONFIDENCE
        state_text = str(state_text or "").strip()

        if archive_id:
            existing_raw = memory_raw_archive.get_record(archive_id, root=self.root)
            if not existing_raw:
                raise KeyError("归档记录不存在: " + archive_id)
        else:
            raw_rec = self.archive_raw(
                raw_text, session_id=session_id, classification=classification, entry=entry,
                kind_input=kind_n, source=source, channel=channel,
                meta={**meta_dict, "memory_kind": kind_n},
            )
            archive_id = str(raw_rec.get("archive_id") or "")

        conn = connect(self.root)
        try:
            now = _now()
            with conn:
                rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM memories WHERE status NOT IN ('superseded','forgotten')"
                ).fetchall()]
                duplicate = None
                if not supersedes:
                    for r in rows:
                        old = _normalize(r.get("content") or "")
                        if old == norm:
                            duplicate = r
                            break
                        j, c, same = _similarity(old, norm)
                        if same:
                            duplicate = r
                            break
                if duplicate is not None:
                    mid = duplicate["memory_id"]
                    old_raw_ids = [dict(x).get("archive_id") for x in conn.execute(
                        "SELECT archive_id FROM memory_provenance WHERE memory_id = ?", (mid,)
                    ).fetchall()]
                    meta_old = json.loads(duplicate.get("metadata_json") or "{}")
                    raw_ids = list(meta_old.get("raw_archive_ids") or [])
                    for aid in [archive_id, *old_raw_ids]:
                        if aid and aid not in raw_ids:
                            raw_ids.append(aid)
                    meta_old.update(meta_dict)
                    meta_old["raw_archive_ids"] = raw_ids
                    conn.execute(
                        """UPDATE memories SET kind=?, content=?, state_text=?, status='active',
                           confidence=?, importance=?, source=?, updated_at=?, last_accessed_at=?,
                           tags_json=?, metadata_json=?, fingerprint=? WHERE memory_id=?""",
                        (
                            kind_n, text_n, state_text or duplicate.get("state_text") or "",
                            max(float(duplicate.get("confidence") or 0), confidence),
                            max(float(duplicate.get("importance") or 0), importance),
                            source or duplicate.get("source") or "manual", now, now,
                            json.dumps(sorted(set(json.loads(duplicate.get("tags_json") or "[]")) | set(tags_list)), ensure_ascii=False),
                            json.dumps(meta_old, ensure_ascii=False, sort_keys=True),
                            fp or duplicate.get("fingerprint") or "", mid,
                        ),
                    )
                    self._link(conn, mid, archive_id, "merged_from",
                               {"duplicate": True, "raw_text": raw_text, "source": source})
                    self._event(conn, mid, "merged", {"archive_id": archive_id, "source": source})
                    if finalize:
                        memory_raw_archive.finalize_submission(
                            archive_id, status="merged", reason="duplicate_or_semantic_merge", operation="merge",
                            normalized_text=norm, stored_kind=kind_n, stored_content=text_n,
                            state_text=state_text, fingerprint=fp, memory_id=mid, target_memory_id=mid,
                            root=self.root,
                        )
                    return {"status": "merged", "memory_id": mid, "archive_id": archive_id,
                            "message": f"已合并记忆：{duplicate.get('content','')}（id={mid}）"}
                if supersedes:
                    old = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (supersedes,)).fetchone()
                    if old is None:
                        raise ValueError("要被取代的记忆不存在: " + supersedes)
                    if old["status"] in ("superseded", "forgotten"):
                        raise ValueError("该记忆已被取代或遗忘: " + supersedes)
                    conn.execute("UPDATE memories SET status='superseded', updated_at=? WHERE memory_id=?", (now, supersedes))
                    self._event(conn, supersedes, "superseded", {"by": "new_memory", "archive_id": archive_id})
                mid = "mh_" + uuid.uuid4().hex[:16]
                conn.execute(
                    """INSERT INTO memories(memory_id, kind, content, state_text, status, confidence, importance,
                       source, created_at, updated_at, last_accessed_at, access_count, supersedes, fingerprint,
                       tags_json, metadata_json) VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)""",
                    (mid, kind_n, text_n, state_text, confidence, importance, str(source or "manual"),
                     now, now, now, supersedes, fp, json.dumps(tags_list, ensure_ascii=False),
                     json.dumps({**meta_dict, "raw_archive_ids": [archive_id]}, ensure_ascii=False, sort_keys=True)),
                )
                self._link(conn, mid, archive_id, "created_from", {"raw_text": raw_text, "source": source})
                if supersedes:
                    self._link(conn, mid, f"memory:{supersedes}", "supersedes", {})
                    self._link(conn, supersedes, f"memory:{mid}", "superseded_by", {})
                self._event(conn, mid, "created", {"archive_id": archive_id, "source": source})
                if finalize:
                    memory_raw_archive.finalize_submission(
                        archive_id, status="applied", reason="", operation="add",
                        normalized_text=norm, stored_kind=kind_n, stored_content=text_n,
                        state_text=state_text, fingerprint=fp, memory_id=mid, target_memory_id=mid,
                        root=self.root,
                    )
                return {"status": "applied", "memory_id": mid, "archive_id": archive_id,
                        "message": f"已记住：{text_n}（id={mid}）"}
        finally:
            conn.close()

    # ---------- read path ----------
    def get(self, memory_id: str) -> Optional[Dict[str, Any]]:
        conn = connect(self.root)
        try:
            return _row(conn.execute("SELECT * FROM memories WHERE memory_id = ?", (memory_id,)).fetchone())
        finally:
            conn.close()

    def recall(self, query: str, *, kinds: Optional[Iterable[str]] = None,
               include_superseded: bool = False, limit: int = 10) -> List[Dict[str, Any]]:
        q = str(query or "").strip()
        if not q:
            return []
        keywords = [kw for kw in re.split(r"[\s，。、！？,;.!?]+", q) if len(kw) >= 2] or [q]
        conn = connect(self.root)
        try:
            sql = "SELECT * FROM memories"
            if not include_superseded:
                sql += " WHERE status NOT IN ('superseded','forgotten')"
            rows = [dict(r) for r in conn.execute(sql).fetchall()]
            allowed = {str(k) for k in kinds} if kinds else None
            matched = []
            now = _now()
            with conn:
                for r in rows:
                    if allowed is not None and r.get("kind") not in allowed:
                        continue
                    hay = str(r.get("content") or "") + " " + str(r.get("state_text") or "")
                    keyword_hit = any(kw in hay for kw in keywords)
                    sem = 0.0
                    if not keyword_hit:
                        try:
                            from memory_unify import similarity_metrics
                            j, c = similarity_metrics(q, hay)
                            if c >= 0.25 and j >= 0.02:
                                sem = 0.5 + c
                            elif j >= 0.08:
                                sem = j
                        except Exception:
                            sem = 0.0
                    if not keyword_hit and sem <= 0:
                        continue
                    score = 1.0 if keyword_hit else sem
                    if r.get("status") not in ("superseded", "forgotten"):
                        conn.execute(
                            "UPDATE memories SET access_count=access_count+1, last_accessed_at=?, "
                            "confidence=MIN(?, confidence + 0.2), status=CASE WHEN status IN ('dormant','fading') THEN 'active' ELSE status END "
                            "WHERE memory_id=?",
                            (now, MAX_CONFIDENCE, r["memory_id"]),
                        )
                        r["access_count"] = int(r.get("access_count") or 0) + 1
                        r["last_accessed_at"] = now
                    matched.append((score, r))
            matched.sort(key=lambda x: (x[0], x[1].get("confidence") or 0, x[1].get("importance") or 0,
                                        x[1].get("access_count") or 0), reverse=True)
            out = []
            for _, r in matched[:max(1, int(limit or 10))]:
                item = _row(r) or r
                out.append(item)
            return out
        finally:
            conn.close()

    def get_states(self, limit: int = 8) -> List[str]:
        conn = connect(self.root)
        try:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM memories WHERE status NOT IN ('superseded','forgotten','fading') "
                "AND (state_text != '' OR kind = 'state')"
            ).fetchall()]
            rows.sort(key=lambda r: (float(r.get("importance") or 0.5), float(r.get("confidence") or 0),
                                     int(r.get("access_count") or 0)), reverse=True)
            out: List[str] = []
            for r in rows:
                text = str(r.get("state_text") or r.get("content") or "").strip()
                if text and text not in out:
                    out.append(text)
                if len(out) >= max(1, int(limit or 8)):
                    break
            return out
        finally:
            conn.close()

    def forget(self, *, memory_id: str = "", keyword: str = "") -> Dict[str, Any]:
        """Soft-forget; original raw archive and provenance are never deleted."""
        kw = str(keyword or "").strip()
        if not memory_id and not kw:
            return {"status": "invalid", "forgotten": 0, "memory_ids": [],
                    "message": "必须提供 memory_id 或非空 keyword，拒绝空条件批量遗忘"}
        conn = connect(self.root)
        try:
            now = _now()
            if memory_id:
                rows = conn.execute("SELECT memory_id, content FROM memories WHERE memory_id = ? AND status != 'forgotten'", (memory_id,)).fetchall()
            else:
                escaped = kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                rows = conn.execute(
                    "SELECT memory_id, content FROM memories WHERE status != 'forgotten' AND content LIKE ? ESCAPE '\\'",
                    (f"%{escaped}%",),
                ).fetchall()
            if not rows:
                return {"status": "not_found", "forgotten": 0, "message": "未找到匹配记忆"}
            with conn:
                for r in rows:
                    conn.execute("UPDATE memories SET status='forgotten', updated_at=? WHERE memory_id=?", (now, r["memory_id"]))
                    self._event(conn, r["memory_id"], "forgotten", {"reason": "forget_api", "keyword": keyword})
            return {"status": "ok", "forgotten": len(rows), "memory_ids": [r["memory_id"] for r in rows],
                    "message": f"已遗忘 {len(rows)} 条记忆（原始归档保留可回溯）"}
        finally:
            conn.close()

    def trace(self, memory_id: str) -> Dict[str, Any]:
        """Return memory + provenance + raw original + audit events for backtracking."""
        conn = connect(self.root)
        try:
            mem = _row(conn.execute("SELECT * FROM memories WHERE memory_id = ?", (memory_id,)).fetchone())
            if mem is None:
                return {"memory": None, "provenance": [], "raw": [], "events": [], "legacy_imports": []}
            prov = [dict(r) for r in conn.execute(
                "SELECT archive_id, relation, created_at, detail_json FROM memory_provenance WHERE memory_id=? ORDER BY id", (memory_id,)
            ).fetchall()]
            for p in prov:
                try:
                    p["detail"] = json.loads(p.pop("detail_json", "{}") or "{}")
                except Exception:
                    p["detail"] = {}
            events = []
            for e in conn.execute("SELECT event_id, event_type, detail_json, created_at FROM memory_events WHERE memory_id=? ORDER BY event_id", (memory_id,)):
                d = dict(e); d["detail"] = json.loads(d.pop("detail_json", "{}") or "{}"); events.append(d)
            legacy = []
            for r in conn.execute("SELECT source_kind, source_path, legacy_id, imported_at, payload_json FROM legacy_imports WHERE imported_memory_id=? ORDER BY import_id", (memory_id,)):
                d = dict(r); d["payload"] = json.loads(d.pop("payload_json", "{}") or "{}"); legacy.append(d)
            raw = []
            for p in prov:
                aid = p.get("archive_id") or ""
                if aid.startswith("raw_"):
                    rec = memory_raw_archive.get_record(aid, root=self.root)
                    if rec:
                        raw.append(rec)
            return {"memory": mem, "provenance": prov, "raw": raw, "events": events, "legacy_imports": legacy}
        finally:
            conn.close()

    def stats(self) -> Dict[str, Any]:
        conn = connect(self.root)
        try:
            by_status = {r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM memories GROUP BY status")}
            by_kind = {r[0]: r[1] for r in conn.execute("SELECT kind, COUNT(*) FROM memories GROUP BY kind")}
            total = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            prov = conn.execute("SELECT COUNT(*) FROM memory_provenance").fetchone()[0]
            events = conn.execute("SELECT COUNT(*) FROM memory_events").fetchone()[0]
            legacy = conn.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
            return {"db_path": self.path, "total": total, "by_status": by_status, "by_kind": by_kind,
                    "provenance": prov, "events": events, "legacy_imports": legacy}
        finally:
            conn.close()

    # ---------- legacy import hook (used by migrate.py) ----------
    def import_legacy(
        self,
        *,
        memory_id: str,
        content: str,
        kind: str = "fact",
        source: str,
        source_kind: str,
        source_path: str,
        legacy_id: str,
        payload: Dict[str, Any],
        source_hash: str,
        state_text: str = "",
        confidence: float = INITIAL_CONFIDENCE,
        importance: float = 0.5,
        created_at: str = "",
        updated_at: str = "",
        metadata: Optional[dict] = None,
        tags: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        """Import one legacy memory without writing to memory.json or raw archive."""
        now = _now()
        conn = connect(self.root)
        try:
            with conn:
                cur = conn.execute(
                    """INSERT OR IGNORE INTO legacy_imports(source_kind, source_path, source_hash, legacy_id,
                       imported_memory_id, imported_at, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (source_kind, source_path, source_hash, legacy_id, memory_id, now,
                     json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)),
                )
                if cur.rowcount == 0:
                    return {"status": "already_imported", "memory_id": memory_id}
                exists = conn.execute("SELECT 1 FROM memories WHERE memory_id=?", (memory_id,)).fetchone()
                if exists:
                    conn.execute("UPDATE legacy_imports SET imported_memory_id=? WHERE source_kind=? AND source_path=? AND legacy_id=? AND source_hash=?",
                                 (memory_id, source_kind, source_path, legacy_id, source_hash))
                    return {"status": "existing_memory", "memory_id": memory_id}
                conn.execute(
                    """INSERT INTO memories(memory_id, kind, content, state_text, status, confidence, importance,
                       source, created_at, updated_at, last_accessed_at, access_count, supersedes, fingerprint,
                       tags_json, metadata_json) VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, 0, '', ?, ?, ?)""",
                    (memory_id, kind, content, state_text, confidence, importance, source,
                     created_at or now, updated_at or created_at or now, created_at or now,
                     _fingerprint(content), json.dumps(sorted(set(tags or [])), ensure_ascii=False),
                     json.dumps({**(metadata or {}), "legacy_source": source_kind, "legacy_id": legacy_id,
                                 "legacy_path": source_path}, ensure_ascii=False, sort_keys=True)),
                )
                self._link(conn, memory_id, f"legacy:{source_kind}:{legacy_id}", "legacy_import",
                           {"source_path": source_path, "legacy_id": legacy_id, "source_hash": source_hash})
                self._event(conn, memory_id, "legacy_imported",
                            {"source_kind": source_kind, "source_hash": source_hash})
                return {"status": "imported", "memory_id": memory_id}
        finally:
            conn.close()


_default_hub: Optional[MemoryHub] = None


def get_hub(root: Optional[Any] = None) -> MemoryHub:
    """Return a cached hub for default root, or a fresh root-bound hub."""
    global _default_hub
    if root is not None:
        return MemoryHub(root=root)
    if _default_hub is None:
        _default_hub = MemoryHub(root=None)
    return _default_hub