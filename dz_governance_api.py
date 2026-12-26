# -*- coding: utf-8 -*-
"""dz.py 的治理 / 改进闭环 / 记忆审批 HTTP 接口层（2026-12-26 从 dz.py 拆出）。

职责：只做 HTTP 参数校验、身份门禁与响应封装；业务委托给 governance.* /
improvement_automation / memory_policy。依赖由 dz.py 启动时 configure 注入。
"""
from __future__ import annotations

import asyncio
import logging
import time

from fastapi import Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)
_principal_fn = None


def configure(principal_fn, log=None) -> None:
    """由 dz.py 注入可信身份解析函数与日志器（避免循环导入）。"""
    global _principal_fn, logger
    _principal_fn = principal_fn
    if log is not None:
        logger = log


def _request_principal(request: Request):
    if _principal_fn is None:
        raise RuntimeError("dz_governance_api.configure() 尚未调用")
    return _principal_fn(request)


async def _gov_overview(request: Request):
    try:
        from governance.integration import governance_overview
        return JSONResponse(await asyncio.to_thread(governance_overview))
    except Exception as exc:
        logger.error("[governance] overview 失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _gov_capabilities(request: Request):
    try:
        from governance import catalog
        q = request.query_params
        cat = await asyncio.to_thread(catalog.build_catalog)
        items = cat.list_items(kind=str(q.get("kind") or ""), status=str(q.get("status") or ""),
                               source=str(q.get("source") or ""))
        return JSONResponse({"ok": True, "summary": cat.summary(), "items": items,
                             "compat_matrix": cat.compat_matrix() if str(q.get("matrix") or "") in ("1", "true") else None,
                             "ts": int(time.time() * 1000)})
    except Exception as exc:
        logger.error("[governance] capabilities 失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _gov_evidence(request: Request):
    try:
        from governance import evidence
        limit = int(request.query_params.get("limit") or 50)
        kind = str(request.query_params.get("kind") or "")
        data = await asyncio.to_thread(
            lambda: {"ok": True, "chain": evidence.verify_chain(), "items": evidence.tail(limit, kind=kind)})
        data["ts"] = int(time.time() * 1000)
        return JSONResponse(data)
    except Exception as exc:
        logger.error("[governance] evidence 失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _gov_slo(request: Request):
    try:
        from governance.slo import evaluate_slo
        return JSONResponse({"ok": True, "slo": await asyncio.to_thread(evaluate_slo)})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _gov_promise(request: Request):
    try:
        from governance.e2e import platform_promise_status
        return JSONResponse({"ok": True, "platform_promise": await asyncio.to_thread(platform_promise_status),
                             "ts": int(time.time() * 1000)})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _gov_e2e(request: Request):
    try:
        from governance.e2e import evaluate_e2e_gate, list_e2e_runs
        gate = await asyncio.to_thread(evaluate_e2e_gate)
        runs = await asyncio.to_thread(lambda: list_e2e_runs(limit=int(request.query_params.get("limit") or 50)))
        return JSONResponse({"ok": True, "e2e_gate": gate, "runs": runs, "ts": int(time.time() * 1000)})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _gov_e2e_record(request: Request):
    principal = _request_principal(request)
    if not principal.is_admin():
        return JSONResponse({"ok": False, "error": "FORBIDDEN", "message": "需要可信管理员身份"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "无效 JSON"}, status_code=400)
    if not isinstance(body, dict):
        body = {}
    checks = body.get("checks") if isinstance(body.get("checks"), list) else []
    details = body.get("details") if isinstance(body.get("details"), dict) else {}
    try:
        from governance.e2e import record_e2e_run
        rec = await asyncio.to_thread(
            record_e2e_run,
            release_id=str(body.get("release_id") or ""),
            target=str(body.get("target") or ""),
            passed=bool(body.get("passed")),
            checks=checks,
            real_process=bool(body.get("real_process")),
            via_gateway=bool(body.get("via_gateway")),
            model_api_called=bool(body.get("model_api_called")),
            provider=str(body.get("provider") or ""),
            model=str(body.get("model") or ""),
            elapsed_ms=float(body.get("elapsed_ms") or 0),
            details=details,
            actor=principal.user_id,
        )
        return JSONResponse({"ok": True, "evidence_seq": rec.get("seq"), "hash": rec.get("hash")})
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=400)
    except Exception as exc:
        logger.error("[governance] e2e record 失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _gov_admission(request: Request):
    try:
        from governance.admission import extension_admission_report
        report = await asyncio.to_thread(extension_admission_report)
        return JSONResponse({"ok": True, **report})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _gov_skills(request: Request):
    try:
        from governance import skills
        return JSONResponse({"ok": True, "skills": skills.list_skills(),
                             "candidates": skills.list_candidates(), "ts": int(time.time() * 1000)})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _gov_skill_candidate_submit(request: Request):
    principal = _request_principal(request)
    if not principal.is_admin():
        return JSONResponse({"ok": False, "error": "FORBIDDEN", "message": "需要可信管理员身份"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        from governance.skills import submit_candidate
        res = await asyncio.to_thread(
            submit_candidate,
            title=str(body.get("title") or ""), summary=str(body.get("summary") or ""),
            scope=body.get("scope") if isinstance(body.get("scope"), dict) else {},
            principles=body.get("principles") if isinstance(body.get("principles"), list) else [],
            steps=body.get("steps") if isinstance(body.get("steps"), list) else [],
            acceptance=body.get("acceptance") if isinstance(body.get("acceptance"), list) else [],
            failure_branches=body.get("failure_branches") if isinstance(body.get("failure_branches"), list) else [],
            source_trace=str(body.get("source_trace") or ""), actor=principal.user_id,
        )
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _gov_skill_candidate_approve(request: Request, candidate_id: str):
    principal = _request_principal(request)
    if not principal.is_admin():
        return JSONResponse({"ok": False, "error": "FORBIDDEN", "message": "需要可信管理员身份"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        from governance.skills import approve_candidate
        res = await asyncio.to_thread(
            approve_candidate, str(candidate_id or ""), principal=principal,
            approval_ref=str(body.get("approval_ref") or ""),
            target_mode=str(body.get("target_mode") or "advisory"),
            skill_id=str(body.get("skill_id") or ""),
            scope_override=body.get("scope_override") if isinstance(body.get("scope_override"), dict) else None,
        )
        return JSONResponse(res, status_code=200 if res.get("ok") else 403 if res.get("error") == "FORBIDDEN" else 400)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _gov_lifecycle_disable(request: Request, kind: str, target: str):
    return await _gov_lifecycle(request, kind, target, "disable")


async def _gov_lifecycle_enable(request: Request, kind: str, target: str):
    return await _gov_lifecycle(request, kind, target, "enable")


async def _gov_lifecycle(request: Request, kind: str, target: str, action: str):
    principal = _request_principal(request)
    if not principal.is_admin():
        return JSONResponse({"ok": False, "error": "FORBIDDEN", "message": "需要可信管理员身份"}, status_code=403)
    if action not in ("disable", "enable"):
        return JSONResponse({"ok": False, "error": "INVALID_ACTION"}, status_code=400)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        from governance.runtime_state import set_disabled
        res = set_disabled(kind, target, action == "disable", actor=principal.user_id,
                           reason=str(body.get("reason") or "")[:200])
        return JSONResponse(res)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _tools_health(request: Request):
    """GET /api/tools/health：工具健康度报告（只读 tool_ledger.jsonl）。"""
    try:
        from plugins.core_utils import tool_health
        force = str(request.query_params.get("refresh") or "").strip().lower() in ("1", "true", "yes")
        data = tool_health.report(force=force)
        return JSONResponse({"ok": True, "ts": int(time.time() * 1000), **data})
    except Exception as exc:
        logger.error("[tools] health 接口失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


# ==================== [P9] 改进闭环自动化与移动端审批卡片接口 ====================
def _improve_who(request: Request) -> str:
    """审批人只来自可信入口身份；未认证返回空串，由调用方拒绝，不再静默回退 local-admin。"""
    principal = _request_principal(request)
    return principal.user_id if principal.authenticated else ""


def _improve_is_mobile(request: Request) -> bool:
    return str(request.headers.get("x-hcq-client") or "").strip().lower() in ("android", "mobile")


async def _improve_status(request: Request):
    """GET /api/improve/status：配置、预算、调度状态、待审批数量、最近审计。"""
    try:
        import improvement_automation as ia
        st = await asyncio.to_thread(ia.automation_status)
        return JSONResponse(st)
    except Exception as exc:
        logger.error("[improve] status 接口失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _improve_cards(request: Request):
    """GET /api/improve/cards：审批卡片历史列表，支持状态/工具/日期筛选。"""
    try:
        import improvement_automation as ia
        q = request.query_params
        cards = await asyncio.to_thread(
            ia.list_cards, None, str(q.get("status") or ""), str(q.get("tool") or ""),
            str(q.get("from") or q.get("date_from") or ""),
            str(q.get("to") or q.get("date_to") or ""),
            int(q.get("limit") or 100),
        )
        pending = await asyncio.to_thread(ia.list_cards, None, "pending_approval", "", "", "", 100)
        return JSONResponse({"ok": True, "ts": int(time.time() * 1000),
                             "cards": cards, "pending_count": len(pending)})
    except Exception as exc:
        logger.error("[improve] cards 接口失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _improve_card_detail(cycle_id: str):
    """GET /api/improve/cards/{cycle_id}：卡片详情（候选、验证、观察报告、审批/触发审计）。"""
    try:
        import improvement_automation as ia
        detail = await asyncio.to_thread(ia.get_card, None, str(cycle_id or ""))
        if not detail:
            return JSONResponse({"ok": False, "error": "找不到卡片: %s" % cycle_id}, status_code=404)
        return JSONResponse({"ok": True, "card": detail})
    except Exception as exc:
        logger.error("[improve] card detail 接口失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _improve_decision(request: Request, cycle_id: str):
    """POST /api/improve/cards/{cycle_id}/decision：A 允许 / B 不允许 / C 自定义（幂等）。"""
    principal = _request_principal(request)
    if not principal.is_admin():
        return JSONResponse({"ok": False, "error": "FORBIDDEN", "message": "审批需要可信管理员身份"}, status_code=403)
    try:
        import improvement_automation as ia
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        decision = str(body.get("decision") or "").strip()
        reason = str(body.get("reason") or "")
        text = str(body.get("text") or body.get("feedback") or "")
        confirm = bool(body.get("confirm"))
        idem = str(body.get("idempotency_key") or body.get("idempotency") or "")
        review_days = body.get("review_after_days")
        try:
            review_days = int(review_days) if review_days not in (None, "") else None
        except Exception:
            review_days = None
        res = await asyncio.to_thread(
            ia.decide_card, None, str(cycle_id or ""), decision,
            principal.user_id, reason, text, confirm, idem,
            "mobile" if _improve_is_mobile(request) else "api", "",
            review_days, None, None, True,
        )
        try:
            from governance.evidence import append_event as _gov_ev
            _gov_ev(kind="approval", action="decision", actor=principal.user_id,
                    capability="improvement:%s" % cycle_id, decision=decision or "unknown",
                    reason=reason[:200], meta={"ok": bool(res.get("ok")),
                                              "idempotency_key": idem[:120],
                                              "principal_source": principal.source,
                                              "review_after_days": review_days})
        except Exception:
            pass
        if res.get("ok"):
            code = 200
        elif res.get("need_confirm"):
            code = 428
        elif "已有审批结果" in str(res.get("error") or ""):
            code = 409
        else:
            code = 400
        return JSONResponse(res, status_code=code)
    except Exception as exc:
        logger.error("[improve] decision 接口失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _improve_trigger(request: Request):
    """POST /api/improve/trigger：手动触发一次自动周期（审计按 manual/event/timer 记录）。"""
    principal = _request_principal(request)
    if not principal.is_admin():
        return JSONResponse({"ok": False, "error": "FORBIDDEN", "message": "触发改进周期需要可信管理员身份"}, status_code=403)
    try:
        import improvement_automation as ia
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        mode = str(body.get("mode") or "manual").strip().lower()
        if mode not in ("auto", "event", "timer", "manual"):
            return JSONResponse({"ok": False, "error": "mode 必须是 auto/event/timer/manual"}, status_code=400)
        model = str(body.get("model") or "").strip() or None
        if model:
            try:
                import improvement_center as ic
                ic.load_model_entry(model)
            except Exception as exc:
                return JSONResponse({"ok": False, "error": "models.yaml 中找不到模型: %s (%s)" % (model, exc)},
                                    status_code=400)
        force_timer = bool(body.get("force_timer"))
        src = mode
        force_event = mode == "event"
        run = await asyncio.to_thread(
            ia.run_automation, None, src, force_event, force_timer, model, None, None, None)
        return JSONResponse(run)
    except Exception as exc:
        logger.error("[improve] trigger 接口失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _improve_audit(request: Request):
    """GET /api/improve/audit?limit=：自动触发审计 + 审批审计。"""
    try:
        import improvement_automation as ia
        limit = int(request.query_params.get("limit") or 50)
        return JSONResponse(await asyncio.to_thread(ia.audit_tail, None, limit))
    except Exception as exc:
        logger.error("[improve] audit 接口失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


# ==================== [统一记忆策略层] 取消审批 / 统一汇入 / 群聊与他人隔离 ====================
async def _memory_approvals(request: Request):
    """GET /api/memory/approvals?status=pending&limit=50：策略概览与历史审批记录（兼容接口）。"""
    principal = _request_principal(request)
    if not principal.is_admin():
        return JSONResponse({"ok": False, "error": "FORBIDDEN", "message": "审批列表需要可信管理员身份"},
                            status_code=403)
    try:
        from memory_policy import list_requests, policy_summary
        status = str(request.query_params.get("status") or "").strip()
        try:
            limit = int(request.query_params.get("limit") or 50)
        except Exception:
            limit = 50
        requests_rows = await asyncio.to_thread(list_requests, status=status, limit=limit)
        summary = await asyncio.to_thread(policy_summary)
        return JSONResponse({
            "ok": True,
            "requests": requests_rows,
            "pending_count": summary.get("pending_count", 0),
            "policy": summary,
            "ts": int(time.time() * 1000),
        })
    except Exception as exc:
        logger.error("[memory] approvals 接口失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


async def _memory_approval_decision(request: Request, request_id: str):
    """POST /api/memory/approvals/{request_id}/decision：approve / reject（可信管理员）。"""
    principal = _request_principal(request)
    if not principal.is_admin():
        return JSONResponse({"ok": False, "error": "FORBIDDEN", "message": "审批需要可信管理员身份"},
                            status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    decision = str(body.get("decision") or "").strip()
    note = str(body.get("note") or body.get("reason") or "")[:300]
    try:
        from memory_policy import decide_request
        res = await asyncio.to_thread(
            decide_request, str(request_id or ""), decision,
            actor=principal.user_id, note=note,
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=400)
    except Exception as exc:
        logger.error("[memory] decision 接口失败: %s", exc, exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)
    if res.get("ok"):
        code = 200
    elif res.get("error") == "NOT_FOUND":
        code = 404
    elif res.get("error") == "ALREADY_DECIDED":
        code = 409
    else:
        code = 400
    return JSONResponse(res, status_code=code)
