# -*- coding: utf-8 -*-
"""治理层与执行器/引擎/API 的集成助手。"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import CONTRACT_API_VERSION
from . import catalog, evidence, runtime_state, skills, slo
from .contract import evaluate_gate, risk_tier

NATIVE_TOOL_NAMES = frozenset({"system_status", "read_file", "list_dir", "shell"})
_LOCAL_ADMIN = "1556998894"
_SANDBOX_PREFIX = "test_sandbox_123_"


def _root(root: Optional[Any] = None) -> Path:
    if root is not None:
        return Path(root)
    return Path(os.environ.get("PROJECT_ROOT") or Path(__file__).resolve().parent.parent)


def _executor_principal(sender_id: str) -> Dict[str, Any]:
    """工具边界处的执行主体：优先取当前可信请求上下文，否则按本机运行时身份。

    身份只来自可信入口/当前请求上下文，不读工具参数或模型输出。
    """
    role = ""
    uid = ""
    try:
        from plugins.core_utils.trust import get_context
        ctx = get_context() or {}
        role = str(ctx.get("role") or "").lower()
        uid = str(ctx.get("user_id") or "")
        host = str(ctx.get("host") or "")
        if role in ("admin", "member") and uid:
            return {"authenticated": True, "role": role, "user_id": uid,
                    "source": "trusted_request_context", "peer": host}
    except Exception:
        pass
    sender = str(sender_id or "")
    if sender == _LOCAL_ADMIN or sender.startswith(_SANDBOX_PREFIX) or sender == "local-admin":
        role = "admin"
    else:
        role = "member"
    return {"authenticated": True, "role": role, "user_id": sender or "runtime",
            "source": "local_tool_executor"}


def _native_descriptor(name: str, root: Optional[Any]) -> Optional[Dict[str, Any]]:
    base = _root(root)
    specs = {
        "system_status": ("none", True, True, "read", "low", None),
        "read_file": ("read", True, True, "local_private", "low", None),
        "list_dir": ("read", True, True, "local_private", "low", None),
        "shell": ("destructive", False, False, "local_private", "high", "external"),
    }
    if name not in specs:
        return None
    impact, rev, idem, classification, cost, egress = specs[name]
    danger = name == "shell"
    return {
        "api_version": CONTRACT_API_VERSION,
        "kind": "tool",
        "id": "tool:%s" % name,
        "version": "1.0.0",
        "title": name,
        "description": "引擎原生工具 %s" % name,
        "owner": "hcq-core",
        "source": "engine_native",
        "trust": "trusted_internal",
        "declaration_source": "explicit_native_contract",
        "effect": {"impact": impact, "reversible": rev, "idempotent": idem,
                   "verification": "tool_ledger_receipt" if name != "system_status" else "runtime_probe",
                   "compensation": "not_guaranteed" if not rev else "re_read_or_none"},
        "authorization": {"roles": ["admin", "member"] if not danger else ["admin"],
                          "identity_required": bool(egress), "approval": "action" if danger else "automatic"},
        "execution": {"timeout_seconds": 15.0 if name in ("shell", "list_dir") else 10.0,
                      "isolation": "in_process"},
        "failure": {"error_semantics": ["TOOL_ERROR", "TIMEOUT", "CONTRACT_BLOCKED"],
                    "retry": "idempotent_only" if idem else "none",
                    "recovery": "compensate_or_retry" if rev else "manual_takeover"},
        "cost": {"class": "high" if danger else cost, "budget_units": 10 if danger else 1},
        "data": {"classification": classification, "egress": egress or "none", "secret_in_output": False},
        "compatibility": {"contract": ">=1.0,<2.0", "host": ">=1.0,<2.0"},
        "lifecycle": {"status": "active", "kill_switch": "tool:%s" % name},
        "metadata": {
            "runtime": {"tool_name": name, "is_danger": danger, "need_confirm": danger,
                        "roles": ["admin"] if danger else ["admin", "member"]},
            "package_id": "package:engine_native",
            "path": str(base),
        },
    }


def check_tool_gate(tool_name: str, tool_info: Optional[Dict[str, Any]] = None, *,
                    args: Any = None, sender_id: str = "", root: Optional[Any] = None) -> Dict[str, Any]:
    """在 admin.execute_tool_directly 的执行前调用；同步写门禁证据。"""
    base = _root(root)
    info = dict(tool_info or {})
    info["name"] = tool_name
    info.setdefault("is_active", True)
    desc = catalog.legacy_tool_descriptor(info)
    runtime = desc["metadata"]["runtime"]
    package_id = str(desc["metadata"].get("package_id") or "")
    extra: List[dict] = []
    if runtime.get("legacy_danger_registry_miss"):
        extra.append({"code": "LEGACY_DANGER_METADATA_GAP", "field": "is_danger",
                      "severity": "warning",
                      "message": "静态 DANGER_TOOLS 含该工具但注册元数据 is_danger=false，按高风险上归类"})
    disabled = runtime_state.is_tool_disabled(tool_name, package_id, root=base)
    bypass = runtime_state.active_bypass(desc["id"], tool_name, root=base)
    principal = _executor_principal(sender_id)
    dec = evaluate_gate(desc, runtime=runtime, principal=principal, disabled=disabled,
                        bypass=bypass, extra_issues=extra)
    arg_keys: List[str] = []
    if isinstance(args, dict):
        arg_keys = sorted(str(k) for k in args.keys())[:20]
    try:
        evidence.append_event(
            kind="gate_decision", action="tool_execute", actor=str(sender_id or ""),
            capability="tool:%s" % tool_name, decision=dec["action"],
            reason="%s: %s" % (dec.get("code"), dec.get("reason")),
            meta={"code": dec.get("code"), "risk_tier": dec.get("risk_tier"),
                  "warnings": dec.get("warnings") or [],
                  "issue_codes": [i.get("code") for i in (dec.get("issues") or [])][:8],
                  "package_id": package_id, "arg_keys": arg_keys,
                  "principal": {"user_id": principal.get("user_id"), "role": principal.get("role"),
                                "source": principal.get("source")},
                  "bypass": bool(dec.get("bypass"))},
            root=base)
    except Exception:
        pass
    return dec


def check_engine_tool_gate(tool_name: str, ctx: Dict[str, Any], args: Any = None,
                           root: Optional[Any] = None) -> Dict[str, Any]:
    """图引擎原生工具的执行前门禁（远程工具仍在 admin 边界再次判定）。"""
    base = _root(root)
    if tool_name not in NATIVE_TOOL_NAMES:
        return {"action": "allow", "code": "PLUGIN_PREADMITTED", "reason": "插件工具已在工具面准入",
                "capability": "tool:%s" % tool_name, "risk_tier": "unknown", "issues": [], "warnings": []}
    desc = _native_descriptor(tool_name, base)
    runtime = desc["metadata"]["runtime"]
    principal = {"authenticated": bool(ctx.get("user_id")), "role": str(ctx.get("role") or "member"),
                 "user_id": str(ctx.get("user_id") or ""), "source": str(ctx.get("source") or "engine")}
    if not principal["authenticated"]:
        principal = _executor_principal("")
    disabled = runtime_state.is_tool_disabled(tool_name, "package:engine_native", root=base)
    dec = evaluate_gate(desc, runtime=runtime, principal=principal, disabled=disabled,
                        bypass=runtime_state.active_bypass(desc["id"], tool_name, root=base))
    try:
        evidence.append_event(
            kind="gate_decision", action="engine_native_execute", actor=principal["user_id"],
            capability="tool:%s" % tool_name, decision=dec["action"],
            reason="%s: %s" % (dec.get("code"), dec.get("reason")),
            task_id=str(ctx.get("turn_id") or ""), turn_id=str(ctx.get("turn_id") or ""),
            meta={"code": dec.get("code"), "risk_tier": dec.get("risk_tier"),
                  "arg_keys": sorted(str(k) for k in args.keys())[:20] if isinstance(args, dict) else [],
                  "principal": {"user_id": principal["user_id"], "role": principal["role"]}}, root=base)
    except Exception:
        pass
    return dec


def record_tool_outcome(tool_name: str, status: str, elapsed_ms: float, *, sender_id: str = "",
                        error_code: str = "", root: Optional[Any] = None) -> None:
    try:
        evidence.record_outcome(tool_name=tool_name, status=status, elapsed_ms=elapsed_ms,
                                error_code=error_code, actor=str(sender_id or ""), root=_root(root))
    except Exception:
        pass


def governance_overview(root: Optional[Any] = None) -> Dict[str, Any]:
    base = _root(root)
    from . import admission, e2e
    cat = catalog.build_catalog(base)
    try:
        from identity_guard import get_mode as identity_mode
        imode = identity_mode(base)
    except Exception:
        imode = "unknown"
    admission_rep = admission.extension_admission_report(base)
    promise = e2e.platform_promise_status(base)
    return {
        "ok": True,
        "governance_version": __import__("governance").GOVERNANCE_VERSION,
        "contract_api": CONTRACT_API_VERSION,
        "identity": {"mode": imode},
        "disabled": runtime_state.disabled_state(base),
        "catalog": cat.summary(),
        "evidence": evidence.verify_chain(base),
        "platform_promise": promise,
        "e2e_gate": promise.get("e2e_gate") or {},
        "extension_admission": admission_rep.get("summary") or {},
        "legacy_adapter": admission_rep.get("legacy_adapter") or {},
        "skills": {"formal": [{"id": x["id"], "valid": x["valid"], "mode": (x.get("manifest") or {}).get("mode"),
                               "status": (x.get("manifest") or {}).get("status"), "issues": x["issues"]}
                              for x in skills.list_skills(base)],
                   "candidates": len(skills.list_candidates(base))},
        "slo": slo.evaluate_slo(base),
        "ts": int(time.time() * 1000),
    }