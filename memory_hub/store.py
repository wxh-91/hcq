# -*- coding: utf-8 -*-
"""SQLite storage for the new memory center."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Optional

SCHEMA_VERSION = 1
_DB_REL = Path("workspace") / "memory_hub" / "memory_hub.sqlite3"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memories (
    memory_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'fact',
    content TEXT NOT NULL,
    state_text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    confidence REAL NOT NULL DEFAULT 0.8,
    importance REAL NOT NULL DEFAULT 0.5,
    source TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_accessed_at TEXT NOT NULL,
    access_count INTEGER NOT NULL DEFAULT 0,
    supersedes TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_mh_memories_status ON memories(status);
CREATE INDEX IF NOT EXISTS idx_mh_memories_kind ON memories(kind);
CREATE INDEX IF NOT EXISTS idx_mh_memories_fingerprint ON memories(fingerprint);
CREATE TABLE IF NOT EXISTS memory_provenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id TEXT NOT NULL,
    archive_id TEXT NOT NULL,
    relation TEXT NOT NULL DEFAULT 'created_from',
    created_at TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(memory_id, archive_id, relation)
);
CREATE INDEX IF NOT EXISTS idx_mh_prov_memory ON memory_provenance(memory_id);
CREATE INDEX IF NOT EXISTS idx_mh_prov_archive ON memory_provenance(archive_id);
CREATE TABLE IF NOT EXISTS memory_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mh_events_memory ON memory_events(memory_id);
CREATE TABLE IF NOT EXISTS legacy_imports (
    import_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_kind TEXT NOT NULL,
    source_path TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    legacy_id TEXT NOT NULL DEFAULT '',
    imported_memory_id TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    UNIQUE(source_kind, source_path, legacy_id, source_hash)
);
CREATE INDEX IF NOT EXISTS idx_mh_legacy_memory ON legacy_imports(imported_memory_id);
"""


def _root(root: Optional[Any] = None) -> Path:
    if root is not None:
        return Path(root)
    env = str(os.environ.get("PROJECT_ROOT") or "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent


def db_path(root: Optional[Any] = None) -> Path:
    base = _root(root)
    directory = (base / "workspace" / "memory_hub").resolve()
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    return base / _DB_REL


def connect(root: Optional[Any] = None) -> sqlite3.Connection:
    path = db_path(root)
    existed = path.exists()
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(_SCHEMA)
        conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        conn.commit()
        if not existed:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    except Exception:
        conn.close()
        raise
    return conn