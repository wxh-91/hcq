# -*- coding: utf-8 -*-
"""Deterministic LLM record/replay boundary for the eval harness (P1).

All model traffic of the main backend funnels through ``ai.safe_api_request``
(and ``ai._try_backup``), which exchange an aiohttp ``ClientSession`` for a
``chat_session(timeout)`` provided here.

* Live mode (default): yields a real aiohttp session, exactly as before.
* Record mode (env ``HCQ_RECORD_LLM=1``): same live session, but every parsed
  200 response is appended to ``tests/eval/recordings/<day>.jsonl`` so new
  cases can be frozen from real traffic.
* Replay mode (``begin(responses)`` around a case): no network at all.  Each
  ``session.post(...)`` pops the next canned assistant message from the case
  queue and returns an OpenAI-shaped ``chat.completion`` payload.

Canned entries are either a full raw completion dict (``{"choices": [...]}``)
or a compact dict::

    {"model": "deepseek-flash",        # optional upstream model guard
     "content": "最终回答",             # optional
     "tool_calls": [{"name": "system_status", "arguments": {}}]}   # optional
"""
from __future__ import annotations

import contextvars
import json
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

_STATE: contextvars.ContextVar = contextvars.ContextVar("hcq_llm_replay", default=None)
_RECORD_LOCK = threading.Lock()

_ENV_TRUE = ("1", "true", "yes", "on")


class ReplayError(RuntimeError):
    """Replay queue is empty / mismatched — a fixture problem, not a model outage."""


# --------------------------------------------------------------------------- #
# mode helpers
# --------------------------------------------------------------------------- #

def replaying() -> bool:
    return _STATE.get() is not None


def recording() -> bool:
    return os.environ.get("HCQ_RECORD_LLM", "").strip().lower() in _ENV_TRUE


def record_dir() -> Path:
    override = os.environ.get("HCQ_RECORD_DIR")
    if override:
        return Path(override)
    root = os.environ.get("PROJECT_ROOT") or str(Path(__file__).resolve().parents[2])
    return Path(root) / "tests" / "eval" / "recordings"


def begin(responses: List[dict]) -> contextvars.Token:
    """Enter replay mode for the current async context with a response queue."""
    return _STATE.set({"queue": list(responses or []), "i": 0})


def end(token: Optional[contextvars.Token] = None) -> None:
    if token is not None:
        try:
            _STATE.reset(token)
            return
        except Exception:
            pass
    _STATE.set(None)


def consumed() -> int:
    st = _STATE.get()
    return int(st["i"]) if st else 0


def remaining() -> int:
    st = _STATE.get()
    if not st:
        return 0
    return len(st["queue"]) - int(st["i"])


# --------------------------------------------------------------------------- #
# canned response normalization
# --------------------------------------------------------------------------- #

def _to_raw(item: Any) -> dict:
    if not isinstance(item, dict):
        raise ReplayError("fixture llm_responses 条目不是对象: %r" % (item,))
    if isinstance(item.get("choices"), list):
        return item
    content = item.get("content", "")
    if content is None:
        content = ""
    tcs = item.get("tool_calls") or []
    message: Dict[str, Any] = {"role": "assistant", "content": str(content)}
    if tcs:
        out = []
        for idx, tc in enumerate(tcs):
            if not isinstance(tc, dict):
                continue
            if "function" in tc:
                out.append(tc)
                continue
            out.append({
                "id": tc.get("id") or ("call_eval_%d" % (idx + 1)),
                "type": "function",
                "function": {
                    "name": tc.get("name"),
                    "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                },
            })
        if out:
            message["tool_calls"] = out
    usage = item.get("usage")
    if not isinstance(usage, dict):
        usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    return {
        "id": "eval-chatcmpl",
        "object": "chat.completion",
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
        }],
        "usage": usage,
    }


def _next_raw(state: dict, data: dict) -> dict:
    queue = state["queue"]
    idx = int(state["i"])
    if idx >= len(queue):
        raise ReplayError(
            "LLM 回放队列已耗尽：第 %d 次请求 model=%s，请检查该 case 的 llm_responses 数量"
            % (idx + 1, data.get("model"))
        )
    item = queue[idx]
    state["i"] = idx + 1
    want = item.get("model") if isinstance(item, dict) else None
    got = data.get("model")
    if want and str(want) != str(got):
        raise ReplayError("回放模型不匹配：fixture=%s 实际请求=%s" % (want, got))
    return _to_raw(item)


# --------------------------------------------------------------------------- #
# response proxies
# --------------------------------------------------------------------------- #

class _ReplayResponse:
    def __init__(self, raw: dict):
        self._raw = raw
        self.status = 200

    async def text(self) -> str:
        return json.dumps(self._raw, ensure_ascii=False)

    async def json(self):
        return self._raw


class _ReplayPost:
    def __init__(self, state: dict, data: dict):
        self._state = state
        self._data = data

    async def __aenter__(self):
        return _ReplayResponse(_next_raw(self._state, self._data))

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _ReplaySession:
    def __init__(self, state: dict):
        self._state = state

    def post(self, url=None, *, json=None, headers=None, **kwargs):  # noqa: A002
        return _ReplayPost(self._state, json or {})


def _record_request(data: dict, raw: Any) -> None:
    try:
        msgs = data.get("messages") or []
        last_user = ""
        for m in reversed(msgs):
            if isinstance(m, dict) and m.get("role") == "user":
                last_user = str(m.get("content") or "")[:2000]
                break
        entry = {
            "ts": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "model": data.get("model"),
            "n_messages": len(msgs),
            "tools": len(data.get("tools") or []),
            "last_user": last_user,
            "response": raw,
        }
        path = record_dir() / (time.strftime("%Y-%m-%d") + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False)
        with _RECORD_LOCK:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass


class _RecordingResponse:
    def __init__(self, resp, data: dict):
        self._resp = resp
        self._data = data

    @property
    def status(self):
        return self._resp.status

    async def text(self):
        return await self._resp.text()

    async def json(self):
        raw = await self._resp.json()
        if self._resp.status == 200:
            _record_request(self._data, raw)
        return raw


class _RecordingPost:
    def __init__(self, cm, data: dict):
        self._cm = cm
        self._data = data

    async def __aenter__(self):
        resp = await self._cm.__aenter__()
        return _RecordingResponse(resp, self._data)

    async def __aexit__(self, exc_type, exc, tb):
        return await self._cm.__aexit__(exc_type, exc, tb)


class _RecordingSession:
    def __init__(self, real):
        self._real = real

    def post(self, url=None, *, json=None, headers=None, **kwargs):  # noqa: A002
        return _RecordingPost(self._real.post(url, json=json, headers=headers, **kwargs), json or {})


# --------------------------------------------------------------------------- #
# public entry used by ai.py
# --------------------------------------------------------------------------- #

@asynccontextmanager
async def chat_session(timeout: float):
    """Drop-in replacement for ``aiohttp.ClientSession(timeout=...)``."""
    state = _STATE.get()
    if state is not None:
        yield _ReplaySession(state)
        return
    import aiohttp

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as real:
        if recording():
            yield _RecordingSession(real)
        else:
            yield real