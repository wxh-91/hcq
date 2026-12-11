# -*- coding: utf-8 -*-
"""Request-scoped correlation ids shared by memory, audit and tool ledger.

The values live in ContextVar so concurrent requests in the same process do
not overwrite each other.  Tools called inside the same task see the ids set
when the user turn starts.
"""
from contextvars import ContextVar

_SESSION = ContextVar("hcq_session_id", default="")
_USER = ContextVar("hcq_user_id", default="")
_TURN = ContextVar("hcq_turn_id", default="")


def set_current(session_id: str = "", user_id: str = "", turn_id: str = "") -> None:
    if session_id:
        _SESSION.set(str(session_id))
    if user_id:
        _USER.set(str(user_id))
    if turn_id:
        _TURN.set(str(turn_id))


def current() -> dict:
    return {
        "session_id": _SESSION.get(),
        "user_id": _USER.get(),
        "turn_id": _TURN.get(),
    }
