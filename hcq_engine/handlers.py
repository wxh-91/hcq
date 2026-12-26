# -*- coding: utf-8 -*-
"""Handlers for the Phase B graph engine.

Event chain (edgeless, every hop is an explicit Goto):
    on_turn_start -> on_before_request -> on_request -> on_after_request
        -> on_tool_calling -> on_request ...   (tool loop)
        -> on_turn_end -> on_agent_end -> END
"""
import json
import time
from datetime import datetime
from typing import Any, Dict

from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, SystemMessage, ToolMessage
from langgraph.graph import END
from langgraph.runtime import Runtime
from miaoli_pipeline.actions import Abort, Goto

from . import audit, config, prompts, tools
from .state import GraphContext, GraphState

HIGH = 100
MEDIUM = 50
NORMAL = 0
LOW = -10
LOWEST = -100
HIGHEST = 1000
MINIMUM = -9999


# ---------------------------------------------------------------- helpers

def _last_ai(messages) -> AIMessage | None:
    for msg in reversed(messages or []):
        if isinstance(msg, AIMessage):
            return msg
    return None


def _tool_map(surface) -> Dict[str, Any]:
    return {tool.name: tool for tool in (surface.tools if surface else [])}


def _as_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            else:
                parts.append(str(item))
        return "".join(parts)
    return "" if content is None else str(content)


# ---------------------------------------------------------------- on_turn_start

async def build_client(state: GraphState, runtime: Runtime[GraphContext]) -> None:
    """建模型客户端与工具面，只在本次调用缺失时建一次。"""
    ctx = runtime.context
    if ctx.get("client") is None:
        from .model import build_client as _build

        name, client = _build()
        ctx["client"] = client
        ctx["model_name"] = name
        text = ""
        for msg in reversed(state.get("messages") or []):
            if isinstance(msg, HumanMessage):
                text = _as_text(msg.content)
                break
        ctx["tool_surface"] = await tools.build_surface(
            allow_shell=bool(ctx.get("allow_shell")), text=text)
    return None


async def reset_turn(state: GraphState, runtime: Runtime[GraphContext]) -> Dict[str, Any]:
    """每轮清空轮次计数与轨迹；messages 不动（那是跨轮记忆）。"""
    from langgraph.types import Overwrite

    return {"rounds": 0, "reply": "", "trace": Overwrite([])}


async def load_prompt_sections(state: GraphState, runtime: Runtime[GraphContext]) -> Dict[str, Any]:
    """每轮写入基础提示词段；分段字典由 SectionPatch 合并，不会重复堆叠。"""
    return {"prompts": dict(prompts.BASE_SECTIONS)}


async def inject_time(state: GraphState, runtime: Runtime[GraphContext]) -> Dict[str, Any]:
    """时间只在本轮开始时注入一次，工具循环里不再追加。

    走 HumanMessage 而不是 system：system 前缀保持不变，前缀缓存才不会被时间戳打穿。
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S %A")
    return {"messages": [HumanMessage(content="[time-inject] 当前本机时间：%s（CST）" % now)]}


async def route_after_turn_start(state: GraphState, runtime: Runtime[GraphContext]) -> Any:
    return Goto(goto="on_before_request")


async def plugin_hooks_turn_start(state: GraphState,
                                  runtime: Runtime[GraphContext]) -> Dict[str, Any]:
    from .hooks import dispatch

    return await dispatch("on_turn_start", state, runtime)


# ---------------------------------------------------------------- on_before_request

async def guard_rounds(state: GraphState, runtime: Runtime[GraphContext]) -> Any:
    rounds = int(state.get("rounds") or 0)
    limit = int(runtime.context.get("max_rounds") or 8)
    if rounds >= limit:
        return Abort(reason="工具循环达到上限 %d 轮" % limit)
    return None


async def fix_pending_tool_calls(state: GraphState, runtime: Runtime[GraphContext]) -> Dict[str, Any]:
    """有请求没返回：给缺返回的 tool_call 补一条合成 ToolMessage。"""
    messages = state.get("messages") or []
    answered = {m.tool_call_id for m in messages if isinstance(m, ToolMessage)}
    patches = []
    for msg in messages:
        if not isinstance(msg, AIMessage):
            continue
        for call in (msg.tool_calls or []):
            if call.get("id") not in answered:
                patches.append(ToolMessage(
                    content="工具未返回（框架补齐，视为失败）",
                    tool_call_id=call.get("id") or "",
                    name=call.get("name") or "",
                    status="error",
                ))
    return {"messages": patches} if patches else None


async def fix_orphan_tool_messages(state: GraphState, runtime: Runtime[GraphContext]) -> Dict[str, Any]:
    """有返回没请求：删掉找不到发起方的 ToolMessage。"""
    messages = state.get("messages") or []
    known = set()
    for msg in messages:
        if isinstance(msg, AIMessage):
            for call in (msg.tool_calls or []):
                if call.get("id"):
                    known.add(call["id"])
    orphans = [RemoveMessage(id=m.id) for m in messages
               if isinstance(m, ToolMessage) and m.tool_call_id not in known and m.id]
    return {"messages": orphans} if orphans else None


async def route_after_before_request(state: GraphState, runtime: Runtime[GraphContext]) -> Any:
    return Goto(goto="on_request")


async def plugin_hooks_before_request(state: GraphState,
                                      runtime: Runtime[GraphContext]) -> Dict[str, Any]:
    from .hooks import dispatch

    return await dispatch("on_before_request", state, runtime)


# ---------------------------------------------------------------- on_request

async def call_llm(state: GraphState, runtime: Runtime[GraphContext]) -> Dict[str, Any]:
    ctx = runtime.context
    client = ctx.get("client")
    surface = ctx.get("tool_surface")
    system_text = prompts.render(state.get("prompts"))
    history = [m for m in (state.get("messages") or []) if not isinstance(m, SystemMessage)]
    payload = ([SystemMessage(content=system_text)] if system_text else []) + history

    bound = client.bind_tools([tools.openai_def(t) for t in surface.tools]) if surface and surface.tools else client
    started = time.time()
    try:
        assistant = await bound.ainvoke(payload)
        error = ""
    except Exception as exc:  # noqa: BLE001
        assistant = AIMessage(content="⚠️ 模型通道失败：%s" % str(exc)[:300])
        error = str(exc)[:300]
    elapsed = round(time.time() - started, 2)

    return {
        "messages": [assistant],
        "rounds": int(state.get("rounds") or 0) + 1,
        "trace": [{
            "step": "llm",
            "elapsed": elapsed,
            "tools": len(surface.tools) if surface else 0,
            "tool_calls": len(assistant.tool_calls or []),
            "error": error,
        }],
    }


# ---------------------------------------------------------------- on_after_request

async def route_to_after_request(state: GraphState, runtime: Runtime[GraphContext]) -> Any:
    return Goto(goto="on_after_request")


async def route_after_request(state: GraphState, runtime: Runtime[GraphContext]) -> Any:
    last = _last_ai(state.get("messages"))
    if last is not None and last.tool_calls:
        return Goto(goto="on_tool_calling")
    return Goto(goto="on_turn_end")


# ---------------------------------------------------------------- on_tool_calling

def repeat_key(tool_name: str, args) -> str:
    """工具+参数判重 key（worker 与 engine 共用，防止两份规则漂移）。"""
    return "%s|%s" % (str(tool_name or ""), json.dumps(args or {}, ensure_ascii=False, sort_keys=True)[:300])


async def invoke_tools(state: GraphState, runtime: Runtime[GraphContext]) -> Dict[str, Any]:
    ctx = runtime.context
    surface = ctx.get("tool_surface")
    tools = _tool_map(surface)
    last = _last_ai(state.get("messages"))
    results = []
    trace = []
    seen = ctx.get("_tool_seen")
    if seen is None:
        seen = {}
        ctx["_tool_seen"] = seen
    repeat_limit = int(config.get("ENGINE_TOOL_REPEAT_LIMIT", 2))
    # 身份只从本轮可信 context 写入工具调用链，随 RemoteTool 透传给 hcq_toolhost.py。
    from . import identity as _identity
    token = _identity.set_identity(
        user_id=str(ctx.get("user_id") or ""),
        role=str(ctx.get("role") or ""),
        source=str(ctx.get("source") or ""),
        turn_id=str(ctx.get("turn_id") or ""),
        session_id=str(ctx.get("session_id") or ""),
        shadow=bool(ctx.get("shadow")),
    )
    try:
        for call in (last.tool_calls or [] if last else []):
            name = call.get("name") or ""
            args = call.get("args") or {}
            key = repeat_key(name, args)
            seen[key] = seen.get(key, 0) + 1
            tool = tools.get(name)
            started = time.time()
            if seen[key] > repeat_limit:
                content, status = ("同一工具、同一参数本轮已调用 %d 次，判定为循环，已拦截。" % repeat_limit,
                                   "error")
            elif tool is None:
                content, status = "工具不在本轮工具面内：%s" % name, "error"
            else:
                _gate_deny = None
                try:
                    from governance.integration import NATIVE_TOOL_NAMES as _NATIVE, check_engine_tool_gate
                    if name in _NATIVE:
                        _dec = check_engine_tool_gate(name, ctx, args)
                        if _dec.get("action") == "deny":
                            _gate_deny = "%s (error_code=%s)" % (_dec.get("reason"), _dec.get("code"))
                except Exception as _gate_err:
                    _gate_deny = "契约门禁异常，失败关闭 (error_code=CONTRACT_GATE_ERROR): %s" % _gate_err
                if _gate_deny:
                    content, status = "契约门禁拒绝: " + _gate_deny, "error"
                else:
                    try:
                        content = _as_text(await tool.ainvoke(args))
                        status = "success"
                    except Exception as exc:  # noqa: BLE001
                        content, status = "工具异常: %s" % exc, "error"
            elapsed = time.time() - started
            results.append(ToolMessage(
                content=content, tool_call_id=call.get("id") or "", name=name,
                status="success" if status == "success" else "error",
            ))
            audit.write(name, args, status, content, elapsed,
                        session_id=ctx.get("session_id", ""), user_id=ctx.get("user_id", ""),
                        turn_id=ctx.get("turn_id", ""), shadow=bool(ctx.get("shadow")))
            trace.append({"step": "tool", "tool": name, "status": status, "elapsed": round(elapsed, 2)})
    finally:
        _identity.reset_identity(token)
    return {"messages": results, "trace": trace} if results else None


async def route_to_request(state: GraphState, runtime: Runtime[GraphContext]) -> Any:
    return Goto(goto="on_request")


# ---------------------------------------------------------------- on_turn_end

async def finish_turn(state: GraphState, runtime: Runtime[GraphContext]) -> Any:
    last = _last_ai(state.get("messages"))
    reply = _as_text(last.content) if last is not None else ""
    ctx = runtime.context
    try:
        # 影子回复只写 shadow.jsonl，不能污染真实会话/后续记忆检索。
        if (ctx.get("source") or "") != "shadow":
            from plugins.core_utils.conversation_log import append as _log

            _log(ctx.get("session_id", ""), "assistant", reply,
                 user_id=ctx.get("user_id", ""), source=ctx.get("source") or "engine",
                 scope=ctx.get("session_id", ""), turn_id=ctx.get("turn_id", ""))
    except Exception:
        pass
    return {"reply": reply, "trace": [{"step": "reply", "chars": len(reply)}]}


async def route_to_agent_end(state: GraphState, runtime: Runtime[GraphContext]) -> Any:
    return Goto(goto="on_agent_end")


# ---------------------------------------------------------------- on_agent_end

async def check_output(state: GraphState, runtime: Runtime[GraphContext]) -> Any:
    messages = state.get("messages") or []
    if not messages or not isinstance(messages[-1], AIMessage):
        return Abort(reason="本轮最后一条不是助手回复")
    return None


async def route_end(state: GraphState, runtime: Runtime[GraphContext]) -> Any:
    return Goto(goto=END)
