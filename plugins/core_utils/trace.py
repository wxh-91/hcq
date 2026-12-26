# -*- coding: utf-8 -*-
"""Small local JSONL span recorder and per-agent token budget.

No tracing SDK is required.  ContextVar keeps parent/child relations and the
mutable token ledger isolated between requests while still sharing the ledger
with asyncio child tasks created by the orchestrator.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Dict, Optional

_ROOT = os.environ.get("PROJECT_ROOT") or os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
_CURRENT: ContextVar[Optional["Span"]] = ContextVar("hcq_trace_span", default=None)
_TOKEN_SCOPE: ContextVar[Optional[dict]] = ContextVar("hcq_trace_token_budget", default=None)
_LOCK = threading.Lock()


@dataclass
class Span:
    trace_id: str
    span_id: str
    parent_id: str
    kind: str
    name: str
    attrs: Dict = field(default_factory=dict)
    status: str = "success"
    started: float = field(default_factory=time.perf_counter)


def _correlation() -> dict:
    try:
        from . import correlation
        return correlation.current()
    except Exception:
        return {}


def _directory() -> str:
    override = os.environ.get("HCQ_TRACE_DIR")
    if override:
        return override
    root = os.environ.get("PROJECT_ROOT") or _ROOT
    return os.path.join(root, "workspace", "traces")


def _as_int(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _account_tokens(sp: Span) -> None:
    if sp.kind != "llm_call":
        return
    scope = _TOKEN_SCOPE.get()
    if scope is None:
        return
    tokens_in = _as_int(sp.attrs.get("tokens_in"))
    tokens_out = _as_int(sp.attrs.get("tokens_out"))
    scope["tokens_in"] = _as_int(scope.get("tokens_in")) + tokens_in
    scope["tokens_out"] = _as_int(scope.get("tokens_out")) + tokens_out
    scope["calls"] = _as_int(scope.get("calls")) + 1


def _write(sp: Span, elapsed_ms: int) -> None:
    item = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "trace_id": sp.trace_id,
        "span_id": sp.span_id,
        "parent_id": sp.parent_id,
        "kind": sp.kind,
        "name": sp.name,
        "elapsed_ms": elapsed_ms,
        "status": sp.status,
        "attrs": sp.attrs,
    }
    try:
        directory = _directory()
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, time.strftime("%Y-%m-%d") + ".jsonl")
        raw = (json.dumps(item, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        with _LOCK:
            # One append/write per span prevents concurrent tasks from sharing a
            # buffered file object; tracing failure must never break the turn.
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            try:
                os.write(fd, raw)
            finally:
                os.close(fd)
    except Exception:
        pass


@contextmanager
def span(kind: str, name: str, **attrs):
    """Record one span; the yielded object allows ``attrs``/``status`` updates."""
    parent = _CURRENT.get()
    corr = _correlation()
    trace_id = (
        parent.trace_id if parent is not None
        else str(corr.get("turn_id") or "") or ("trace-" + uuid.uuid4().hex[:12])
    )
    sp = Span(
        trace_id=trace_id,
        span_id="sp-" + uuid.uuid4().hex[:12],
        parent_id=parent.span_id if parent is not None else "",
        kind=str(kind),
        name=str(name),
        attrs=dict(attrs),
    )
    token = _CURRENT.set(sp)
    try:
        yield sp
    except Exception as exc:
        sp.status = "error"
        sp.attrs.setdefault("error_type", type(exc).__name__)
        sp.attrs.setdefault("error", str(exc)[:240])
        raise
    finally:
        elapsed_ms = max(0, round((time.perf_counter() - sp.started) * 1000))
        try:
            _account_tokens(sp)
        finally:
            _CURRENT.reset(token)
        _write(sp, elapsed_ms)


def annotate(**attrs) -> None:
    """Add structured fields to the current span (a no-op outside a span)."""
    current = _CURRENT.get()
    if current is not None:
        current.attrs.update(attrs)


def fail(error: str = "") -> None:
    current = _CURRENT.get()
    if current is not None:
        current.status = "error"
        if error:
            current.attrs["error"] = str(error)[:240]


@contextmanager
def token_budget(limit: int):
    """Start a task-local token ledger.  Nested scopes reuse the outer ledger.

    A non-positive limit means unlimited.  asyncio child tasks inherit the same
    mutable scope, so parallel workers contribute to one orchestrator budget.
    """
    existing = _TOKEN_SCOPE.get()
    if existing is not None:
        yield existing
        return
    scope = {
        "limit": _as_int(limit), "tokens_in": 0, "tokens_out": 0, "calls": 0,
    }
    token = _TOKEN_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _TOKEN_SCOPE.reset(token)


def token_usage() -> dict:
    scope = _TOKEN_SCOPE.get()
    if scope is None:
        return {"limit": 0, "tokens_in": 0, "tokens_out": 0, "total": 0,
                "calls": 0, "exhausted": False}
    tokens_in = _as_int(scope.get("tokens_in"))
    tokens_out = _as_int(scope.get("tokens_out"))
    limit = _as_int(scope.get("limit"))
    total = tokens_in + tokens_out
    return {
        "limit": limit, "tokens_in": tokens_in, "tokens_out": tokens_out,
        "total": total, "calls": _as_int(scope.get("calls")),
        "exhausted": bool(limit > 0 and total >= limit),
    }


def budget_exhausted() -> bool:
    return bool(token_usage()["exhausted"])
