# -*- coding: utf-8 -*-
"""Read-only migration from legacy memory stores into the new memory_hub.

Guarantees:
- legacy memory.json / episodic.log / knowledge.db / raw archive are opened read-only
  and never modified;
- every imported payload is copied into memory_hub.legacy_imports with source hash
  and legacy id so details remain traceable even after legacy files change;
- migration is idempotent via legacy_imports unique constraint.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from .store import _root, connect
from .service import MemoryHub


def _canon(obj: Any) -> str:
    if isinstance(obj, str):
        return obj
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


def _hash(obj: Any) -> str:
    return hashlib.sha256(_canon(obj).encode("utf-8")).hexdigest()


def _mid(source_kind: str, legacy_id: str, content: str) -> str:
    return "mh_legacy_" + hashlib.sha1((source_kind + "|" + legacy_id + "|" + content).encode("utf-8")).hexdigest()[:16]


def _snapshot(conn, source_kind: str, source_path: str, legacy_id: str, payload: Any, imported_memory_id: str = "") -> bool:
    """Insert a raw legacy snapshot; returns True if newly inserted."""
    source_hash = _hash(payload)
    cur = conn.execute(
        """INSERT OR IGNORE INTO legacy_imports(source_kind, source_path, source_hash, legacy_id,
           imported_memory_id, imported_at, payload_json) VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%S','now','localtime'), ?)""",
        (source_kind, source_path, source_hash, legacy_id, imported_memory_id,
         json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)),
    )
    return cur.rowcount > 0


def _safe_json_loads(line: str):
    try:
        return json.loads(line)
    except Exception:
        return None


