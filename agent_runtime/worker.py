# -*- coding: utf-8 -*-
"""One sub-agent worker.

A worker has its own message list, its own tool whitelist, its own step
budget and its own event stream.  Tool execution still goes through
``admin.execute_tool_directly``; a worker cannot create another worker.

P2 additions: error_type classification, loop detection, resume-safe receipt
reuse.  The worker never exposes raw model reasoning in events or logs.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from typing import Any, Dict, List, Optional

from . import config, events
from .control import TaskControlStop, control_boundary
from .llm import AgentLLMError, call_tools, model_for

logger = logging.getLogger(__name__)

_RESEARCH = {
    "web_search", "search_and_read", "read_webpage", "lc_web_search",
    "auth_http_request", "http_request", "query_knowledge", "recall_conversation",
    "read_file", "list_dir", "lc_pdf_extract", "lc_file_extract", "summarize_large_file",
    "json_query", "regex_extract", "text_diff",
}
_ANALYSIS = {
    "read_file", "list_dir", "lc_pdf_extract", "lc_file_extract", "summarize_large_file",
    "json_query", "regex_extract", "text_diff", "query_knowledge",
    "read_webpage", "search_and_read",
}
_WRITE = {
    "read_file", "list_dir", "write_file", "delete_file", "replace_line", "insert_line",
    "delete_line", "json_query", "regex_extract", "text_diff",
}
_CODE = {
    "execute_shell", "run_bash_script", "read_file", "list_dir", "write_file", "delete_file",
    "replace_line", "insert_line", "delete_line", "system_status",
}
_CAP_TOOLS = {
    "research": _RESEARCH,
    "analysis": _ANALYSIS,
    "write": _WRITE,
    "code": _CODE,
    "auto": _ANALYSIS | _RESEARCH | _WRITE,
}

# 有副作用的工具：恢复/续跑时若账本里已有同参数的成功回执，直接复用，不重复执行。
_SIDE_EFFECT_TOOLS = {
    "write_file", "delete_file", "replace_line", "insert_line", "delete_line",
    "run_bash_script", "execute_shell", "aup_execute_shell", "clean_media",
    "backup_project", "deliver_file", "deliver_image", "download_file",
}

# 单用户局域网工具：参数值直接展示（超长截断），不做敏感字段掩码
_SENSITIVE_ARG_KEYS = ()
# 大内容参数：事件流只显示长度，不贴全文
_BULKY_ARG_KEYS = ("script_content", "content", "new_content", "body", "json_body", "data")

_WORKER_PROMPT = """你是 HCQ 主 Agent 派出的子 Agent。你只负责当前子任务，不负责和用户寒暄。

【子任务】{title}
【目标】{goal}
【能力边界】{capability}
【验收证据】{evidence}
【失败退路】{on_fail}
【允许使用的工具】{tools}
【用户近期对话】
{context}
【已完成的前序结果】
{prior}

规则：
1. 只完成当前子任务；不要创建新的子 Agent，不要调用 agent_manager。
2. 需要外部事实时先调用工具核实；不能凭记忆编造结果。
3. 每个工具结果都要阅读；失败要如实记录，不要假装成功。
4. 完成后输出一段可直接交给主 Agent 的结果，包含结论、证据、未完成项。
5. 不要输出 Markdown 代码围栏或完整工具调用 JSON；文件路径、参数名、参数值（包括主人索要的密钥等）属于可引用的证据，用自然语言原样写即可。
6. 只有「验收证据」里写的东西真的出现了，才算完成；证据不成立就按「失败退路」处理，并在结果第一行写：未达成：<原因>。
7. 看目录/找文件时，如果可用工具里有 list_dir 就用它列目录，不要用 read_file 去猜目录或猜路径；删除文件用 delete_file（若可用），不要用改行工具凑；都没有就按失败退路上报，不要猜。
8. 本子任务内同一工具、同一参数重复调用会被拦截；同一类失败连续出现时要换方法或按失败退路上报，不要反复重试同一个失败调用。
9. 用户目标里提到“之前/上次/再试/那个文件”等指代时，先在【用户近期对话】里核对具体对象，不要凭空猜文件名或端口。
10. 规则里已经定义清楚的词（例如“敏感信息/内部参数”）直接按定义执行，不要在思考里反复纠结“这算不算/指的是什么”；不确定的事实查【用户近期对话】或用工具核实。说明问题时用自然语言：文件 X 中的参数 Y 值为 Z。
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
                out.append(build_tool_schema(name, info["func"], info.get("params_desc", {}), info.get("description", "")))
            except Exception:
                continue
    except Exception:
        pass
    return out


