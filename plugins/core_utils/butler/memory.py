# -*- coding: utf-8 -*-
"""Butler memory skeleton: entities, facts, artifacts and task links.

The write path is deliberately explicit (callers call remember_fact /
link_artifact).  LLM-based extraction and consolidation can be added later
without changing the table shape.
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Dict, List, Optional

from . import store


def _ensure_entity(conn, entity: str, kind: str = "thing") -> int:
    name = str(entity or "").strip()
    if not name:
        name = "unknown"
    row = conn.execute(
        "SELECT id FROM entities WHERE kind=? AND name=?", (kind, name)
    ).fetchone()
    ts = store.now()
    if row:
        conn.execute("UPDATE entities SET updated_at=? WHERE id=?", (ts, row["id"]))
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO entities(kind, name, aliases, created_at, updated_at) VALUES(?,?,?,?,?)",
        (kind, name, "[]", ts, ts),
    )
    return int(cur.lastrowid)


def remember_fact(
    entity: str,
    attribute: str,
    value: str,
    *,
    source: str = "",
    confidence: float = 0.8,
    valid_from: Optional[str] = None,
    valid_to: Optional[str] = None,
    kind: str = "thing",
) -> Dict[str, Any]:
    """Write a fact and close the previous open value of the same attribute."""
    attribute = str(attribute or "").strip()
    value = str(value or "").strip()
    entity_name = str(entity or "").strip() or "unknown"
    if not attribute or not value:
        raise ValueError("attribute/value 不能为空")
    ts = store.now()
    with store.connect() as conn:
        entity_id = _ensure_entity(conn, entity_name, kind=kind)
        conn.execute(
            "UPDATE facts SET valid_to=?, updated_at=? "
            "WHERE entity=? AND attribute=? AND valid_to IS NULL",
            (ts, ts, entity_name, attribute),
        )
        cur = conn.execute(
            "INSERT INTO facts(entity_id, entity, attribute, value, confidence, source, "
            "valid_from, valid_to, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (entity_id, entity_name, attribute, value, float(confidence),
             str(source or ""), valid_from or ts, valid_to, ts, ts),
        )
        return {"id": int(cur.lastrowid), "entity": entity_name, "attribute": attribute, "value": value}


def recall_facts(query: str = "", limit: int = 20) -> List[Dict[str, Any]]:
    q = str(query or "").strip()
    limit = max(1, min(int(limit or 20), 200))
    sql = ("SELECT id, entity, attribute, value, confidence, source, valid_from, updated_at "
           "FROM facts WHERE valid_to IS NULL")
    args: List[Any] = []
    if q:
        like = "%" + q + "%"
        sql += " AND (entity LIKE ? OR attribute LIKE ? OR value LIKE ?)"
        args.extend([like, like, like])
    sql += " ORDER BY confidence DESC, updated_at DESC LIMIT ?"
    args.append(limit)
    with store.connect() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def forget_fact(fact_id: int) -> bool:
    ts = store.now()
    with store.connect() as conn:
        cur = conn.execute(
            "UPDATE facts SET valid_to=?, updated_at=? WHERE id=? AND valid_to IS NULL",
            (ts, ts, int(fact_id)),
        )
        return cur.rowcount > 0


def _file_meta(path: str) -> Dict[str, Any]:
    meta = {"exists": False, "size": 0, "sha1": ""}
    try:
        if os.path.isfile(path):
            meta["exists"] = True
            meta["size"] = os.path.getsize(path)
            h = hashlib.sha1()
            with open(path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    h.update(chunk)
            meta["sha1"] = h.hexdigest()
    except OSError:
        pass
    return meta


def link_artifact(
    path: str,
    *,
    task_id: str = "",
    kind: str = "file",
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    path = os.path.abspath(os.path.expanduser(str(path or "")))
    info = _file_meta(path)
    payload = dict(meta or {})
    payload.update({k: info[k] for k in ("exists", "size", "sha1")})
    ts = store.now()
    with store.connect() as conn:
        cur = conn.execute(
            "INSERT INTO artifacts(task_id, path, kind, size, sha1, meta, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (str(task_id or ""), path, str(kind or "file"), int(info["size"]),
             str(info["sha1"]), store.dumps(payload), ts),
        )
        return {"id": int(cur.lastrowid), "path": path, "task_id": task_id, **info}


def find_artifacts(query: str = "", limit: int = 20) -> List[Dict[str, Any]]:
    q = str(query or "").strip()
    limit = max(1, min(int(limit or 20), 200))
    sql = "SELECT id, task_id, path, kind, size, sha1, meta, created_at FROM artifacts WHERE 1=1"
    args: List[Any] = []
    if q:
        like = "%" + q + "%"
        sql += " AND (path LIKE ? OR task_id LIKE ? OR meta LIKE ?)"
        args.extend([like, like, like])
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with store.connect() as conn:
        rows = []
        for r in conn.execute(sql, args).fetchall():
            d = dict(r)
            d["meta"] = store.loads(d.get("meta"), {})
            rows.append(d)
        return rows


def link_task(task_id: str, *, entity: str = "", artifact_id: Optional[int] = None,
              relation: str = "about") -> int:
    with store.connect() as conn:
        cur = conn.execute(
            "INSERT INTO task_links(task_id, entity, artifact_id, relation, created_at) "
            "VALUES(?,?,?,?,?)",
            (str(task_id or ""), str(entity or ""), artifact_id, str(relation or "about"), store.now()),
        )
        return int(cur.lastrowid)


def find_task_links(query: str = "", limit: int = 20) -> List[Dict[str, Any]]:
    q = str(query or "").strip()
    limit = max(1, min(int(limit or 20), 200))
    sql = ("SELECT l.id, l.task_id, l.entity, l.artifact_id, l.relation, l.created_at, "
           "a.path, a.kind, a.size FROM task_links l LEFT JOIN artifacts a ON a.id=l.artifact_id WHERE 1=1")
    args: List[Any] = []
    if q:
        like = "%" + q + "%"
        sql += " AND (l.task_id LIKE ? OR l.entity LIKE ? OR a.path LIKE ?)"
        args.extend([like, like, like])
    sql += " ORDER BY l.id DESC LIMIT ?"
    args.append(limit)
    with store.connect() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def stats() -> Dict[str, int]:
    with store.connect() as conn:
        out = {}
        for table in ("entities", "facts", "artifacts", "events", "task_links"):
            out[table] = int(conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0])
        return out
