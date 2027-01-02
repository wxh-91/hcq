# -*- coding: utf-8 -*-
"""Planner: turn a compound request into a small dependency-aware plan.

P2 additions: ``replan()`` builds a bounded follow-up plan for the failed /
unmet subset of an existing task.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional

from . import config
from .llm import AgentLLMError, call_text, model_for

logger = logging.getLogger(__name__)

CAPABILITIES = {"research", "analysis", "write", "code", "auto"}
PLANNER_PROMPT = """你是 HCQ 主 Agent 的「任务规划器」。你不是聊天助手，只负责把一个复合请求拆成可执行的小任务。

【可用能力】
- research：检索网页、读取资料、查知识库
- analysis：读取本地文件、列目录、抽取文本、做对比/汇总
- write：在本地工作区写文件、改文件、删除文件
- code：执行本机 shell / 脚本，适合代码、构建、批量处理
- auto：不确定时使用，执行者会从安全工具集里自行选择

【输出要求】
只输出一个 JSON 对象，不要解释、不要 Markdown 代码块围栏：
{
  "task_name": "不超过 24 个字的任务名，给人看",
  "subtasks": [
    {
      "id": "s1",
      "title": "不超过 20 个字，给人看",
      "goal": "这一步要完成的具体目标",
      "capability": "research|analysis|write|code|auto",
      "depends_on": [],
      "evidence": "完成后必须能看到的证据：文件路径/行数/退出码/接口字段/具体数值，一句话",
      "on_fail": "证据不成立时怎么退：重试一次/换路径/降级并说明/上报"
    }
  ]
}

【规则】
- 只拆真正需要多步的任务；能一步完成就只给 1 个子任务。
- 最多 {max_subtasks} 个子任务。
- 每个子任务只做一件事，粒度可执行。
- 有前后依赖的，必须写 depends_on；只能依赖前面出现过的 id。
- 不要写工具名，也不要写工具参数；执行者会自己选择工具。
- 不要编造用户没提供的事实；缺信息时把“核实”写成子任务。
- 子任务的 goal 必须写清对象（文件名/路径/日期/接口/字段等具体线索）；对象来自用户近期对话时，直接把线索写进 goal，禁止只写“核实一下”“上次那个”“重试操作”这种无对象空话。
- evidence 必须是可核对的东西（路径、行数、退出码、字段值、数字），禁止写“完成”“成功”“正常”这类空话。
- on_fail 必须写具体退路，禁止写“继续尝试”“假装完成”。
"""

REPLAN_PROMPT = """你是 HCQ 主 Agent 的「重规划器」。上一轮计划里有子任务未达成，请只针对未完成部分给出新的可执行子任务。

【可用能力】
- research：检索网页、读取资料、查知识库
- analysis：读取本地文件、列目录、抽取文本、做对比/汇总
- write：在本地工作区写文件、改文件、删除文件
- code：执行本机 shell / 脚本，适合代码、构建、批量处理
- auto：不确定时使用，执行者会从安全工具集里自行选择

【输出要求】
只输出一个 JSON 对象，不要解释、不要 Markdown 代码块围栏：
{
  "task_name": "不超过 24 个字",
  "subtasks": [
    {
      "id": "s1",
      "title": "不超过 20 个字，给人看",
      "goal": "这一步要完成的具体目标（写清对象与线索）",
      "capability": "research|analysis|write|code|auto",
      "depends_on": [],
      "evidence": "完成后必须能看到的证据：文件路径/行数/退出码/接口字段/具体数值，一句话",
      "on_fail": "证据不成立时怎么退：重试一次/换路径/降级并说明/上报"
    }
  ]
}