def _brief_args(args: Any, limit: int = 280) -> str:
    """自然语言参数摘要（禁止 JSON 花括号 / 完整 payload；超长截断）。"""
    if not isinstance(args, dict):
        return str(args)[:limit]
    parts = []
    for k, v in args.items():
        kl = str(k).lower()
        raw = str(v)
        if kl in _BULKY_ARG_KEYS or len(raw) > 200:
            parts.append("%s=（已省略，%d 字）" % (k, len(raw)))
            continue
        val = re.sub(r"\s+", " ", raw).strip()
        if len(val) > 80:
            val = val[:80] + "…"
        parts.append("%s=%s" % (k, val))
    return "，".join(parts)[:limit]


def _tool_status(result: Any) -> str:
    try:
        from plugins.core_utils.tool_ledger import infer_status
        return infer_status(result)
    except Exception:
        text = str(result)
        return "error" if any(x in text for x in ("失败", "错误", "异常", "超时", "Permission denied")) else "success"


def _evidence_tokens(text: str) -> List[str]:
    """把「验收证据」压成可核对的 token：引号内容、路径/数字/退出码/字段值。"""
    raw = str(text or "")
    toks: List[str] = []
    for m in re.finditer(r"[「“\"']([^」”\"']{2,40})[」”\"']", raw):
        toks.append(m.group(1))
    for m in re.finditer(r"[A-Za-z0-9_./\\:-]{3,}", raw):
        toks.append(m.group(0))
    for m in re.finditer(r"\d+", raw):
        toks.append(m.group(0))
    out: List[str] = []
    seen = set()
    for t in toks:
        key = t.lower()
        if key in seen or len(key) < 2:
            continue
        seen.add(key)
        out.append(t)
    return out[:12]


def _evidence_missing(evidence: str, haystack: str) -> List[str]:
    """返回证据里完全没有出现在结果中的“强 token”；空列表表示证据成立或无可核对项。

    纯数字（>=400、条数 453 这类阈值/计数）不参与判定：输出里的数字天然会变，
    拿数字硬比会把真结果误判成未达成。只比路径、字段、引号内的具体值。
    """
    tokens = [t for t in _evidence_tokens(evidence) if not t.isdigit()]
    if not tokens:
        return []
    hay = str(haystack or "").lower()
    return [t for t in tokens if t.lower() not in hay]


def _self_declared_unmet(text: str) -> bool:
    """模型自己按规则在第一行写了「未达成：」。"""
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        return bool(re.match(r"^[^\w]{0,4}未达成\s*[:：]?", line))
    return False


def _classify_tool_failure(text: str) -> str:
    low = str(text or "").lower()
    if any(m in low for m in ("权限不足", "forbidden", "拒绝", "not allowed", "path_not_allowed",
                              "permission denied", "无权限")):
        return "permission_denied"
    if any(m in low for m in ("timeout", "超时", "timed out")):
        return "timeout"
    return "tool_error"


def _repeat_key(tool_name: str, args: Any) -> str:
    """工具+参数判重 key：与 hcq_engine 共用同一函数，避免两份规则漂移。"""
    try:
        from hcq_engine.handlers import repeat_key
        return repeat_key(tool_name, args or {})
    except Exception:
        raw = json.dumps(args or {}, ensure_ascii=False, sort_keys=True)[:300]
        return "%s|%s" % (tool_name, raw)


