# -*- coding: utf-8 -*-
"""Planner: turn a compound request into a small dependency-aware plan."""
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
- analysis：读取本地文件、抽取文本、做对比/汇总
- write：在本地工作区写文件、改文件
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
      "depends_on": []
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
        while sid in seen:
            sid = "s%d_%d" % (idx, len(seen))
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
        })
        if len(normalized) >= max_subtasks:
            break
    return {"task_name": task_name, "subtasks": normalized}


async def make_plan(goal: str, *, fallback_model: str, reasons: str = "") -> Dict[str, Any]:
    """Return {plan, model, reasoning, fallback}."""
    planner_model = model_for("large_planner", fallback_model)
    system = PLANNER_PROMPT.replace("{max_subtasks}", str(config.MAX_SUBTASKS))
    user = (
        "用户请求：\n%s\n\n"
        "长任务判定理由：%s\n"
        "可用工具（仅供理解能力，不要写进计划）：%s"
    ) % (goal, reasons or "（无）", _tool_catalog())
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