def migrate_legacy(root: Optional[Any] = None) -> Dict[str, Any]:
    base = _root(root)
    hub = MemoryHub(root=base)
    report: Dict[str, Any] = {"root": str(base), "hub_db": hub.path, "sources": {}, "imported_memories": 0, "snapshots": 0, "skipped_empty": 0}

    conn = connect(base)
    try:
        # 1) memory.json: full state snapshot + each memory record
        mf = base / "memory.json"
        if mf.exists():
            src = {"path": str(mf), "snapshots": 0, "memories": 0}
            try:
                data = json.loads(mf.read_text(encoding="utf-8"))
            except Exception as exc:
                src["error"] = str(exc)
                data = None
            if isinstance(data, dict):
                with conn:
                    if _snapshot(conn, "memory_json_state", str(mf), "root", data):
                        report["snapshots"] += 1; src["snapshots"] += 1
                raw_memories = data.get("memories")
                if isinstance(raw_memories, list):
                    for i, item in enumerate(raw_memories):
                        if isinstance(item, str):
                            content, kind, legacy_id = item.strip(), "fact", f"memories:{i}"
                            payload = {"index": i, "content": item}
                        elif isinstance(item, dict) and str(item.get("content") or "").strip():
                            content = str(item.get("content") or "").strip()
                            kind = str(item.get("kind") or "fact").lower()
                            legacy_id = str(item.get("id") or f"memories:{i}")
                            payload = item
                        else:
                            report["skipped_empty"] += 1
                            continue
                        state_text = str(item.get("state_text") or "") if isinstance(item, dict) else ""
                        created = str(item.get("created_at") or "") if isinstance(item, dict) else ""
                        updated = str(item.get("updated_at") or "") if isinstance(item, dict) else ""
                        mid = _mid("memory.json", legacy_id, content)
                        res = hub.import_legacy(
                            memory_id=mid, content=content, kind=kind if kind in ("fact", "preference", "sop", "lesson", "event", "state") else "fact",
                            source="legacy_memory_json", source_kind="memory.json", source_path=str(mf), legacy_id=legacy_id,
                            payload=payload, source_hash=_hash(payload), state_text=state_text,
                            confidence=float(item.get("confidence", 0.8)) if isinstance(item, dict) else 0.8,
                            importance=float(item.get("importance", 0.5)) if isinstance(item, dict) else 0.5,
                            created_at=created, updated_at=updated,
                            metadata={"legacy_payload": payload}, tags=item.get("tags") if isinstance(item, dict) else None,
                        )
                        if res.get("status") == "imported":
                            report["imported_memories"] += 1; src["memories"] += 1
            else:
                with conn:
                    if _snapshot(conn, "memory_json_state", str(mf), "raw_text", mf.read_text(encoding="utf-8", errors="replace")):
                        report["snapshots"] += 1; src["snapshots"] += 1
            report["sources"]["memory_json"] = src

        # 2) episodic.log: preserve every raw line; no automatic memory record (avoid polluting recall)
        ef = base / "episodic.log"
        if ef.exists():
            src = {"path": str(ef), "snapshots": 0}
            for n, line in enumerate(ef.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if not line.strip():
                    continue
                payload = {"line": n, "raw": line, "parsed": _safe_json_loads(line)}
                with conn:
                    if _snapshot(conn, "episodic_log", str(ef), f"line:{n}", payload):
                        report["snapshots"] += 1; src["snapshots"] += 1
            report["sources"]["episodic_log"] = src

        # 3) knowledge.db tables -> raw snapshot + meaningful memory records
        kf = base / "knowledge.db"
        if kf.exists():
            src = {"path": str(kf), "tables": {}, "snapshots": 0, "memories": 0}
            try:
                kconn = sqlite3.connect(f"file:{kf}?mode=ro", uri=True)
                kconn.row_factory = sqlite3.Row
                tables = [r[0] for r in kconn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
                for table in tables:
                    cols = [r[1] for r in kconn.execute(f"PRAGMA table_info({table})")]
                    rows = [dict(r) for r in kconn.execute(f"SELECT * FROM {table}")]
                    tinfo = {"rows": len(rows), "snapshots": 0, "memories": 0}
                    for row in rows:
                        legacy_id = str(row.get("id") or row.get("key") or _hash(row)[:16])
                        kind, content, tags, meta = None, "", None, {"table": table, "row": row}
                        if table == "skill_base":
                            title = str(row.get("title") or "").strip()
                            body = str(row.get("content") or "").strip()
                            if title or body:
                                kind = "sop"
                                content = (title + "\n" + body).strip()
                                tags = [x.strip() for x in str(row.get("keywords") or "").split(",") if x.strip()]
                        elif table == "user_preferences" and str(row.get("key") or "").strip():
                            kind = "preference"; content = f"{row.get('key')}: {row.get('value', '')}"
                        elif table == "solution_history" and str(row.get("problem") or "").strip():
                            kind = "lesson"; content = f"{row.get('problem')}\n{row.get('solution', '')}".strip()
                        elif table == "conversation_summary" and str(row.get("summary") or "").strip():
                            kind = "event"; content = str(row.get("summary")).strip()
                        if kind:
                            # hub.import_legacy writes the legacy_imports snapshot itself with imported_memory_id set.
                            mid = _mid(f"knowledge.db.{table}", legacy_id, content)
                            res = hub.import_legacy(
                                memory_id=mid, content=content, kind=kind, source="legacy_knowledge_db",
                                source_kind=f"knowledge_db.{table}", source_path=str(kf), legacy_id=legacy_id,
                                payload=row, source_hash=_hash(row), tags=tags, metadata=meta,
                                created_at=str(row.get("created_at") or row.get("updated_at") or ""),
                                updated_at=str(row.get("updated_at") or row.get("created_at") or ""),
                            )
                            if res.get("status") == "imported":
                                report["imported_memories"] += 1; tinfo["memories"] += 1; src["memories"] += 1
                                tinfo["snapshots"] += 1; src["snapshots"] += 1; report["snapshots"] += 1
                        else:
                            with conn:
                                if _snapshot(conn, f"knowledge_db.{table}", str(kf), legacy_id, row):
                                    report["snapshots"] += 1; tinfo["snapshots"] += 1; src["snapshots"] += 1
                    src["tables"][table] = tinfo
                kconn.close()
            except Exception as exc:
                src["error"] = str(exc)
            report["sources"]["knowledge_db"] = src

        # 4) existing raw archive rows -> snapshot copy only (original raw archive remains in place)
        rf = base / "workspace" / "memory_raw" / "memory_raw.sqlite3"
        if rf.exists():
            src = {"path": str(rf), "snapshots": 0}
            try:
                rconn = sqlite3.connect(f"file:{rf}?mode=ro", uri=True)
                rconn.row_factory = sqlite3.Row
                if rconn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='raw_intake'").fetchone():
                    for r in rconn.execute("SELECT * FROM raw_intake"):
                        d = dict(r)
                        aid = str(d.get("archive_id") or d.get("id") or "")
                        with conn:
                            if _snapshot(conn, "memory_raw_archive", str(rf), aid, d):
                                report["snapshots"] += 1; src["snapshots"] += 1
                rconn.close()
            except Exception as exc:
                src["error"] = str(exc)
            report["sources"]["memory_raw_archive"] = src
    finally:
        conn.close()
    report["hub_stats"] = hub.stats()
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Migrate legacy HCQ memory stores into memory_hub (read-only on legacy files)")
    parser.add_argument("--root", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    rep = migrate_legacy(args.root)
    print(json.dumps(rep, ensure_ascii=False, indent=2 if args.json else None))
    return 0


if __name__ == "__main__":
    sys.exit(main())