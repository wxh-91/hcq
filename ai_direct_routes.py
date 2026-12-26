# -*- coding: utf-8 -*-
"""ai.py 对话主流程的直出路由层（2026-12-26 从 ai.py 拆出）。

职责：知识库直查、手动“记住”写入、纯文本改写直出三条无工具/短路分支。
依赖 MemoryCenter 与调用方传入的模型请求/净化函数；主循环、工具循环与路由顺序仍在 ai.py。
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from ai_ask_helpers import (
    build_text_transform_messages,
    extract_kb_keyword,
    parse_manual_memory_text,
)
from memory_center import MemoryCenter

logger = logging.getLogger(__name__)


def try_knowledge_query(prompt: str, key: str) -> Optional[str]:
    """命中知识库查询硬指令时直接返回结果；未命中返回 None。"""
    keyword = extract_kb_keyword(prompt)
    if keyword is None:
        return None
    from memory import knowledge_db
    results = knowledge_db.search_solutions(keyword, limit=5)
    if not results:
        reply = f"未找到与「{keyword}」相关的历史记录"
        MemoryCenter.append_message(key, "user", prompt)
        MemoryCenter.append_message(key, "assistant", reply)
        return reply
    lines = [f"找到 {len(results)} 条相关历史记录："]
    for r in results:
        lines.append(f"- 问题：{r['problem']}")
        lines.append(f"  方案：{r['solution'][:200]}...")
        lines.append(f"  时间：{r['created_at']}")
    reply = "\n".join(lines)
    MemoryCenter.append_message(key, "user", prompt)
    MemoryCenter.append_message(key, "assistant", reply)
    return reply


def try_manual_memory(prompt: str, key: str) -> Optional[str]:
    """命中“记住…”硬指令时提交主记忆写入并返回回复；未命中返回 None。"""
    if not (prompt.startswith("记住") or prompt.startswith("记住：")):
        return None
    memory_text = parse_manual_memory_text(prompt)
    if memory_text:
        from memory_policy import submit_memory_write
        mem_res = submit_memory_write(
            session_id=key, text=memory_text, kind="fact",
            source="manual", entry="explicit",
        )
        result = str(mem_res.get("message") or mem_res.get("error")
                     or "主记忆写入请求已提交。")
        MemoryCenter.append_message(key, "user", prompt)
        MemoryCenter.append_message(key, "assistant", result)
        return result
    reply = "请告诉我要记住什么内容"
    MemoryCenter.append_message(key, "user", prompt)
    MemoryCenter.append_message(key, "assistant", reply)
    return reply


async def try_long_task(
    prompt: str,
    user_id: str,
    key: str,
    chosen_model: str,
    sanitize_output: Callable[[str], str],
    max_history: int,
) -> Optional[str]:
    """命中自动长任务时交给独立编排器；未命中或编排器失败返回 None 走普通链路。"""
    try:
        from agent_runtime.detector import detect_long_task
        from agent_runtime.orchestrator import run_agent_task
        intent = detect_long_task(prompt or "")
        if not intent.is_long:
            return None
        logger.info("[agent] 进入长任务编排 task_score=%s reasons=%s",
                    intent.score, "；".join(intent.reasons))
        agent_history = []
        try:
            # 把会话最近几轮带给编排器：planner/worker 不再靠猜“之前/上次”指代什么
            agent_history = MemoryCenter.get_context(key, 8)
        except Exception:
            agent_history = []
        agent_result = await run_agent_task(
            goal=prompt,
            user_id=user_id,
            session_id=key,
            model=chosen_model,
            score=intent.score,
            reasons="；".join(intent.reasons),
            title_hint=intent.title_hint,
            history=agent_history,
        )
        if str(agent_result.get("status") or "") == "duplicate":
            # 同会话已有长任务在执行：本次是重复触发，不重复往会话历史写 user/assistant
            return sanitize_output(str(agent_result.get("reply") or "当前会话已有长任务正在执行，请稍后再试。"))
        agent_reply = sanitize_output(str(agent_result.get("reply") or "任务已结束，但没有生成可展示的总结。"))
        MemoryCenter.append_message(key, "user", prompt)
        MemoryCenter.append_message(key, "assistant", agent_reply)
        MemoryCenter.trim(key, max_history * 2)
        try:
            MemoryCenter.flush_episodic(key)
        except Exception:
            pass
        return agent_reply
    except Exception as err:
        # 编排器自身失败时不劫持主对话：记录后继续普通链路，避免用户完全无法得到回复。
        logger.error("[agent] 长任务编排失败，回退普通链路: %s", err, exc_info=True)
        return None


async def try_text_transform(
    prompt: str,
    key: str,
    chosen_model: str,
    safe_api_request: Callable[..., Any],
    sanitize_output: Callable[[str], str],
    max_history: int,
    is_new_image: bool = False,
) -> Optional[str]:
    """纯文本改写直出：命中后只给模型一次无工具文本编辑请求；未命中返回 None。"""
    if is_new_image:
        return None
    try:
        from agent_runtime.detector import text_transformation_reason
        reason = text_transformation_reason(prompt or "")
    except Exception as err:
        reason = ""
        logger.warning("[text] 文本改写识别不可用，走普通链路: %s", err)
    if not reason:
        return None
    logger.info("[text] %s；进入单模型无工具直出", reason)
    text_messages = build_text_transform_messages(prompt)
    try:
        text_reply, _ = await safe_api_request(
            text_messages, model=chosen_model, tools=None, timeout=120.0,
        )
        text_reply = sanitize_output(str(text_reply or "")).strip()
        if not text_reply:
            raise ValueError("模型返回空文本")
    except Exception as err:
        logger.error("[text] 纯文本改写失败: %s", err)
        text_reply = "文本处理失败：%s" % str(err)[:200]
    MemoryCenter.append_message(key, "user", prompt)
    MemoryCenter.append_message(key, "assistant", text_reply)
    MemoryCenter.trim(key, max_history * 2)
    try:
        MemoryCenter.flush_episodic(key)
    except Exception:
        pass
    return text_reply