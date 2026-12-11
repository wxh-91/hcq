# -*- coding: utf-8 -*-
"""Long-task orchestrator: plan -> parallel sub-agents -> synthesis.

This is the only entry point the chat pipeline needs.  It owns the task
lifecycle and the user-visible event stream; it does not own a second tool
execution path.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Dict, List, Optional

from . import config, events, store
from .llm import AgentLLMError, call_text, model_for, safe_model
from .planner import make_plan
from .worker import run_worker

logger = logging.getLogger(__name__)

_ORPHANS_CLEANED = False


def _clip(text: Any, limit: int) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= limit else text[:limit] + "…"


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


async def _summarize(*, title: str, goal: str, results: List[dict], final_model: str) -> str:
    rows = []
    for r in results:
        rows.append(
            "[%s] %s | 状态=%s\n输出：%s\n错误：%s" % (
                r.get("id"), r.get("title"), r.get("status"),
                _clip(r.get("output"), 1200), _clip(r.get("error"), 300),
            )
        )
    prompt = """你是 HCQ 主 Agent。请向用户汇报这次长任务的结果。

【任务名】%s
【用户目标】%s
【子任务结果】
%s

要求：
1. 先给一句整体结论（完成/部分完成/失败）。
2. 按子任务列关键结果、证据和未完成项。
3. 只能依据下面的结果，不能编造已经完成的事情。
4. 不要输出内部工具参数、密钥或代码围栏。
""" % (title, _clip(goal, 800), "\n\n".join(rows))
    try:
        reply, _ = await call_text(final_model, [
            {"role": "system", "content": prompt},
            {"role": "user", "content": "请汇报。"},
        ], timeout=config.SUMMARIZER_TIMEOUT)
        if reply.strip():
            return reply.strip()
    except Exception as exc:
        logger.warning("[agent] 总结失败，使用代码兜底: %s", exc)
    return _fallback_reply(title, results)


async def _run_dag(task_id: str, subtasks: List[dict], *, user_id: str,
                   fallback_model: str) -> List[dict]:
    state: Dict[str, dict] = {str(s["id"]): s for s in subtasks}
    statuses: Dict[str, str] = {sid: "pending" for sid in state}
    results: Dict[str, dict] = {}
    running: Dict[asyncio.Task, str] = {}

    def prior_for(sid: str) -> str:
        deps = state[sid].get("depends_on") or []
        bits = []
        for dep in deps:
            r = results.get(str(dep))
            if r:
                bits.append("[%s] %s\n%s" % (r.get("title"), r.get("status"), _clip(r.get("output"), 1000)))
        if not bits:
            # Give the worker the most recent completed outputs even without an
            # explicit dependency; it is context, not authorization.
            for r in list(results.values())[-2:]:
                bits.append("[%s] %s\n%s" % (r.get("title"), r.get("status"), _clip(r.get("output"), 700)))
        return "\n\n".join(bits)[: config.MAX_TASK_CONTEXT_CHARS]

    while True:
        # Prune tasks that are finished.
        for t in list(running):
            if t.done():
                sid = running.pop(t)
                try:
                    result = t.result()
                except asyncio.CancelledError:
                    result = {"id": sid, "title": state[sid].get("title"), "status": "failed",
                              "output": "", "error": "已取消"}
                except Exception as exc:
                    result = {"id": sid, "title": state[sid].get("title"), "status": "failed",
                              "output": "", "error": str(exc)[:300]}
                results[sid] = result
                statuses[sid] = result.get("status") or "failed"
                store.update_subtask(task_id, sid, status=statuses[sid],
                                     output=_clip(result.get("output"), 3000),
                                     error=_clip(result.get("error"), 500),
                                     finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
                if statuses[sid] not in ("success", "partial"):
                    events.bus.publish(
                        task_id, "subtask_note", "子任务未完成，已记录",
                        sub_id=sid, level="error",
                        detail="%s：%s" % (result.get("title"), result.get("error") or statuses[sid]),
                    )

        # Launch ready work.
        ready = []
        for sid, st in state.items():
            if statuses.get(sid) != "pending":
                continue
            deps = [str(x) for x in (st.get("depends_on") or [])]
            dep_status = [statuses.get(d) for d in deps]
            if any(s in ("failed", "skipped", "interrupted") for s in dep_status):
                statuses[sid] = "skipped"
                results[sid] = {"id": sid, "title": st.get("title"), "status": "skipped",
                                "output": "", "error": "依赖子任务失败"}
                store.update_subtask(task_id, sid, status="skipped", error="依赖子任务失败",
                                     finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
                events.bus.publish(task_id, "worker_done", "跳过：%s" % (st.get("title") or sid),
                                   sub_id=sid, level="error", detail="依赖子任务失败")
                continue
            if all(s in ("success", "partial", "skipped") for s in dep_status):
                ready.append(sid)

        while ready and len(running) < config.MAX_CONCURRENT_WORKERS:
            sid = ready.pop(0)
            st = state[sid]
            statuses[sid] = "running"
            store.update_subtask(task_id, sid, status="running", started_at=time.strftime("%Y-%m-%d %H:%M:%S"))
            coro = run_worker(
                task_id=task_id,
                sub=st,
                prior=prior_for(sid),
                user_id=user_id,
                capability=str(st.get("capability") or "auto"),
                fallback_model=fallback_model,
            )
            t = asyncio.create_task(asyncio.wait_for(coro, timeout=config.WORKER_TIMEOUT))
            running[t] = sid

        pending_left = [sid for sid, s in statuses.items() if s == "pending"]
        if not running and not pending_left:
            break
        if not running and pending_left:
            # A dependency cycle or an unresolvable state: do not spin forever.
            for sid in pending_left:
                statuses[sid] = "skipped"
                results[sid] = {"id": sid, "title": state[sid].get("title"), "status": "skipped",
                                "output": "", "error": "依赖关系无法满足"}
                store.update_subtask(task_id, sid, status="skipped", error="依赖关系无法满足",
                                     finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
            break
        if running:
            try:
                done, _ = await asyncio.wait(list(running.keys()), return_when=asyncio.FIRST_COMPLETED)
            except asyncio.CancelledError:
                for t in list(running.keys()):
                    t.cancel()
                raise
            # The top of the loop consumes done tasks.
            for t in done:
                if t in running and not t.done():
                    pass

    ordered = [results[str(s["id"])] for s in subtasks if str(s["id"]) in results]
    return ordered


async def run_agent_task(*, goal: str, user_id: str, session_id: str,
                         model: str = "", score: int = 0, reasons: str = "",
                         title_hint: str = "") -> Dict[str, Any]:
    """Run one long task.  Returns a dict for the chat pipeline and UI."""
    # [butler] HTTP 请求已有上下文时不动；定时/脚本/事件触发的长任务补 owner 身份
    try:
        from plugins.core_utils.butler.owner import ensure_owner_context
        ensure_owner_context(source="agent_task")
    except Exception as exc:
        logger.warning("[butler] owner 上下文注入失败（继续执行）: %s", exc)

    global _ORPHANS_CLEANED
    if not _ORPHANS_CLEANED:
        try:
            store.mark_orphans()
        except Exception:
            pass
        _ORPHANS_CLEANED = True

    task_id = "task-" + uuid.uuid4().hex[:12]
    fallback_model = safe_model(model, model_for("large_summarizer", "deepseek-v4.1-flash-1017"))
    title = title_hint or _clip(goal, 24) or "长任务"
    store.create_task(task_id, session_id=session_id, user_id=user_id, model=fallback_model,
                      goal=goal, score=score, reasons=reasons, title=title)
    events.bus.publish(task_id, "task_start", "正在理解你的任务",
                       detail="自动识别为长任务；先做规划，再分派给子 Agent。",
                       meta={"score": score, "reasons": reasons})

    started = time.time()
    plan = {"task_name": title, "subtasks": []}
    results: List[dict] = []
    try:
        plan_result = await make_plan(goal, fallback_model=fallback_model, reasons=reasons)
        plan = plan_result["plan"]
        title = _clip(plan.get("task_name") or title, 24)
        subtasks = plan.get("subtasks") or []
        store.update_task(task_id, title=title, status="running",
                          meta={"planner_model": plan_result.get("model"),
                                "planner_fallback": bool(plan_result.get("fallback"))})
        store.add_subtasks(task_id, subtasks)
        events.bus.publish(
            task_id, "plan", "已拆成 %d 个步骤" % len(subtasks),
            detail="；".join("%s. %s" % (i, s.get("title")) for i, s in enumerate(subtasks, 1)),
            meta={"planner_fallback": bool(plan_result.get("fallback"))},
        )
        if not subtasks:
            raise RuntimeError("规划没有产出可执行子任务")

        results = await asyncio.wait_for(
            _run_dag(task_id, subtasks, user_id=user_id, fallback_model=fallback_model),
            timeout=config.TASK_TIMEOUT,
        )
        status = _status_of(results)
        # 长任务总结固定走 summarizer 岗位（当前指向 DeepSeek 官方通道），不随前端选中的中转站模型漂移
        final = await _summarize(title=title, goal=goal, results=results,
                                 final_model=model_for("large_summarizer", fallback_model))
        # 注意：不要把 tool_ledger 的原始收据（含参数 JSON）拼到用户最终回复里，
        # 否则会命中 sanitize_output 的“参数泄漏”规则，整段回复被降级成占位文案。
        # 事件流/任务状态里已有真实收据；这里只交付自然语言总结。
        store.update_task(task_id, status=status, summary=final,
                          finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        events.bus.publish(task_id, "task_done",
                           {"done": "任务完成", "partial": "任务部分完成", "failed": "任务未完成"}.get(status, "任务结束"),
                           detail=final[:1200], level="done" if status == "done" else "error",
                           status=status, meta={"elapsed": round(time.time() - started, 1)})
        return {"ok": status in ("done", "partial"), "task_id": task_id, "title": title,
                "status": status, "reply": final, "plan": plan, "results": results,
                "elapsed": round(time.time() - started, 1)}
    except asyncio.TimeoutError:
        final = _fallback_reply(title, results, "整体超时（%ss）" % config.TASK_TIMEOUT)
        store.update_task(task_id, status="interrupted", summary=final,
                          error="整体超时", finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        events.bus.publish(task_id, "task_done", "任务超时", detail=final, level="error", status="interrupted")
        return {"ok": False, "task_id": task_id, "title": title, "status": "interrupted",
                "reply": final, "plan": plan, "results": results,
                "elapsed": round(time.time() - started, 1)}
    except Exception as exc:
        logger.error("[agent] task %s failed: %s", task_id, exc, exc_info=True)
        final = _fallback_reply(title, results, "执行失败：%s" % str(exc)[:200])
        store.update_task(task_id, status="failed", summary=final, error=str(exc)[:500],
                          finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        events.bus.publish(task_id, "task_done", "任务失败", detail=final, level="error", status="failed")
        return {"ok": False, "task_id": task_id, "title": title, "status": "failed",
                "reply": final, "plan": plan, "results": results,
                "elapsed": round(time.time() - started, 1)}
