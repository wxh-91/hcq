# -*- coding: utf-8 -*-
"""In-process event fan-out for the agent runtime.

Every event is persisted before it is pushed to subscribers.  The SSE route
can therefore replay a task's log after a page reload; live subscribers get
the same event object immediately.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Dict, List, Optional, Set

from . import store

logger = logging.getLogger(__name__)

_MAX_DETAIL = 1200
_MAX_SUMMARY = 160
_ALL = "*"


def _clip(text, limit: int) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= limit else text[:limit] + "…"


def scrub(text, *, guard: bool = True) -> str:
    """Redact keys/tokens before a work-log line reaches the browser; non-thinking lines also pass reply_guard."""
    text = "" if text is None else str(text)
    try:
        from plugins.core_utils.log_redact import redact
        text = redact(text)
    except Exception:
        pass
    if guard:
        try:
            from plugins.core_utils.reply_guard import guard_event
            text = guard_event(text)
        except Exception:
            pass
    return _clip(text, _MAX_DETAIL)


class EventBus:
    def __init__(self):
        self._subs: Dict[str, Set[asyncio.Queue]] = {}

    def subscribe(self, task_id: Optional[str] = None) -> asyncio.Queue:
        key = str(task_id or _ALL)
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._subs.setdefault(key, set()).add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue, task_id: Optional[str] = None) -> None:
        key = str(task_id or _ALL)
        bucket = self._subs.get(key)
        if bucket:
            bucket.discard(q)
            if not bucket:
                self._subs.pop(key, None)

    def _push(self, task_id: str, event: dict) -> None:
        for key in (str(task_id), _ALL):
            for q in list(self._subs.get(key) or []):
                try:
                    if q.full():
                        q.get_nowait()
                    q.put_nowait(event)
                except Exception:
                    pass

    def publish(self, task_id: str, kind: str, summary: str, *, sub_id: str = "",
                detail: str = "", tool: str = "", status: str = "", level: str = "info",
                meta: Optional[dict] = None) -> dict:
        _guard = kind != "thinking"
        event = store.append_event(
            task_id, sub_id=sub_id, kind=kind, level=level,
            summary=_clip(scrub(summary, guard=_guard), _MAX_SUMMARY),
            detail=scrub(detail, guard=_guard), tool=str(tool or ""), status=str(status or ""),
            meta=meta or {},
        )
        self._push(task_id, event)
        return event

    def replay(self, task_id: Optional[str] = None, limit: int = 40) -> List[dict]:
        if task_id:
            return store.get_events(task_id, limit=limit)
        return store.recent_events(limit=limit)


bus = EventBus()
