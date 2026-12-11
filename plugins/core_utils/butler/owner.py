# -*- coding: utf-8 -*-
"""Butler owner principal.

HTTP requests already carry host/role/api_key via trust.set_request_context().
Scheduled jobs, file watchers and CLI/agent runs do not.  This module gives
them one explicit owner identity instead of relying on an empty ContextVar
(which currently makes every danger tool fail with FORBIDDEN).
"""
from __future__ import annotations

import functools
import logging
import os
from typing import Any, Callable

from plugins.core_utils.trust import get_context, set_request_context, set_runtime

logger = logging.getLogger(__name__)

try:
    from cl import DEFAULT_ADMIN as _DEFAULT_ADMIN
except Exception:  # pragma: no cover - cl should always exist in this repo
    _DEFAULT_ADMIN = ""

OWNER_ID = str(os.getenv("HCQ_OWNER_ID") or _DEFAULT_ADMIN or "local-admin")
OWNER_HOST = str(os.getenv("HCQ_OWNER_HOST") or "127.0.0.1")
OWNER_ROLE = "admin"


def owner_id() -> str:
    return OWNER_ID


def is_owner(sender_id: Any) -> bool:
    return str(sender_id or "") == OWNER_ID


def has_context() -> bool:
    ctx = get_context()
    return bool(ctx.get("host") or ctx.get("role") or ctx.get("api_key") or ctx.get("user_id"))


def ensure_owner_context(source: str = "internal") -> bool:
    """Inject the owner principal when no request context exists.

    Returns True when a context was injected, False when an existing request
    context was left untouched.
    """
    if has_context():
        return False
    set_request_context(host=OWNER_HOST, api_key="", role=OWNER_ROLE, user_id=OWNER_ID)
    set_runtime(OWNER_ID)
    logger.info("[butler.owner] injected owner context source=%s owner=%s", source, OWNER_ID)
    return True


def owner_job(fn: Callable) -> Callable:
    """Decorator for scheduled / event-triggered jobs that must act as owner."""

    @functools.wraps(fn)
    async def _wrapper(*args: Any, **kwargs: Any):
        ensure_owner_context(source="job:%s" % getattr(fn, "__name__", "anonymous"))
        return await fn(*args, **kwargs)

    return _wrapper