def _args_fingerprint(args: Any) -> str:
    raw = json.dumps(args or {}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _load_receipt_cache(task_id: str) -> Dict[str, str]:
    """恢复/续跑幂等：读取同一 turn_id 已有成功回执，按工具+参数指纹缓存结果。"""
    cache: Dict[str, str] = {}
    try:
        from plugins.core_utils import tool_ledger
        for item in tool_ledger.tail(400):
            if item.get("turn_id") != task_id:
                continue
            tool = str(item.get("tool") or "")
            if tool not in _SIDE_EFFECT_TOOLS or item.get("status") != "success":
                continue
            key = "%s|%s" % (tool, _args_fingerprint(item.get("args") or {}))
            cache.setdefault(key, str(item.get("result") or ""))
    except Exception:
        pass
    return cache


async def run_worker(*, task_id: str, sub: dict, prior: str, user_id: str,
                     capability: str, fallback_model: str,
                     context_digest: str = "") -> Dict[str, Any]:
    from plugins.core_utils import trace
    sub_id = str(sub.get("id") or "s1")
    with trace.span("subtask", sub_id, task_id=task_id, sub_id=sub_id,
                    capability=capability) as sp:
        try:
            result = await _run_worker_impl(
                task_id=task_id, sub=sub, prior=prior, user_id=user_id,
                capability=capability, fallback_model=fallback_model,
                context_digest=context_digest,
            )
        except TaskControlStop:
            sp.attrs["status"] = "control_stop"
            sp.status = "cancelled"
            raise
        sp.attrs["status"] = str(result.get("status") or "unknown")
        sp.status = "success" if result.get("status") == "success" else "error"
        sp.attrs["error_type"] = str(result.get("error_type") or "")
        return result


async def _run_worker_impl(*, task_id: str, sub: dict, prior: str, user_id: str,
                           capability: str, fallback_model: str,
                           context_digest: str = "") -> Dict[str, Any]:
    """Run one isolated worker loop and return a JSON-friendly result."""
    sub_id = str(sub.get("id") or "s1")
    worker_id = "w-%s-%s" % (sub_id, task_id[-6:])
    tools = allowed_tools(capability)
    schemas = _build_schemas(tools)
    worker_model = model_for("large_executor", fallback_model)
    _skill_block = ""
    try:
        from governance import skills as _gov_skills
        _selected = _gov_skills.select_skills(
            goal=str(sub.get("goal") or ""), capability=capability,
            text=(context_digest or "")[:800],
        )
        _skill_block = _gov_skills.render_prompt(_selected)
    except Exception as _skill_err:
        logger.warning("[agent] Skill 加载失败（不影响执行）: %s", _skill_err)
    _worker_rules = _WORKER_PROMPT.format(
        title=sub.get("title") or sub_id,
        goal=sub.get("goal") or "",
        capability=capability,
        evidence=sub.get("evidence") or "（未约定，按目标自证）",
        on_fail=sub.get("on_fail") or "报告未完成的具体原因，不得声称完成",
        tools=", ".join(tools) if tools else "（本能力无工具，仅做文本推理）",
        context=(context_digest or "（无）")[:4000],
        prior=(prior or "（无）")[: config.MAX_TASK_CONTEXT_CHARS],
    )
    if _skill_block:
        _worker_rules += "\n\n【本轮生效 Skill（声明式策略，引用能力；不授予权限，不绕过契约/审批）】\n" + _skill_block
    messages: List[dict] = [{
        "role": "system",
        "content": _worker_rules,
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
    evidence_retried = False
    last_error_type = ""
    loop_counts: Dict[str, int] = {}
    loop_blocked_streak = 0
    loop_limit = max(1, int(getattr(config, "LOOP_LIMIT", 3)))
    receipts = _load_receipt_cache(task_id)

    def _result(status: str, output: str, error: str = "", error_type: str = "",
                evidence_missing: Optional[List[str]] = None) -> Dict[str, Any]:
        return {"id": sub_id, "title": sub.get("title") or sub_id, "status": status,
                "output": output[:3000], "error": error, "error_type": error_type,
                "worker_id": worker_id, "evidence": str(sub.get("evidence") or ""),
                "evidence_missing": evidence_missing or []}

    try:
        for step in range(1, config.MAX_WORKER_STEPS + 1):
            # 安全边界：暂停在此等待，取消/接管在此停止，不硬杀正在执行的工具。
            await control_boundary(task_id, sub_id)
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
                # [P0/P2] 模型自己按规则写了「未达成：」→ 绝不能记成 success
                if _self_declared_unmet(output):
                    first = next((ln.strip() for ln in output.splitlines() if ln.strip()), "未达成")
                    reason = "模型自述未达成：%s" % first[:160]
                    logger.info("[agent] %s 自述未达成，按 partial 记录: %s", sub_id, first[:80])
                    events.bus.publish(task_id, "worker_done",
                                       "未达成：%s" % (sub.get("title") or sub_id),
                                       sub_id=sub_id, detail=output[:1000], level="error")
                    return _result("partial", output, reason, "evidence_missing")
                # [证据闸门] 计划阶段约定的验收证据一个都没出现 → 不许报 success
                evidence = str(sub.get("evidence") or "").strip()
                strong_tokens = [t for t in _evidence_tokens(evidence) if not t.isdigit()]
                missing = _evidence_missing(evidence, output + "\n" + last_tool_output)
                if strong_tokens and len(missing) == len(strong_tokens):
                    reason = "验收证据未出现：%s" % "、".join(missing[:6])
                    if not evidence_retried and step < config.MAX_WORKER_STEPS:
                        # 给一次补证据的机会：模型常是漏写证据，而不是没做事
                        evidence_retried = True
                        logger.info("[agent] %s 证据未出现，补一次: %s", sub_id, reason)
                        messages.append({
                            "role": "system",
                            "content": "【验收未通过】%s。请补上证据（真实输出里的路径/字段/数值），"
                                       "或按失败退路说明未达成；不要声称完成。" % reason,
                        })
                        continue
                    logger.warning("[agent] %s 证据闸门拦截：%s", sub_id, reason)
                    events.bus.publish(task_id, "worker_done",
                                       "未达成：%s" % (sub.get("title") or sub_id),
                                       sub_id=sub_id, detail=reason, level="error")
                    return _result("partial", output, reason, "evidence_missing", missing)
                events.bus.publish(task_id, "worker_done", "完成：%s" % (sub.get("title") or sub_id),
                                   sub_id=sub_id, detail=output[:1000], level="done")
                return _result("success", output)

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
                await control_boundary(task_id, sub_id)
                fn = tc["function"]
                tool_name = str(fn.get("name") or "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                if tool_name not in tools:
                    result = "工具不在本子任务白名单：%s；允许：%s" % (tool_name, ", ".join(tools))
                    status = "error"
                    last_error_type = "permission_denied"
                else:
                    key = _repeat_key(tool_name, args)
                    loop_counts[key] = loop_counts.get(key, 0) + 1
                    if loop_counts[key] > loop_limit:
                        loop_blocked_streak += 1
                        result = "工具循环：%s 相同参数已调用 %d 次，已拦截" % (tool_name, loop_limit)
                        status = "error"
                        last_error_type = "loop"
                        events.bus.publish(
                            task_id, "subtask_note", "检测到重复工具调用，已拦截",
                            sub_id=sub_id, level="error",
                            detail="工具 %s 相同参数已重复 %d 次" % (tool_name, loop_limit),
                        )
                        if loop_blocked_streak >= 2:
                            events.bus.publish(task_id, "worker_done",
                                               "循环拦截：%s" % (sub.get("title") or sub_id),
                                               sub_id=sub_id, level="error",
                                               detail="工具循环：%s 相同参数重复调用被连续拦截" % tool_name)
                            return _result("failed", last_reply or last_tool_output or result,
                                           "工具循环：%s 相同参数重复调用被拦截" % tool_name, "loop")
                    else:
                        loop_blocked_streak = 0
                        cache_key = "%s|%s" % (tool_name, _args_fingerprint(args))
                        cached = receipts.get(cache_key) if tool_name in _SIDE_EFFECT_TOOLS else None
                        events.bus.publish(
                            task_id, "tool_call", "正在调用工具",
                            sub_id=sub_id, tool=tool_name,
                            detail=("%s：%s" % (tool_name, _brief_args(args))) if args else tool_name,
                            level="tool_call",
                        )
                        if cached is not None:
                            result = cached
                            status = "success"
                            last_error_type = ""
                            events.bus.publish(
                                task_id, "tool_result", "复用既有执行回执（未重复执行）",
                                sub_id=sub_id, tool=tool_name, status=status,
                                detail=str(result)[:900], level="tool_done",
                            )
                        else:
                            try:
                                from admin import execute_tool_directly
                                result = await execute_tool_directly(tool_name, args, user_id)
                            except Exception as exc:
                                result = "工具执行异常：%s" % str(exc)[:200]
                            status = _tool_status(result)
                            if status == "error":
                                last_error_type = _classify_tool_failure(str(result))
                            else:
                                last_error_type = ""
                            try:
                                from plugins.core_utils import tool_ledger
                                tool_ledger.record(tool_name, args, result, turn_id=task_id,
                                                   call_id=tc.get("id", ""))
                            except Exception:
                                pass
                            if status == "success" and tool_name in _SIDE_EFFECT_TOOLS:
                                receipts[cache_key] = str(result)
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
        etype = "loop" if loop_blocked_streak else (last_error_type or "unknown")
        return _result("partial", output, "达到最大步数", etype)
    except TaskControlStop:
        raise
    except asyncio.TimeoutError:
        events.bus.publish(task_id, "worker_done", "子任务超时：%s" % (sub.get("title") or sub_id),
                           sub_id=sub_id, detail="worker timeout", level="error")
        return _result("failed", last_tool_output, "子任务超时", "timeout")
    except AgentLLMError as exc:
        events.bus.publish(task_id, "worker_done", "模型调用失败：%s" % (sub.get("title") or sub_id),
                           sub_id=sub_id, detail=str(exc)[:300], level="error")
        _et = "timeout" if ("超时" in str(exc) or "Timeout" in str(exc)) else "unknown"
        return _result("failed", last_tool_output, str(exc)[:500], _et)
    except Exception as exc:
        logger.error("[agent] worker %s 异常: %s", worker_id, exc, exc_info=True)
        events.bus.publish(task_id, "worker_done", "子任务异常：%s" % (sub.get("title") or sub_id),
                           sub_id=sub_id, detail=str(exc)[:300], level="error")
        return _result("failed", last_tool_output, str(exc)[:500], "unknown")