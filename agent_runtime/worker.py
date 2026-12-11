# -*- coding: utf-8 -*-
"""One sub-agent worker.

A worker has its own message list, its own tool whitelist, its own step
budget and its own event stream.  Tool execution still goes through
``admin.execute_tool_directly``; a worker cannot create another worker.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional

from . import config, events
from .llm import AgentLLMError, call_tools, model_for

logger = logging.getLogger(__name__)

_RESEARCH = {
    "web_search", "search_and_read", "read_webpage", "lc_web_search",
    "auth_http_request", "http_request", "query_knowledge", "recall_conversation",
    "read_file", "lc_pdf_extract", "lc_file_extract", "summarize_large_file",
    "json_query", "regex_extract", "text_diff",
}
_ANALYSIS = {
    "read_file", "lc_pdf_extract", "lc_file_extract", "summarize_large_file",
    "json_query", "regex_extract", "text_diff", "query_knowledge",
    "read_webpage", "search_and_read",
}
_WRITE = {
    "read_file", "write_file", "replace_line", "insert_line", "delete_line",
    "json_query", "regex_extract", "text_diff",
}
_CODE = {
    "execute_shell", "run_bash_script", "read_file", "write_file",
    "replace_line", "insert_line", "delete_line", "system_status",
}
_CAP_TOOLS = {
    "research": _RESEARCH,
    "analysis": _ANALYSIS,
    "write": _WRITE,
    "code": _CODE,
    "auto": _ANALYSIS | _RESEARCH | _WRITE,
}

_WORKER_PROMPT = """你是 HCQ 主 Agent 派出的子 Agent。你只负责当前子任务，不负责和用户寒暄。

【子任务】{title}
【目标】{goal}
【能力边界】{capability}
【允许使用的工具】{tools}
【已完成的前序结果】
{prior}

规则：
1. 只完成当前子任务；不要创建新的子 Agent，不要调用 agent_manager。
2. 需要外部事实时先调用工具核实；不能凭记忆编造结果。
3. 每个工具结果都要阅读；失败要如实记录，不要假装成功。
4. 完成后输出一段可直接交给主 Agent 的结果，包含结论、证据、未完成项。
5. 不要输出 Markdown 代码围栏；不要泄露密钥、令牌或内部路径。
"""


def allowed_tools(capability: str) -> List[str]:
    wanted = _CAP_TOOLS.get(str(capability or "auto"), _CAP_TOOLS["auto"])
    try:
        from admin import TOOLS
        return [name for name in sorted(wanted)
                if name in TOOLS and TOOLS[name].get("is_active", True)]
    except Exception:
        return sorted(wanted)


def _build_schemas(names: List[str]) -> List[dict]:
    out = []
    try:
        from admin import TOOLS, build_tool_schema
        for name in names:
            info = TOOLS.get(name)
            if not info or not info.get("is_active", True):
                continue
            try:
                out.append(build_tool_schema(name, info["func"], info.get("params_desc", {})))
            except Exception:
                continue
    except Exception:
        pass
    return out


def _brief_args(args: Any, limit: int = 280) -> str:
    if not isinstance(args, dict):
        return str(args)[:limit]
    safe = {}
    for k, v in args.items():
        if str(k).lower() in ("token", "secret", "password", "api_key", "confirmation_id"):
            safe[k] = "***"
        else:
            safe[k] = str(v)[:180]
    return json.dumps(safe, ensure_ascii=False)[:limit]


def _tool_status(result: Any) -> str:
    try:
        from plugins.core_utils.tool_ledger import infer_status
        return infer_status(result)
    except Exception:
        text = str(result)
        return "error" if any(x in text for x in ("失败", "错误", "异常", "超时", "Permission denied")) else "success"


async def run_worker(*, task_id: str, sub: dict, prior: str, user_id: str,
                     capability: str, fallback_model: str) -> Dict[str, Any]:
    """Run one isolated worker loop and return a JSON-friendly result."""
    sub_id = str(sub.get("id") or "s1")
    worker_id = "w-%s-%s" % (sub_id, task_id[-6:])
    tools = allowed_tools(capability)
    schemas = _build_schemas(tools)
    worker_model = model_for("large_executor", fallback_model)
    messages: List[dict] = [{
        "role": "system",
        "content": _WORKER_PROMPT.format(
            title=sub.get("title") or sub_id,
            goal=sub.get("goal") or "",
            capability=capability,
            tools=", ".join(tools) if tools else "（本能力无工具，仅做文本推理）",
            prior=(prior or "（无）")[: config.MAX_TASK_CONTEXT_CHARS],
        ),
    }, {
        "role": "user",
        "content": "现在执行这个子任务。需要工具就直接调用；完成后给出最终结果。",
    }]

    events.bus.publish(task_id, "worker_start", "开始处理：%s" % (sub.get("title") or sub_id),
                       sub_id=sub_id, level="progress",
                       detail="worker=%s capability=%s model=%s tools=%s" %
                              (worker_id, capability, worker_model, ", ".join(tools)))
    last_reply = ""
    last_tool_output = ""
    try:
        for step in range(1, config.MAX_WORKER_STEPS + 1):
            try:
                reply, tool_calls, reasoning = await call_tools(
                    worker_model, messages, schemas, timeout=config.WORKER_TIMEOUT // max(2, config.MAX_WORKER_STEPS)
                )
            except AgentLLMError as exc:
                # 执行器模型失败 → 换真正可用的备用模型重试一次，避免一个坏别名拖死整条子任务。
                alt_model = fallback_model
                if alt_model == worker_model:
                    alt_model = model_for("fallback", "")
                if not alt_model or alt_model == worker_model:
                    raise
                logger.warning("[agent] worker 模型 %s 失败，改用备用模型 %s: %s",
                               worker_model, alt_model, exc)
                events.bus.publish(
                    task_id, "thinking", "执行模型不可用，切换备用模型",
                    sub_id=sub_id, level="think",
                    detail="%s -> %s：%s" % (worker_model, alt_model, str(exc)[:200]),
                )
                worker_model = alt_model
                reply, tool_calls, reasoning = await call_tools(
                    worker_model, messages, schemas, timeout=config.WORKER_TIMEOUT // max(2, config.MAX_WORKER_STEPS)
                )
            last_reply = reply.strip()
            if reasoning or reply:
                thought = reasoning or reply
                events.bus.publish(
                    task_id,
                    "thinking",
                    "正在分析下一步",
                    sub_id=sub_id,
                    detail=thought[:1000],
                    level="think",
                )
            if not tool_calls:
                output = last_reply or last_tool_output or "子任务完成（无文本输出）"
                events.bus.publish(task_id, "worker_done", "完成：%s" % (sub.get("title") or sub_id),
                                   sub_id=sub_id, detail=output[:1000], level="done")
                return {"id": sub_id, "title": sub.get("title") or sub_id, "status": "success",
                        "output": output[:3000], "error": "", "worker_id": worker_id}

            assistant_msg = {"role": "assistant", "content": reply or "", "tool_calls": []}
            for tc in tool_calls:
                fn = tc.get("function") or {}
                args = fn.get("arguments") if isinstance(fn, dict) else {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        args = {}
                assistant_msg["tool_calls"].append({
                    "id": tc.get("id") or ("%s-%d" % (worker_id, step)),
                    "type": "function",
                    "function": {"name": fn.get("name") or "", "arguments": json.dumps(args, ensure_ascii=False)},
                })
            messages.append(assistant_msg)

            for tc in assistant_msg["tool_calls"]:
                fn = tc["function"]
                tool_name = str(fn.get("name") or "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                if tool_name not in tools:
                    result = "工具不在本子任务白名单：%s；允许：%s" % (tool_name, ", ".join(tools))
                    status = "error"
                else:
                    events.bus.publish(
                        task_id, "tool_call", "正在调用工具",
                        sub_id=sub_id, tool=tool_name,
                        detail="%s %s" % (tool_name, _brief_args(args)),
                        level="tool_call",
                    )
                    try:
                        from admin import execute_tool_directly
                        result = await execute_tool_directly(tool_name, args, user_id)
                    except Exception as exc:
                        result = "工具执行异常：%s" % str(exc)[:200]
                    status = _tool_status(result)
                    try:
                        from plugins.core_utils import tool_ledger
                        tool_ledger.record(tool_name, args, result, turn_id=task_id,
                                           call_id=tc.get("id", ""))
                    except Exception:
                        pass
                    events.bus.publish(
                        task_id, "tool_result",
                        "工具返回结果" if status == "success" else "工具返回失败",
                        sub_id=sub_id, tool=tool_name, status=status,
                        detail=str(result)[:900], level="tool_done" if status == "success" else "tool_error",
                    )
                last_tool_output = str(result)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id") or ("%s-%d" % (worker_id, step)),
                    "content": str(result)[:2500],
                })

        output = last_reply or last_tool_output or "达到最大步数，未形成最终结论"
        events.bus.publish(task_id, "worker_done", "达到步数上限：%s" % (sub.get("title") or sub_id),
                           sub_id=sub_id, detail=output[:1000], level="error")
        return {"id": sub_id, "title": sub.get("title") or sub_id, "status": "partial",
                "output": output[:3000], "error": "达到最大步数", "worker_id": worker_id}
    except asyncio.TimeoutError:
        events.bus.publish(task_id, "worker_done", "子任务超时：%s" % (sub.get("title") or sub_id),
                           sub_id=sub_id, detail="worker timeout", level="error")
        return {"id": sub_id, "title": sub.get("title") or sub_id, "status": "failed",
                "output": last_tool_output[:3000], "error": "子任务超时", "worker_id": worker_id}
    except AgentLLMError as exc:
        events.bus.publish(task_id, "worker_done", "模型调用失败：%s" % (sub.get("title") or sub_id),
                           sub_id=sub_id, detail=str(exc)[:300], level="error")
        return {"id": sub_id, "title": sub.get("title") or sub_id, "status": "failed",
                "output": last_tool_output[:3000], "error": str(exc)[:500], "worker_id": worker_id}
    except Exception as exc:
        logger.error("[agent] worker %s 异常: %s", worker_id, exc, exc_info=True)
        events.bus.publish(task_id, "worker_done", "子任务异常：%s" % (sub.get("title") or sub_id),
                           sub_id=sub_id, detail=str(exc)[:300], level="error")
        return {"id": sub_id, "title": sub.get("title") or sub_id, "status": "failed",
                "output": last_tool_output[:3000], "error": str(exc)[:500], "worker_id": worker_id}
