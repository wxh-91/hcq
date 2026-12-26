# -*- coding: utf-8 -*-
"""Engine 侧身份上下文：只在一次工具调用链内携带可信入口传来的身份。

身份来自 turn payload（dz.py 从 HTTP 请求的可信字段构造），不得从模型输出/工具参数读取。
"""
from __future__ import annotations

import contextvars
from typing import Any, Dict

_CTX: contextvars.ContextVar = contextvars.ContextVar("hcq_engine_identity", default=None)
_FIELDS = ("user_id", "role", "source", "turn_id", "session_id")


def set_identity(user_id: str = "", role: str = "", source: str = "",
                 turn_id: str = "", session_id: str = "", shadow: bool = False):
    data: Dict[str, Any] = {
        "user_id": str(user_id or ""),
        "role": str(role or ""),
        "source": str(source or ""),
        "turn_id": str(turn_id or ""),
        "session_id": str(session_id or ""),
        "shadow": bool(shadow),
    }
    return _CTX.set(data)


def reset_identity(token) -> None:
    try:
        _CTX.reset(token)
    except Exception:
        _CTX.set(None)


def current() -> Dict[str, Any]:
    return dict(_CTX.get() or {})


def payload_fields() -> Dict[str, Any]:
    """给 hcq_toolhost.py /call 的透传字段（只含非空项）。"""
    ident = current()
    out: Dict[str, Any] = {}
    for key in _FIELDS:
        if ident.get(key):
            out[key] = ident[key]
    if ident.get("shadow"):
        out["shadow"] = True
    return out