# -*- coding: utf-8 -*-
"""Butler undo skeleton: trash / snapshots / restore registry.

Design rule: anything the owner can ask the butler to delete should first be
movable to `.trash`; anything overwritten should have a snapshot registered.
The registry is SQLite so undo survives process restarts.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[3]
BASE = Path(os.getenv("HCQ_BUTLER_HOME") or ROOT)
TRASH_DIR = BASE / ".trash"
SNAPSHOT_DIR = BASE / ".snapshots"
DB_PATH = Path(os.getenv("HCQ_BUTLER_UNDO_DB") or (BASE / "workspace" / "undo.db"))

_lock = threading.RLock()
_initialized = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS undo_ops (
  token TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  original TEXT NOT NULL,
  stored TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'ready',
  created_at TEXT NOT NULL,
  restored_at TEXT,
  meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_undo_created ON undo_ops(created_at);
CREATE INDEX IF NOT EXISTS idx_undo_status ON undo_ops(status);
"""


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init() -> None:
    global _initialized
    with _lock:
        if _initialized:
            return
        conn = _connect()
        try:
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()
        _initialized = True


def _token() -> str:
    return "undo_" + uuid.uuid4().hex[:10]


def _record(token: str, kind: str, original: str, stored: str, reason: str,
            meta: Optional[Dict[str, Any]] = None) -> None:
    init()
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO undo_ops(token, kind, original, stored, reason, status, created_at, meta) "
            "VALUES(?,?,?,?,?,'ready',?,?)",
            (token, kind, original, stored, reason, _now(), json.dumps(meta or {}, ensure_ascii=False)),
        )


def register_backup(backup_path: str, original_path: str, reason: str = "backup") -> Optional[str]:
    """Register an already-created .bak file so it can be restored by token."""
    backup = os.path.abspath(os.path.expanduser(str(backup_path or "")))
    original = os.path.abspath(os.path.expanduser(str(original_path or "")))
    if not os.path.isfile(backup):
        return None
    token = _token()
    _record(token, "backup", original, backup, reason)
    return token


def snapshot_file(path: str, reason: str = "snapshot") -> Optional[str]:
    """Copy a file into .snapshots before a mutation; returns an undo token."""
    src = os.path.abspath(os.path.expanduser(str(path or "")))
    if not os.path.isfile(src):
        return None
    token = _token()
    day = time.strftime("%Y%m%d")
    dest_dir = SNAPSHOT_DIR / day
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / (token + "_" + os.path.basename(src))
    shutil.copy2(src, dest)
    _record(token, "snapshot", src, str(dest), reason)
    return token


def soft_delete(path: str, reason: str = "delete") -> Optional[str]:
    """Move a file or directory into .trash instead of unlinking it."""
    src = os.path.abspath(os.path.expanduser(str(path or "")))
    if not os.path.exists(src):
        return None
    token = _token()
    day = time.strftime("%Y%m%d")
    dest_dir = TRASH_DIR / day
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / (token + "_" + os.path.basename(src.rstrip(os.sep)))
    shutil.move(src, str(dest))
    _record(token, "trash", src, str(dest), reason)
    return token


def restore(token: str, force: bool = False) -> Dict[str, Any]:
    init()
    with _lock, _connect() as conn:
        row = conn.execute("SELECT * FROM undo_ops WHERE token=?", (str(token or ""),)).fetchone()
        if not row:
            return {"ok": False, "error": "undo token 不存在"}
        item = dict(row)
        if item["status"] != "ready":
            return {"ok": False, "error": "该操作已恢复或不可恢复", "status": item["status"]}
        original = item["original"]
        stored = item["stored"]
        if not os.path.exists(stored):
            return {"ok": False, "error": "备份/回收站文件已不存在", "path": stored}
        if os.path.exists(original) and not force:
            return {"ok": False, "error": "原路径已存在，未覆盖（可传 force=true）", "path": original}
        try:
            os.makedirs(os.path.dirname(original) or ".", exist_ok=True)
            if os.path.exists(original) and force:
                if os.path.isdir(original):
                    shutil.rmtree(original)
                else:
                    os.unlink(original)
            if item["kind"] == "trash":
                shutil.move(stored, original)
            else:
                shutil.copy2(stored, original)
        except OSError as exc:
            return {"ok": False, "error": "恢复失败: %s" % exc}
        conn.execute(
            "UPDATE undo_ops SET status='restored', restored_at=? WHERE token=?",
            (_now(), str(token)),
        )
        return {"ok": True, "token": token, "path": original, "kind": item["kind"]}


def list_ops(limit: int = 20, status: str = "") -> List[Dict[str, Any]]:
    init()
    limit = max(1, min(int(limit or 20), 200))
    sql = "SELECT * FROM undo_ops"
    args: List[Any] = []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    with _lock, _connect() as conn:
        rows = []
        for row in conn.execute(sql, args).fetchall():
            item = dict(row)
            item["meta"] = json.loads(item.get("meta") or "{}")
            rows.append(item)
        return rows


def gc(days: int = 30) -> int:
    """Delete finished/expired trash and snapshot files older than N days."""
    init()
    cutoff = time.time() - max(1, int(days)) * 86400
    removed = 0
    with _lock, _connect() as conn:
        rows = conn.execute("SELECT * FROM undo_ops").fetchall()
        for row in rows:
            item = dict(row)
            try:
                mtime = os.path.getmtime(item["stored"])
            except OSError:
                mtime = 0
            if mtime and mtime < cutoff and item["status"] in ("restored", "expired"):
                try:
                    if os.path.isdir(item["stored"]):
                        shutil.rmtree(item["stored"])
                    else:
                        os.unlink(item["stored"])
                    removed += 1
                except OSError:
                    pass
                conn.execute("UPDATE undo_ops SET status='expired' WHERE token=?", (item["token"],))
        return removed
