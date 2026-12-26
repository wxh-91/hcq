# -*- coding: utf-8 -*-
"""New memory-center storage (independent of memory.json structure).

This package is the new memory center authorized on 2026-12-26:
- raw memory intake stays in memory_raw_archive (original text immutable)
- long-term memories live in a separate SQLite database under
  workspace/memory_hub/memory_hub.sqlite3
- provenance/links/audit events and legacy import snapshots preserve traceability

It never modifies the legacy memory.json / episodic.log / knowledge.db.
"""
from .store import SCHEMA_VERSION, connect, db_path
from .service import MemoryHub, get_hub

__all__ = ["SCHEMA_VERSION", "connect", "db_path", "MemoryHub", "get_hub"]