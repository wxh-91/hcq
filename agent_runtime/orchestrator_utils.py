# -*- coding: utf-8 -*-
"""长任务 orchestrator 的纯辅助层（2026-12-26 从 orchestrator.py 拆出）。

职责：文本截断、时间戳、历史摘要、重复任务/状态/兜底回复格式化、检查点行视图。
不改变 DAG 执行、重试、控制边界等核心逻辑（仍留在 orchestrator.py）。
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional

from plugins.core_utils import trace


def _clip(text: Any, limit: int) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= limit else text[:limit] + "…"


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _history_digest(history: Optional[List[dict]]) -> str:
    """把会话最近几轮压成可注入 planner / worker 的短上下文（只取 user/assistant）。"""
    if not history or not isinstance(history, list):
        return ""
    lines = []
    for m in history[-10:]:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "")
        if role not in ("user", "assistant"):
            continue
        text = re.sub(r"\s+", " ", str(m.get("content") or "")).strip()
        if not text:
            continue
        if len(text) > 400:
            text = text[:400] + "…"
        lines.append(("用户：" if role == "user" else "助手：") + text)
    return "\n".join(lines)[-2200:]


def _duplicate_reply(active: dict) -> Dict[str, Any]:
    tid = str(active.get("task_id") or "")
    tail = tid[-6:] if len(tid) >= 6 else tid
    reply = ("当前会话已有一条长任务正在执行（编号尾号 %s），本次重复请求已忽略。"
             "请等它结束后再发送，或查看工作日志。" % tail)
    return {"ok": False, "task_id": tid, "title": str(active.get("title") or ""),
            "status": "duplicate", "reply": reply, "plan": {}, "results": [], "elapsed": 0}


def _status_of(results: List[dict]) -> str:
    if not results:
        return "failed"
    if all(r.get("status") == "success" for r in results):
        return "done"
    if any(r.get("status") in ("success", "partial") for r in results):
        return "partial"
    return "failed"


def _fallback_reply(title: str, results: List[dict], error: str = "") -> str:
    lines = ["【%s】" % title]
    for r in results:
        mark = {"success": "完成", "partial": "部分完成", "failed": "失败", "skipped": "跳过"}.get(
            r.get("status"), r.get("status") or "未知"
        )
        lines.append("- %s：%s" % (r.get("title") or r.get("id"), mark))
        if r.get("error"):
            lines.append("  原因：%s" % str(r["error"])[:200])
    if error:
        lines.append("整体状态：%s" % error)
    return "\n".join(lines)


def _record_token_meta(meta: dict) -> None:
    """Persist the exact task-local token ledger for later reporting."""
    meta["token_usage"] = trace.token_usage()


def _row_view(r: dict) -> dict:
    """子任务结果 → 可 JSON 化的检查点视图。"""
    return {"id": r.get("id"), "title": r.get("title"), "status": r.get("status"),
            "output": _clip(r.get("output"), 2000), "error": _clip(r.get("error"), 500),
            "error_type": str(r.get("error_type") or "")}
