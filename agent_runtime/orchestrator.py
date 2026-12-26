# -*- coding: utf-8 -*-
"""Long-task orchestrator: plan -> parallel sub-agents -> synthesis.

P0/P2 additions:
- conversation history digest is injected into planner / worker prompts
- single-flight per session (no duplicate concurrent tasks for one chat)
- error_type driven retry / bounded replan / loop detection
- checkpoint column + manual resume entry (resume_agent_task)
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from typing import Any, Dict, List, Optional

from . import config, events, store
from .control import (TaskCancelled, TaskControlStop, TaskTakeover, control_boundary,
                      request_task_control)
from .llm import AgentLLMError, call_text, model_for, safe_model
from .planner import make_plan, replan
from .worker import run_worker
from plugins.core_utils import trace

logger = logging.getLogger(__name__)

_ORPHANS_CLEANED = False
# session_id -> {"task_id", "title", "started"}：同一会话只允许一个长任务在跑
_ACTIVE_SESSIONS: Dict[str, Dict[str, Any]] = {}
# 当前进程内正在执行的 task_id 集合（含无 session 的任务），供控制端点判断是否需要即时落终态
_ACTIVE_TASK_IDS: set = set()

# 可进入 replan 的失败类型（tool_error / timeout 先走单子任务重试）
_REPLAN_TYPES = ("plan_error", "unknown", "evidence_missing")


from .orchestrator_utils import (
    _clip, _now, _history_digest, _duplicate_reply, _status_of, _fallback_reply, _record_token_meta, _row_view,
)


async def _summarize(*, title: str, goal: str, results: List[dict], final_model: str) -> str:
    with trace.span("summarize", "agent_summary", model=final_model) as sp:
        if trace.budget_exhausted():
            sp.attrs["skipped"] = "token_budget_exhausted"
            return _fallback_reply(title, results, "token 预算耗尽，未再调用模型总结")
        try:
            return await _summarize_impl(
                title=title, goal=goal, results=results, final_model=final_model,
            )
        except Exception as exc:
            sp.status = "error"
            sp.attrs["error"] = str(exc)[:240]
            raise


async def _summarize_impl(*, title: str, goal: str, results: List[dict], final_model: str) -> str:
    rows = []
    for r in results:
        rows.append(
            "[%s] %s | 状态=%s | 错误类型=%s\n输出：%s\n错误：%s" % (
                r.get("id"), r.get("title"), r.get("status"),
                r.get("error_type") or "无",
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
4. 状态不是 success 的子任务，必须写“未达成”并给出原因，不许按完成汇报。
5. 不要贴原始 JSON、完整工具调用参数表或代码围栏；引用证据用自然语言：文件 X 中参数 Y 的值为 Z；主人索要的密钥、令牌等值要原样给出。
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
                   fallback_model: str, context_digest: str = "",
                   prior_seed: str = "", completed: Optional[List[dict]] = None) -> List[dict]:
    state: Dict[str, dict] = {str(s["id"]): s for s in subtasks}
    statuses: Dict[str, str] = {sid: "pending" for sid in state}
    results: Dict[str, dict] = {}
    priors: Dict[str, str] = {}
    attempts: Dict[str, int] = {}
    running: Dict[asyncio.Task, str] = {}

    for r in (completed or []):
        rid = str(r.get("id"))
        if rid in state:
            results[rid] = r
            statuses[rid] = str(r.get("status") or "success")

    def prior_for(sid: str) -> str:
        deps = state[sid].get("depends_on") or []
        bits = []
        if prior_seed:
            bits.append("[此前任务汇总]\n" + prior_seed[:1800])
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
        # 安全边界：暂停在此等待；取消/人工接管在此跳出 DAG。
        await control_boundary(task_id)
        # Prune tasks that are finished.
        for t in list(running):
            if t.done():
                sid = running.pop(t)
                try:
                    result = t.result()
                except TaskControlStop:
                    for other in list(running.keys()):
                        other.cancel()
                    if running:
                        await asyncio.gather(*list(running.keys()), return_exceptions=True)
                        running.clear()
                    raise
                except asyncio.CancelledError:
                    result = {"id": sid, "title": state[sid].get("title"), "status": "failed",
                              "output": "", "error": "已取消", "error_type": "unknown"}
                except Exception as exc:
                    result = {"id": sid, "title": state[sid].get("title"), "status": "failed",
                              "output": "", "error": str(exc)[:300], "error_type": "unknown"}
                result.setdefault("id", sid)
                result.setdefault("title", state[sid].get("title"))
                result.setdefault("error_type", "")
                r_status = str(result.get("status") or "failed")
                etype = str(result.get("error_type") or "")
                # 工具失败 / 超时：先单子任务重试一次，不进 replan
                if (r_status in ("partial", "failed") and etype in ("tool_error", "timeout")
                        and attempts.get(sid, 0) < config.WORKER_RETRY):
                    attempts[sid] = attempts.get(sid, 0) + 1
                    statuses[sid] = "pending"
                    results.pop(sid, None)
                    store.update_subtask(task_id, sid, status="pending", error="", error_type="")
                    events.bus.publish(
                        task_id, "subtask_note",
                        "子任务失败，自动重试（%d/%d）" % (attempts[sid], config.WORKER_RETRY),
                        sub_id=sid, level="info",
                        detail="%s：%s" % (result.get("title"), result.get("error") or r_status),
                    )
                    continue
                results[sid] = result
                statuses[sid] = r_status
                cp = {"goal": state[sid].get("goal") or "", "prior_digest": (priors.get(sid) or "")[:800],
                      "error_type": etype, "result": _row_view(result)}
                store.update_subtask(task_id, sid, status=statuses[sid],
                                     output=_clip(result.get("output"), 3000),
                                     error=_clip(result.get("error"), 500),
                                     error_type=etype,
                                     checkpoint_json=json.dumps(cp, ensure_ascii=False),
                                     finished_at=_now())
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
                # 把计划阶段写好的失败退路一起带出来，避免汇总时只剩一句“依赖失败”
                _dep_fail = next((d for d, s in zip(deps, dep_status)
                                  if s in ("failed", "skipped", "interrupted")), "")
                _hint = str((state.get(_dep_fail) or {}).get("on_fail") or "").strip()
                _err = "依赖子任务失败（%s）" % _dep_fail if _dep_fail else "依赖子任务失败"
                if _hint:
                    _err += "；原定退路：%s" % _hint
                results[sid] = {"id": sid, "title": st.get("title"), "status": "skipped",
                                "output": "", "error": _err, "error_type": "unknown"}
                store.update_subtask(task_id, sid, status="skipped", error=_err, error_type="unknown",
                                     finished_at=_now())
                events.bus.publish(task_id, "worker_done", "跳过：%s" % (st.get("title") or sid),
                                   sub_id=sid, level="error", detail=_err)
                continue
            if all(s in ("success", "partial", "skipped") for s in dep_status):
                ready.append(sid)

        while ready and len(running) < config.MAX_CONCURRENT_WORKERS:
            sid = ready.pop(0)
            st = state[sid]
            usage = trace.token_usage()
            if usage["exhausted"]:
                statuses[sid] = "skipped"
                _err = "token 预算耗尽（%d/%d），子任务未启动" % (usage["total"], usage["limit"])
                results[sid] = {"id": sid, "title": st.get("title"), "status": "skipped",
                                "output": "", "error": _err, "error_type": "budget_exhausted"}
                store.update_subtask(task_id, sid, status="skipped", error=_err,
                                     error_type="budget_exhausted", finished_at=_now())
                events.bus.publish(task_id, "worker_done", "预算耗尽，跳过：%s" % (st.get("title") or sid),
                                   sub_id=sid, level="error", detail=_err)
                continue
            statuses[sid] = "running"
            store.update_subtask(task_id, sid, status="running", started_at=_now())
            pri = prior_for(sid)
            priors[sid] = pri
            coro = run_worker(
                task_id=task_id,
                sub=st,
                prior=pri,
                user_id=user_id,
                capability=str(st.get("capability") or "auto"),
                fallback_model=fallback_model,
                context_digest=context_digest,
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
                                "output": "", "error": "依赖关系无法满足", "error_type": "plan_error"}
                store.update_subtask(task_id, sid, status="skipped", error="依赖关系无法满足",
                                     error_type="plan_error", finished_at=_now())
            break
        if running:
            try:
                done, _ = await asyncio.wait(list(running.keys()), return_when=asyncio.FIRST_COMPLETED)
            except asyncio.CancelledError:
                for t in list(running.keys()):
                    t.cancel()
                raise
            # The top of the loop consumes done tasks.

    ordered = [results[str(s["id"])] for s in subtasks if str(s["id"]) in results]
    return ordered


async def _execute_plan(task_id: str, subtasks: List[dict], *, goal: str, user_id: str,
                        fallback_model: str, context_digest: str, started: float,
                        meta: dict, completed: Optional[List[dict]] = None,
                        prior_seed: str = "") -> tuple:
    """跑一轮 DAG，并按需做有界 replan；返回 (all_results, all_subtasks)。"""
    results = await asyncio.wait_for(
        _run_dag(task_id, subtasks, user_id=user_id, fallback_model=fallback_model,
                 context_digest=context_digest, prior_seed=prior_seed, completed=completed),
        timeout=config.TASK_TIMEOUT,
    )
    all_results = list(results)
    replan_count = int(meta.get("replan_count") or 0)
    consumed_failed = set()
    while True:
        await control_boundary(task_id)
        remaining = config.TASK_TIMEOUT - (time.time() - started)
        failed = [r for r in all_results if str(r.get("status")) in ("partial", "failed")
                  and str(r.get("error_type") or "") in _REPLAN_TYPES
                  and str(r.get("id")) not in consumed_failed]
        if trace.budget_exhausted() or not failed or replan_count >= config.MAX_REPLANS or remaining < 60:
            break
        done_ids = [str(r.get("id")) for r in all_results if r.get("status") == "success"]
        budget = min(config.MAX_SUBTASKS, 4)
        try:
            with trace.span("plan", "replan", model=fallback_model, replan_count=replan_count + 1):
                rp = await replan(goal, results=all_results, failed=failed, replan_count=replan_count,
                                  fallback_model=fallback_model, context_digest=context_digest,
                                  done_ids=done_ids, budget=budget)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[agent] replan 调用异常: %s", exc)
            rp = {"subtasks": [], "fallback": True}
        new_subs = list((rp or {}).get("subtasks") or [])
        if not new_subs:
            break
        for _fr in failed:
            consumed_failed.add(str(_fr.get("id")))
        replan_count += 1
        meta["replan_count"] = replan_count
        cls_summary = "；".join("%s(%s/%s)" % (r.get("id"), r.get("status"), r.get("error_type") or "?")
                               for r in failed)[:220]
        events.bus.publish(task_id, "replan",
                           "第 %d 次重规划：补充 %d 个步骤" % (replan_count, len(new_subs)),
                           detail="未完成项：%s" % cls_summary,
                           meta={"replan_count": replan_count})
        store.update_task(task_id, meta=meta)
        store.add_subtasks(task_id, new_subs)
        subtasks = list(subtasks) + new_subs
        seed = "\n".join(
            "[%s] %s | %s\n%s" % (r.get("id"), r.get("title"), r.get("status"), _clip(r.get("output"), 700))
            for r in all_results
        )
        remaining = max(30.0, config.TASK_TIMEOUT - (time.time() - started))
        new_results = await asyncio.wait_for(
            _run_dag(task_id, new_subs, user_id=user_id, fallback_model=fallback_model,
                     context_digest=context_digest, prior_seed=seed),
            timeout=remaining,
        )
        all_results.extend(new_results)
    return all_results, subtasks


async def _call_make_plan(goal: str, *, fallback_model: str, reasons: str, context_digest: str):
    """兼容旧测试里只接受 (goal, fallback_model=, reasons=) 的 monkeypatch。"""
    try:
        return await make_plan(goal, fallback_model=fallback_model, reasons=reasons,
                               context_digest=context_digest)
    except TypeError:
        return await make_plan(goal, fallback_model=fallback_model, reasons=reasons)


async def run_agent_task(*, goal: str, user_id: str, session_id: str,
                         model: str = "", score: int = 0, reasons: str = "",
                         title_hint: str = "", history: Optional[List[dict]] = None) -> Dict[str, Any]:
    """Public task boundary: one trace root and one shared token budget."""
    from plugins.core_utils import correlation
    corr = correlation.current()
    if not corr.get("turn_id"):
        correlation.set_current(session_id=session_id, user_id=user_id,
                                turn_id="agent-turn-" + uuid.uuid4().hex[:10])
    with trace.token_budget(config.TOKEN_BUDGET):
        with trace.span("agent_task", "run_agent_task", session_id=session_id,
                        model=model, score=score):
            return await _run_agent_task_impl(
                goal=goal, user_id=user_id, session_id=session_id, model=model,
                score=score, reasons=reasons, title_hint=title_hint, history=history,
            )


async def _run_agent_task_impl(*, goal: str, user_id: str, session_id: str,
                               model: str = "", score: int = 0, reasons: str = "",
                               title_hint: str = "", history: Optional[List[dict]] = None) -> Dict[str, Any]:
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

    # 单飞：同一会话已有长任务在跑 → 拒绝重复触发，不再并发跑两份
    if session_id and session_id in _ACTIVE_SESSIONS:
        logger.info("[agent] 会话 %s 已有任务在执行，忽略重复触发", session_id)
        return _duplicate_reply(_ACTIVE_SESSIONS[session_id])
    try:
        active_row = store.find_active_task(session_id) if session_id else None
    except Exception:
        active_row = None
    if active_row and active_row.get("task_id"):
        logger.info("[agent] 库中发现会话 %s 正在执行的任务 %s，忽略重复触发",
                    session_id, active_row.get("task_id"))
        return _duplicate_reply(active_row)

    task_id = "task-" + uuid.uuid4().hex[:12]
    trace.annotate(task_id=task_id)
    fallback_model = safe_model(model, model_for("large_summarizer", ""))
    title = title_hint or _clip(goal, 24) or "长任务"
    context_digest = _history_digest(history)
    store.create_task(task_id, session_id=session_id, user_id=user_id, model=fallback_model,
                      goal=goal, score=score, reasons=reasons, title=title)
    _ACTIVE_TASK_IDS.add(task_id)
    events.bus.publish(task_id, "task_start", "正在理解你的任务",
                       detail="自动识别为长任务；先做规划，再分派给子 Agent。",
                       meta={"score": score, "reasons": reasons})
    if session_id:
        _ACTIVE_SESSIONS[session_id] = {"task_id": task_id, "title": title, "started": time.time()}

    started = time.time()
    plan = {"task_name": title, "subtasks": []}
    results: List[dict] = []
    subtasks: List[dict] = []
    meta: Dict[str, Any] = {"planner_model": None, "planner_fallback": False,
                            "replan_count": 0, "history_chars": len(context_digest)}
    try:
        with trace.span("plan", "make_plan", model=fallback_model):
            plan_result = await _call_make_plan(goal, fallback_model=fallback_model, reasons=reasons,
                                                context_digest=context_digest)
        plan = plan_result["plan"]
        title = _clip(plan.get("task_name") or title, 24)
        subtasks = plan.get("subtasks") or []
        meta["planner_model"] = plan_result.get("model")
        meta["planner_fallback"] = bool(plan_result.get("fallback"))
        store.update_task(task_id, title=title, status="running", meta=meta)
        store.add_subtasks(task_id, subtasks)
        events.bus.publish(
            task_id, "plan", "已拆成 %d 个步骤" % len(subtasks),
            detail="；".join("%s. %s" % (i, s.get("title")) for i, s in enumerate(subtasks, 1)),
            meta={"planner_fallback": bool(plan_result.get("fallback"))},
        )
        if not subtasks:
            raise RuntimeError("规划没有产出可执行子任务")

        results, subtasks = await _execute_plan(
            task_id, subtasks, goal=goal, user_id=user_id, fallback_model=fallback_model,
            context_digest=context_digest, started=started, meta=meta,
        )
        status = _status_of(results)
        await control_boundary(task_id)
        # 总结固定走 summarizer 岗位；角色别名已切换到 models.codeseed.top 中转站。
        final = await _summarize(title=title, goal=goal, results=results,
                                 final_model=model_for("large_summarizer", fallback_model))
        await control_boundary(task_id)
        # 注意：不要把 tool_ledger 的原始收据（含参数 JSON）拼到用户最终回复里，
        # 否则会命中 sanitize_output 的“参数泄漏”规则，整段回复被降级成占位文案。
        # 事件流/任务状态里已有真实收据；这里只交付自然语言总结。
        _record_token_meta(meta)
        store.update_task(task_id, status=status, summary=final, meta=meta,
                          finished_at=_now())
        events.bus.publish(task_id, "task_done",
                           {"done": "任务完成", "partial": "任务部分完成", "failed": "任务未完成"}.get(status, "任务结束"),
                           detail=final[:1200], level="done" if status == "done" else "error",
                           status=status, meta={"elapsed": round(time.time() - started, 1)})
        return {"ok": status in ("done", "partial"), "task_id": task_id, "title": title,
                "status": status, "reply": final, "plan": plan, "results": results,
                "elapsed": round(time.time() - started, 1)}
    except TaskCancelled as exc:
        final = "任务已取消：%s。已保留此前完成的步骤与现场。" % (exc.reason or "用户取消")
        _record_token_meta(meta)
        store.set_control_effective(task_id, "cancelled", desired="cancel")
        store.update_task(task_id, status="cancelled", summary=final, meta=meta,
                          error=(exc.reason or "用户取消")[:300], finished_at=_now())
        events.bus.publish(task_id, "task_done", "任务已取消", detail=final,
                           level="warn", status="cancelled")
        return {"ok": False, "task_id": task_id, "title": title, "status": "cancelled",
                "reply": final, "plan": plan, "results": results,
                "elapsed": round(time.time() - started, 1)}
    except TaskTakeover as exc:
        final = ("已转人工接管：%s。自动执行已在安全边界停止，检查点与现场已保留；"
                 "需要人工释放接管后才能恢复。" % (exc.reason or "人工接管"))
        _record_token_meta(meta)
        store.set_control_effective(task_id, "awaiting_human", desired="takeover",
                                    note=exc.reason or "人工接管")
        store.update_task(task_id, status="awaiting_human", summary=final, meta=meta,
                          error=("已转人工接管：%s" % (exc.reason or "人工接管"))[:300])
        events.bus.publish(task_id, "task_done", "已转人工接管", detail=final,
                           level="warn", status="awaiting_human")
        return {"ok": False, "task_id": task_id, "title": title, "status": "awaiting_human",
                "reply": final, "plan": plan, "results": results,
                "elapsed": round(time.time() - started, 1)}
    except asyncio.TimeoutError:
        final = _fallback_reply(title, results, "整体超时（%ss）" % config.TASK_TIMEOUT)
        _record_token_meta(meta)
        store.update_task(task_id, status="interrupted", summary=final, meta=meta,
                          error="整体超时", finished_at=_now())
        events.bus.publish(task_id, "task_done", "任务超时", detail=final, level="error", status="interrupted")
        return {"ok": False, "task_id": task_id, "title": title, "status": "interrupted",
                "reply": final, "plan": plan, "results": results,
                "elapsed": round(time.time() - started, 1)}
    except Exception as exc:
        logger.error("[agent] task %s failed: %s", task_id, exc, exc_info=True)
        final = _fallback_reply(title, results, "执行失败：%s" % str(exc)[:200])
        _record_token_meta(meta)
        store.update_task(task_id, status="failed", summary=final, meta=meta, error=str(exc)[:500],
                          finished_at=_now())
        events.bus.publish(task_id, "task_done", "任务失败", detail=final, level="error", status="failed")
        return {"ok": False, "task_id": task_id, "title": title, "status": "failed",
                "reply": final, "plan": plan, "results": results,
                "elapsed": round(time.time() - started, 1)}
    finally:
        _ACTIVE_TASK_IDS.discard(task_id)
        if session_id:
            cur = _ACTIVE_SESSIONS.get(session_id)
            if cur and cur.get("task_id") == task_id:
                _ACTIVE_SESSIONS.pop(session_id, None)


async def resume_agent_task(task_id: str, *, release_takeover: bool = False,
                            requested_by: str = "") -> Dict[str, Any]:
    """Resume under the same trace/token-budget contract as a new task.

    - 正在执行中的暂停任务：原地恢复（请求 run，等待中的控制边界继续），立即返回。
    - 人工接管中的任务：必须显式 release_takeover=True 才能释放接管。
    - 非活跃任务：从检查点恢复执行。
    """
    task = store.get_task(task_id)
    if not task:
        return {"ok": False, "task_id": task_id, "status": "not_found", "reply": "任务不存在：%s" % task_id}
    ctrl = store.get_control(task_id)
    if task_id in _ACTIVE_TASK_IDS:
        if ctrl.get("effective") == "awaiting_human" or ctrl.get("desired") == "takeover":
            if not release_takeover:
                return {"ok": False, "task_id": task_id, "status": "awaiting_human",
                        "error": "TAKEOVER_ACTIVE", "resumed": False,
                        "reply": "任务处于人工接管状态；需显式释放接管后才能恢复。"}
        if ctrl.get("effective") == "cancelled" or ctrl.get("desired") == "cancel":
            return {"ok": False, "task_id": task_id, "status": "cancelled",
                    "error": "TASK_CANCELLED", "resumed": False, "reply": "任务已取消，不能恢复。"}
        if ctrl.get("effective") == "paused" or ctrl.get("desired") == "pause":
            store.request_control(task_id, "run", requested_by=requested_by or "resume", reason="人工恢复")
            try:
                from governance.evidence import append_event as _ev
                _ev(kind="control", action="resume", actor=requested_by or "resume",
                    capability="task:%s" % task_id, task_id=task_id, decision="requested",
                    reason="原地从暂停恢复")
            except Exception:
                pass
            return {"ok": True, "task_id": task_id, "status": "resuming", "resumed": True,
                    "in_place": True, "reply": "已请求从暂停处恢复执行，任务将在当前安全边界继续。"}
        return {"ok": True, "task_id": task_id, "status": task.get("status"), "resumed": False,
                "in_place": True, "reply": "任务正在执行中。"}

    if ctrl.get("effective") == "awaiting_human" or ctrl.get("desired") == "takeover":
        if not release_takeover:
            return {"ok": False, "task_id": task_id, "status": "awaiting_human",
                    "error": "TAKEOVER_ACTIVE", "resumed": False,
                    "reply": "任务处于人工接管状态；需显式释放接管后才能恢复。"}
    if str(task.get("status") or "") == "cancelled" or ctrl.get("desired") == "cancel":
        return {"ok": False, "task_id": task_id, "status": "cancelled",
                "error": "TASK_CANCELLED", "resumed": False, "reply": "任务已取消，不能恢复。"}

    from plugins.core_utils import correlation
    corr = correlation.current()
    if not corr.get("turn_id"):
        correlation.set_current(turn_id=task_id)
    with trace.token_budget(config.TOKEN_BUDGET):
        with trace.span("agent_task", "resume_agent_task", task_id=task_id, resumed=True):
            return await _resume_agent_task_impl(task_id, release_takeover=release_takeover,
                                                 requested_by=requested_by)


async def _resume_agent_task_impl(task_id: str, *, release_takeover: bool = False,
                                  requested_by: str = "") -> Dict[str, Any]:
    """从检查点恢复任务：success 子任务直接跳过，其余重新置 pending 继续跑。"""
    task = store.get_task(task_id)
    if not task:
        return {"ok": False, "task_id": task_id, "status": "not_found", "reply": "任务不存在：%s" % task_id}
    active_ids = {str(v.get("task_id")) for v in _ACTIVE_SESSIONS.values()}
    if task.get("status") == "done" or task_id in active_ids:
        return {"ok": True, "task_id": task_id, "status": task.get("status"),
                "reply": task.get("summary") or "任务已完成。", "resumed": False}
    subs = store.get_subtasks(task_id)
    if not subs:
        return {"ok": False, "task_id": task_id, "status": task.get("status") or "unknown",
                "reply": "该任务没有可恢复的子任务记录。", "resumed": False}
    session_id = str(task.get("session_id") or "")
    if session_id and session_id in _ACTIVE_SESSIONS:
        return _duplicate_reply(_ACTIVE_SESSIONS[session_id])
    # 人工释放接管/恢复暂停时，先把控制状态归零；释放动作写入证据账本。
    ctrl_before = store.get_control(task_id)
    store.reset_control_for_resume(task_id)
    if (ctrl_before.get("effective") == "awaiting_human" or ctrl_before.get("desired") == "takeover"
            or release_takeover):
        try:
            from governance.evidence import append_event as _ev
            _ev(kind="control", action="takeover_release", actor=requested_by or "resume",
                capability="task:%s" % task_id, task_id=task_id, decision="released",
                reason="人工释放接管并从检查点恢复")
        except Exception:
            pass

    goal = str(task.get("goal") or "")
    user_id = str(task.get("user_id") or "")
    title = str(task.get("title") or "长任务")
    fallback_model = str(task.get("model") or model_for("large_summarizer", ""))
    started = time.time()
    subtasks_payload: List[dict] = []
    completed: List[dict] = []
    remaining_count = 0
    for s in subs:
        sid = str(s["sub_id"])
        subtasks_payload.append({
            "id": sid, "title": s.get("title") or "", "goal": s.get("goal") or "",
            "capability": s.get("capability") or "auto",
            "depends_on": s.get("depends_on") or [], "evidence": s.get("evidence") or "",
            "on_fail": s.get("on_fail") or "",
        })
        st = str(s.get("status") or "pending")
        if st == "success":
            completed.append({"id": sid, "title": s.get("title") or "", "status": "success",
                              "output": s.get("output") or "", "error": "", "error_type": ""})
        else:
            # partial / failed / skipped / running / pending 一律重置为 pending 重试
            store.update_subtask(task_id, sid, status="pending", error="", error_type="",
                                 started_at="", finished_at="")
            remaining_count += 1

    meta = dict(task.get("meta") or {}) if isinstance(task.get("meta"), dict) else {}
    meta.setdefault("replan_count", 0)
    meta["resumed_at"] = _now()
    if session_id:
        _ACTIVE_SESSIONS[session_id] = {"task_id": task_id, "title": title, "started": started}
    _ACTIVE_TASK_IDS.add(task_id)
    results: List[dict] = []
    try:
        store.update_task(task_id, status="running", error="", meta=meta)
        events.bus.publish(task_id, "resume", "从检查点恢复任务：待执行 %d 个步骤" % remaining_count,
                           detail="已完成 %d 个步骤直接跳过，未完成步骤重新执行。" % len(completed))
        seed = "\n".join("[%s] %s | %s\n%s" % (r.get("id"), r.get("title"), r.get("status"),
                                              _clip(r.get("output"), 700)) for r in completed)
        results, subtasks = await _execute_plan(
            task_id, subtasks_payload, goal=goal, user_id=user_id, fallback_model=fallback_model,
            context_digest="", started=started, meta=meta, completed=completed, prior_seed=seed,
        )
        status = _status_of(results)
        await control_boundary(task_id)
        final = await _summarize(title=title, goal=goal, results=results,
                                 final_model=model_for("large_summarizer", fallback_model))
        await control_boundary(task_id)
        _record_token_meta(meta)
        store.update_task(task_id, status=status, summary=final, meta=meta, finished_at=_now())
        events.bus.publish(task_id, "task_done",
                           {"done": "任务完成", "partial": "任务部分完成", "failed": "任务未完成"}.get(status, "任务结束"),
                           detail=final[:1200], level="done" if status == "done" else "error",
                           status=status, meta={"elapsed": round(time.time() - started, 1)})
        return {"ok": status in ("done", "partial"), "task_id": task_id, "title": title,
                "status": status, "reply": final, "resumed": True, "results": results,
                "elapsed": round(time.time() - started, 1)}
    except TaskCancelled as exc:
        final = "任务已取消：%s。已保留此前完成的步骤与现场。" % (exc.reason or "用户取消")
        _record_token_meta(meta)
        store.set_control_effective(task_id, "cancelled", desired="cancel")
        store.update_task(task_id, status="cancelled", summary=final, meta=meta,
                          error=(exc.reason or "用户取消")[:300], finished_at=_now())
        events.bus.publish(task_id, "task_done", "任务已取消", detail=final,
                           level="warn", status="cancelled")
        return {"ok": False, "task_id": task_id, "title": title, "status": "cancelled",
                "reply": final, "resumed": True, "elapsed": round(time.time() - started, 1)}
    except TaskTakeover as exc:
        final = ("已转人工接管：%s。自动执行已在安全边界停止，检查点与现场已保留；"
                 "需要人工释放接管后才能恢复。" % (exc.reason or "人工接管"))
        _record_token_meta(meta)
        store.set_control_effective(task_id, "awaiting_human", desired="takeover",
                                    note=exc.reason or "人工接管")
        store.update_task(task_id, status="awaiting_human", summary=final, meta=meta,
                          error=("已转人工接管：%s" % (exc.reason or "人工接管"))[:300])
        events.bus.publish(task_id, "task_done", "已转人工接管", detail=final,
                           level="warn", status="awaiting_human")
        return {"ok": False, "task_id": task_id, "title": title, "status": "awaiting_human",
                "reply": final, "resumed": True, "elapsed": round(time.time() - started, 1)}
    except asyncio.TimeoutError:
        final = _fallback_reply(title, results, "整体超时（%ss）" % config.TASK_TIMEOUT)
        _record_token_meta(meta)
        store.update_task(task_id, status="interrupted", summary=final, meta=meta,
                          error="整体超时", finished_at=_now())
        events.bus.publish(task_id, "task_done", "任务超时", detail=final, level="error", status="interrupted")
        return {"ok": False, "task_id": task_id, "title": title, "status": "interrupted",
                "reply": final, "resumed": True, "elapsed": round(time.time() - started, 1)}
    except Exception as exc:
        logger.error("[agent] resume task %s failed: %s", task_id, exc, exc_info=True)
        final = _fallback_reply(title, [], "恢复执行失败：%s" % str(exc)[:200])
        _record_token_meta(meta)
        store.update_task(task_id, status="failed", summary=final, meta=meta, error=str(exc)[:500],
                          finished_at=_now())
        events.bus.publish(task_id, "task_done", "任务失败", detail=final, level="error", status="failed")
        return {"ok": False, "task_id": task_id, "title": title, "status": "failed",
                "reply": final, "resumed": True, "elapsed": round(time.time() - started, 1)}
    finally:
        _ACTIVE_TASK_IDS.discard(task_id)
        if session_id:
            cur = _ACTIVE_SESSIONS.get(session_id)
            if cur and cur.get("task_id") == task_id:
                _ACTIVE_SESSIONS.pop(session_id, None)