# -*- coding: utf-8 -*-
"""Append-only raw conversation log (Stage 1 of the memory ladder).

One JSON line per message, one file per day, under ``workspace/conversations``.
The log is deliberately dumb: no classification, no summarisation, no vectors.
It exists so a restart can still answer "what was said and what failed".
"""
import json
import os
import threading
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOG_DIR = Path(os.environ.get("HCQ_CONVERSATION_DIR") or (ROOT / "workspace" / "conversations"))

_LOCK = threading.Lock()


def _day(ts: str = "") -> str:
    if ts:
        return ts[:10]
    return datetime.now().strftime("%Y-%m-%d")


def _file_for(day: str) -> Path:
    return LOG_DIR / (day + ".jsonl")


def append(session_id: str, role: str, content: str, *, user_id: str = "",
           source: str = "chat", scope: str = "", turn_id: str = "",
           tool_call_id: str = "") -> None:
    """Best-effort append; never raise into the conversation path."""
    ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    record = {
        "ts": ts,
        "session_id": str(session_id or ""),
        "user_id": str(user_id or ""),
        "role": str(role or ""),
        "content": content if isinstance(content, str) else str(content or ""),
        "source": str(source or "chat"),
        "scope": str(scope or session_id or ""),
        "turn_id": str(turn_id or ""),
    }
    if tool_call_id:
        record["tool_call_id"] = str(tool_call_id)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False)
        with _LOCK:
            with open(_file_for(_day(ts)), "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass


def iter_records(date: str = "", session_id: str = "", keyword: str = "", limit: int = 0):
    """Yield records newest-first across daily files, filtered in memory."""
    if date:
        files = [_file_for(date)]
    else:
        files = sorted(LOG_DIR.glob("*.jsonl"), reverse=True)
    emitted = 0
    for path in files:
        if not path.exists():
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                lines = fh.readlines()
        except Exception:
            continue
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if session_id and rec.get("session_id") != session_id:
                continue
            if keyword and keyword not in str(rec.get("content", "")):
                continue
            yield rec
            emitted += 1
            if limit and emitted >= limit:
                return


def contains_messages(session_id: str, messages: list) -> bool:
    """Verify that every message has an exact raw archive copy before compaction.

    The comparison is a multiset so repeated identical turns are accounted for.
    Any read/parse failure conservatively returns False and blocks history loss.
    """
    from collections import Counter

    def key(role, content):
        text = content if isinstance(content, str) else str(content or "")
        return str(role or ""), text

    required = Counter(key(m.get("role"), m.get("content")) for m in messages)
    if not required:
        return True
    try:
        for rec in iter_records(session_id=session_id):
            k = key(rec.get("role"), rec.get("content"))
            if required.get(k, 0):
                required[k] -= 1
                if required[k] == 0:
                    del required[k]
            if not required:
                return True
    except Exception:
        return False
    return not required