【规则】
- 只针对「未完成项」重规划，不要重复已完成的工作。
- 最多 {max_new} 个新子任务；如果失败原因是缺关键信息且现有工具无法获取，不要编造，返回空数组并在 task_name 里写明需要用户补充什么。
- 有前后依赖的写 depends_on；depends_on 只能引用「已完成的子任务 id」或本次新增的 id。
- 新子任务必须比上一轮更具体：写清换什么路径/用什么工具能力/验证什么证据，禁止原样重复上一轮失败的步骤。
- evidence 必须可核对（路径、行数、退出码、字段值、数字）。
- 不要写工具名，也不要写工具参数；执行者会自己选择工具。
"""


def _extract_json(text: str) -> Optional[dict]:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(text[start:end + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
    return None


def _clip(text: Any, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[:limit]


def _tool_catalog() -> str:
    try:
        from admin import TOOLS
        rows = []
        for name, info in sorted(TOOLS.items()):
            if not info.get("is_active", True):
                continue
            rows.append("%s(%s)" % (name, info.get("category") or "tool"))
        return ", ".join(rows)[:1800]
    except Exception:
        return "（工具清单不可用，执行者仍会受注册中心约束）"


def _fallback(goal: str) -> dict:
    hint = _clip(goal, 40)
    return {
        "task_name": hint or "长任务",
        "subtasks": [{
            "id": "s1",
            "title": "完成用户目标",
            "goal": goal[:1200],
            "capability": "auto",
            "depends_on": [],
            "evidence": "",
            "on_fail": "报告未完成的具体原因，不得声称完成",
        }],
    }


def _normalize_plan(raw: dict, goal: str, max_subtasks: int) -> dict:
    task_name = _clip(raw.get("task_name") or "", 24) or _clip(goal, 24) or "长任务"
    items = raw.get("subtasks") if isinstance(raw.get("subtasks"), list) else []
    normalized: List[dict] = []
    seen = set()
    for idx, item in enumerate(items, 1):
        if not isinstance(item, dict):
            continue
        sid = _clip(item.get("id") or ("s%d" % idx), 16).replace(" ", "_")
        if not sid or sid in seen:
            sid = "s%d" % idx
        suffix = 1
        while sid in seen:
            sid = "s%d_%d" % (idx, suffix)
            suffix += 1
        seen.add(sid)
        title = _clip(item.get("title") or item.get("description") or "", 20)
        goal_text = _clip(item.get("goal") or item.get("description") or "", 1200)
        if not title or not goal_text:
            continue
        cap = str(item.get("capability") or "auto").strip().lower()
        if cap not in CAPABILITIES:
            cap = "auto"
        deps = item.get("depends_on") if isinstance(item.get("depends_on"), list) else []
        dep_ids = []
        for dep in deps:
            dep_s = _clip(dep, 16).replace(" ", "_")
            if dep_s in seen and dep_s != sid:
                dep_ids.append(dep_s)
        normalized.append({
            "id": sid, "title": title, "goal": goal_text,
            "capability": cap, "depends_on": dep_ids,
            "evidence": _clip(item.get("evidence") or "", 200),
            "on_fail": _clip(item.get("on_fail") or "", 200) or "报告未完成的具体原因，不得声称完成",
        })
        if len(normalized) >= max_subtasks:
            break
    return {"task_name": task_name, "subtasks": normalized}


async def make_plan(goal: str, *, fallback_model: str, reasons: str = "",
                    context_digest: str = "") -> Dict[str, Any]:
    """Return {plan, model, reasoning, fallback}."""
    planner_model = model_for("large_planner", fallback_model)
    system = PLANNER_PROMPT.replace("{max_subtasks}", str(config.MAX_SUBTASKS))
    ctx_block = ""
    if context_digest:
        ctx_block = "用户近期对话（供理解指代，不要照抄）：\n%s\n\n" % context_digest
    user = (
        "用户请求：\n%s\n\n"
        "%s"
        "长任务判定理由：%s\n"
        "可用工具（仅供理解能力，不要写进计划）：%s"
    ) % (goal, ctx_block, reasons or "（无）", _tool_catalog())
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    try:
        content, reasoning = await call_text(planner_model, messages, timeout=config.PLANNER_TIMEOUT)
    except AgentLLMError as exc:
        logger.warning("[agent] 规划模型失败: %s", exc)
        alt_model = fallback_model
        if alt_model == planner_model:
            alt_model = model_for("fallback", "")
        if alt_model and alt_model != planner_model:
            # 规划器模型不可用 → 换真正的备用模型再试一次，避免直接退化成单步兜底。
            try:
                content, reasoning = await call_text(alt_model, messages, timeout=config.PLANNER_TIMEOUT)
                raw = _extract_json(content)
                if raw:
                    plan = _normalize_plan(raw, goal, config.MAX_SUBTASKS)
                    if plan["subtasks"]:
                        return {"plan": plan, "model": alt_model, "reasoning": reasoning, "fallback": False}
            except Exception as exc2:
                logger.warning("[agent] 规划兜底模型失败: %s", exc2)
        return {"plan": _fallback(goal), "model": planner_model, "reasoning": "", "fallback": True}
    raw = _extract_json(content)
    if not raw:
        logger.warning("[agent] 规划输出不是 JSON，使用单步兜底")
        return {"plan": _fallback(goal), "model": planner_model, "reasoning": reasoning, "fallback": True}
    plan = _normalize_plan(raw, goal, config.MAX_SUBTASKS)
    if not plan["subtasks"]:
        return {"plan": _fallback(goal), "model": planner_model, "reasoning": reasoning, "fallback": True}
    return {"plan": plan, "model": planner_model, "reasoning": reasoning, "fallback": False}


async def replan(goal: str, *, results: List[dict], failed: List[dict], replan_count: int,
                 fallback_model: str, context_digest: str = "",
                 done_ids: Optional[List[str]] = None,
                 budget: int = 4) -> Dict[str, Any]:
    """Bounded replan for the failed subset.  Returns {subtasks, model, fallback, task_name}."""
    max_new = max(1, min(int(budget or 4), config.MAX_SUBTASKS))
    planner_model = model_for("large_planner", fallback_model)
    system = REPLAN_PROMPT.replace("{max_new}", str(max_new))
    rows = []
    for r in results:
        rows.append(
            "[%s] %s | 状态=%s | 错误类型=%s | 错误=%s\n输出：%s" % (
                r.get("id"), r.get("title"), r.get("status"),
                r.get("error_type") or "无",
                _clip(r.get("error"), 200),
                _clip(r.get("output"), 700),
            )
        )
    failed_ids = ", ".join(str(r.get("id")) for r in failed)
    done_list = ", ".join(str(x) for x in (done_ids or [])) or "（无）"
    ctx_block = ("用户近期对话（供理解指代）：\n%s\n\n" % context_digest) if context_digest else ""
    user = (
        "用户目标：\n%s\n\n"
        "%s"
        "【上一轮子任务结果】\n%s\n\n"
        "【未完成项 id】%s\n"
        "【已完成的子任务 id】%s\n\n"
        "请针对未完成项给出重规划。"
    ) % (goal, ctx_block, "\n\n".join(rows)[:6000], failed_ids, done_list)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    try:
        content, _reasoning = await call_text(
            planner_model, messages, timeout=min(config.PLANNER_TIMEOUT, 90)
        )
    except AgentLLMError as exc:
        logger.warning("[agent] 重规划模型失败: %s", exc)
        return {"subtasks": [], "model": planner_model, "fallback": True, "task_name": ""}
    raw = _extract_json(content)
    if not raw or not isinstance(raw.get("subtasks"), list):
        logger.warning("[agent] 重规划输出不是 JSON，放弃本轮重规划")
        return {"subtasks": [], "model": planner_model, "fallback": True, "task_name": ""}

    prefix = "r%d_" % (replan_count + 1)
    allowed_deps = set(str(x) for x in (done_ids or []))
    out: List[dict] = []
    for idx, item in enumerate(raw["subtasks"], 1):
        if not isinstance(item, dict):
            continue
        if len(out) >= max_new:
            break
        sid = prefix + "s%d" % idx
        title = _clip(item.get("title") or "", 20)
        goal_text = _clip(item.get("goal") or item.get("description") or "", 1200)
        if not title or not goal_text:
            continue
        cap = str(item.get("capability") or "auto").strip().lower()
        if cap not in CAPABILITIES:
            cap = "auto"
        deps_raw = item.get("depends_on") if isinstance(item.get("depends_on"), list) else []
        deps = []
        # 只允许引用已完成 id 或本轮更早出现的新 id
        for dep in deps_raw:
            dep_s = _clip(dep, 20).replace(" ", "_")
            if dep_s in allowed_deps and dep_s != sid and dep_s not in deps:
                deps.append(dep_s)
        out.append({
            "id": sid, "title": title, "goal": goal_text, "capability": cap,
            "depends_on": deps,
            "evidence": _clip(item.get("evidence") or "", 200),
            "on_fail": _clip(item.get("on_fail") or "", 200) or "报告未完成的具体原因，不得声称完成",
        })
        allowed_deps.add(sid)
    return {"subtasks": out, "model": planner_model, "fallback": False,
            "task_name": _clip(raw.get("task_name") or "", 60)}