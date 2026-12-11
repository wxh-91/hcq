# -*- coding: utf-8 -*-
"""把插件注册的事件钩子接进图事件链。

插件钩子签名：``handler(state, context) -> dict | None``，可同步可异步。
返回的 dict 作为本轮 state 增量合并：messages 追加、prompts 合并、其余覆盖。
单个钩子抛异常只跳过它，不影响整轮对话。
"""
from inspect import isawaitable
from typing import Any, Dict, Optional

from langgraph.runtime import Runtime

from .state import GraphContext, GraphState


def _merge(into: Dict[str, Any], patch: Dict[str, Any]) -> None:
    for key, value in patch.items():
        if key == "messages":
            into.setdefault("messages", []).extend(value or [])
        elif key == "prompts":
            into.setdefault("prompts", {}).update(value or {})
        else:
            into[key] = value


async def dispatch(event: str, state: GraphState,
                   runtime: Runtime[GraphContext]) -> Optional[Dict[str, Any]]:
    try:
        from hcq_plugins import get_host

        host = await get_host()
    except Exception:
        return None

    handlers = host.api.event_handlers(event)
    if not handlers:
        return None

    merged: Dict[str, Any] = {}
    for _priority, handler in handlers:
        try:
            out = handler(state, runtime.context)
            if isawaitable(out):
                out = await out
        except Exception:
            continue
        if isinstance(out, dict) and out:
            _merge(merged, out)
    return merged or None
