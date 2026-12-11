# -*- coding: utf-8 -*-
"""Append-only audit line for engine tool calls (same fields as the legacy log)."""
import json
import time

from . import config

AUDIT_LOG = config.rpath("ENGINE_AUDIT_FILE", "audit.log")


def write(tool: str, args, status: str, result: str, elapsed: float,
          session_id: str = "", user_id: str = "", turn_id: str = "",
          shadow: bool = False) -> None:
    try:
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "tool": tool,
            "args": args if isinstance(args, (dict, list)) else str(args),
            "sender_id": user_id or "engine",
            "status": status,
            "elapsed": round(elapsed, 3),
            "result_preview": (result or "")[:200],
            "session_id": session_id,
            "user_id": user_id,
            "turn_id": turn_id,
            "engine": "graph-shadow" if shadow else "graph-v1",
        }
        with open(AUDIT_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass
