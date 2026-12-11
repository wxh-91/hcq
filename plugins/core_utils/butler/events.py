# -*- coding: utf-8 -*-
"""Butler event hub skeleton: normalize, persist and fan out local events.

OS adapters (file watcher / clipboard / Android notifications) are deliberately
not included yet.  They only need to call emit_event(); salience and delivery
policy stay here so adapters remain dumb and replaceable.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

from . import store

logger = logging.getLogger(__name__)

_subscribers: List[Callable[[Dict[str, Any]], None]] = []

_HIGH_SIGNAL_WORDS = (
    "转账", "验证码", "紧急", "会议", "逾期", "失败", "报警", "异常",
    "deadline", "urgent", "error", "failed",
)


def score_event(kind: str, payload: Optional[Dict[str, Any]] = None) -> float:
    """Cheap deterministic salience; replace with a classifier later."""
    text = (str(kind or "") + " " + store.dumps(payload or {})).lower()
    score = 0.2
    if "notification" in text:
        score += 0.2
    if "file" in text:
        score += 0.1
    if "error" in text or "failed" in text:
        score += 0.3
    if any(w.lower() in text for w in _HIGH_SIGNAL_WORDS):
        score += 0.3
    return round(min(score, 1.0), 3)


def emit_event(
    source: str,
    kind: str,
    payload: Optional[Dict[str, Any]] = None,
    *,
    salience: Optional[float] = None,
) -> Dict[str, Any]:
    payload = payload or {}
    score = score_event(kind, payload) if salience is None else float(salience)
    ts = store.now()
    with store.connect() as conn:
        cur = conn.execute(
            "INSERT INTO events(source, kind, ts, salience, payload, handled) VALUES(?,?,?,?,?,0)",
            (str(source or "local"), str(kind or "generic"), ts, score, store.dumps(payload)),
        )
        event = {
            "id": int(cur.lastrowid),
            "source": str(source or "local"),
            "kind": str(kind or "generic"),
            "ts": ts,
            "salience": score,
            "payload": payload,
            "handled": 0,
        }
    for callback in list(_subscribers):
        try:
            callback(dict(event))
        except Exception as exc:
            logger.warning("[butler.events] subscriber failed: %s", exc)
    return event


def recent_events(limit: int = 50, min_salience: float = 0.0) -> List[Dict[str, Any]]:
    limit = max(1, min(int(limit or 50), 500))
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT id, source, kind, ts, salience, payload, handled FROM events "
            "WHERE salience>=? ORDER BY id DESC LIMIT ?",
            (float(min_salience), limit),
        ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["payload"] = store.loads(item.get("payload"), {})
            out.append(item)
        return out


def mark_handled(event_id: int) -> bool:
    with store.connect() as conn:
        cur = conn.execute("UPDATE events SET handled=1 WHERE id=?", (int(event_id),))
        return cur.rowcount > 0


def subscribe(callback: Callable[[Dict[str, Any]], None]) -> Callable[[], None]:
    """Register an in-process callback; returns an unsubscribe function."""
    _subscribers.append(callback)

    def _unsubscribe() -> None:
        try:
            _subscribers.remove(callback)
        except ValueError:
            pass

    return _unsubscribe
