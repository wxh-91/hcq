# -*- coding: utf-8 -*-
"""LLM adapter for the agent runtime.

The main chat pipeline keeps owning key rotation, retries and model
resolution.  This module only adapts those existing primitives for planner,
worker and summarizer calls; it never invents a second model-selection rule.
"""
from __future__ import annotations

import logging
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)


class AgentLLMError(RuntimeError):
    pass


def _looks_like_error(text: str) -> bool:
    text = str(text or "").strip()
    if not text:
        return False
    markers = (
        "API HTTP 错误", "API 错误", "API 返回", "请求超时", "请求异常",
        "所有 Key 不可用", "未知模型", "备用配置", "权限不足",
    )
    return any(text.startswith(m) for m in markers)


def _resolve_fallback(fallback: str) -> str:
    """fallback 为空时实时读取 models.yaml 的 default_model（不写死模型名）。"""
    fb = str(fallback or "").strip()
    if fb:
        return fb
    try:
        from cl import get_default_model
        return get_default_model()
    except Exception:
        return ""


def model_for(role: str, fallback: str) -> str:
    """Resolve a historical role alias (large_planner/large_executor/...)."""
    fb = _resolve_fallback(fallback)
    try:
        from cl import resolve_model
        cfg = resolve_model(role)
        if cfg and str(cfg.get("kind") or "") != "c-end-web":
            return str(cfg.get("id") or cfg.get("model") or fb)
    except Exception:
        pass
    return fb


def safe_model(model: str, fallback: str) -> str:
    """Use the user's selected model when it is a normal API model."""
    fb = _resolve_fallback(fallback)
    try:
        from cl import resolve_model
        cfg = resolve_model(model)
        if cfg and str(cfg.get("kind") or "") != "c-end-web":
            return str(cfg.get("id") or cfg.get("model") or fb)
    except Exception:
        pass
    return fb


async def call_text(model: str, messages: list, timeout: int = 180) -> Tuple[str, str]:
    from ai import safe_api_request, get_last_reasoning
    reply, _ = await safe_api_request(messages, model=model, timeout=timeout, tools=None)
    reasoning = ""
    try:
        reasoning = get_last_reasoning()
    except Exception:
        pass
    if _looks_like_error(reply):
        raise AgentLLMError(str(reply)[:220])
    return str(reply or ""), reasoning


async def call_tools(model: str, messages: list, tools: list, timeout: int = 180) -> Tuple[str, Optional[List[dict]], str]:
    from ai import safe_api_request, get_last_reasoning
    reply, tool_calls = await safe_api_request(
        messages, model=model, timeout=timeout, tools=tools, tool_choice="auto"
    )
    reasoning = ""
    try:
        reasoning = get_last_reasoning()
    except Exception:
        pass
    if _looks_like_error(reply) and not tool_calls:
        raise AgentLLMError(str(reply)[:220])
    return str(reply or ""), tool_calls or [], reasoning
