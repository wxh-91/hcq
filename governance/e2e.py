# -*- coding: utf-8 -*-
"""端到端证据硬门禁：平台化承诺必须先有真实进程 + 网关 + 真实模型 API 的证据。

证据统一追加到哈希链账本（kind=e2e_run），不支持删除。对外承诺状态由
platform_promise_status() 基于证据计算，不信任调用方自报。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import evidence

_DEFAULTS = {
    "enabled": True,
    "min_passed_runs": 3,
    "required_targets": ["gateway:governance", "gateway:model_chat"],
    "require_real_process": True,
    "require_gateway": True,
    "require_model_api": True,
}


def _root(root: Optional[Any] = None) -> Path:
    if root is not None:
        return Path(root)
    return Path(os.environ.get("PROJECT_ROOT") or Path(__file__).resolve().parent.parent)


def load_governance_config(root: Optional[Any] = None) -> Dict[str, Any]:
    path = _root(root) / "config" / "governance.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def e2e_config(root: Optional[Any] = None) -> Dict[str, Any]:
    cfg = dict(_DEFAULTS)
    loaded = (load_governance_config(root).get("e2e_gate") or {})
    if isinstance(loaded, dict):
        for k, v in loaded.items():
            if v is not None:
                cfg[k] = v
    return cfg


def record_e2e_run(*, release_id: str, target: str, passed: bool, checks: Optional[List[Any]] = None,
                   real_process: bool = False, via_gateway: bool = False,
                   model_api_called: bool = False, provider: str = "", model: str = "",
                   elapsed_ms: float = 0.0, details: Optional[Dict[str, Any]] = None,
                   actor: str = "", root: Optional[Any] = None) -> Dict[str, Any]:
    """记录一次端到端验证结果；真实进程/网关/模型 API 标记缺一不可由调用方伪造为通过。"""
    rid = str(release_id or "").strip()
    tgt = str(target or "").strip()
    if not rid:
        raise ValueError("release_id is required")
    if not tgt:
        raise ValueError("target is required")
    check_list = [str(x)[:300] for x in (checks or [])][:40]
    meta = {
        "release_id": rid[:120],
        "target": tgt[:120],
        "passed": bool(passed),
        "checks": check_list,
        "real_process": bool(real_process),
        "via_gateway": bool(via_gateway),
        "model_api_called": bool(model_api_called),
        "provider": str(provider or "")[:120],
        "model": str(model or "")[:120],
        "elapsed_ms": round(float(elapsed_ms or 0), 2),
        "details": details or {},
    }
    return evidence.append_event(
        kind="e2e_run", action="verify", actor=actor, capability=tgt,
        decision="passed" if passed else "failed",
        reason="; ".join(check_list)[:300],
        meta=meta, root=root,
    )


def list_e2e_runs(root: Optional[Any] = None, limit: int = 200) -> List[Dict[str, Any]]:
    rows = evidence.tail(max(1, min(int(limit or 200), 1000)), kind="e2e_run", root=root)
    out: List[Dict[str, Any]] = []
    for rec in rows:
        meta = dict(rec.get("meta") or {})
        out.append({
            "seq": rec.get("seq"),
            "ts": rec.get("ts"),
            "ts_epoch": rec.get("ts_epoch"),
            "release_id": meta.get("release_id"),
            "target": meta.get("target"),
            "decision": rec.get("decision"),
            "passed": bool(meta.get("passed")),
            "checks": meta.get("checks") or [],
            "real_process": bool(meta.get("real_process")),
            "via_gateway": bool(meta.get("via_gateway")),
            "model_api_called": bool(meta.get("model_api_called")),
            "provider": meta.get("provider") or "",
            "model": meta.get("model") or "",
            "elapsed_ms": meta.get("elapsed_ms") or 0,
            "details": meta.get("details") or {},
            "hash": rec.get("hash"),
        })
    return out


def evaluate_e2e_gate(root: Optional[Any] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """发布门禁：只判定最新发布是否有真实进程/网关/模型 API 证据，不做运行时持续判定或过期计时。"""
    cfg = e2e_config(root)
    min_passed = max(1, int(cfg.get("min_passed_runs") or 1))
    required = [str(t) for t in (cfg.get("required_targets") or []) if str(t).strip()]
    runs = list_e2e_runs(root, limit=1000)
    result: Dict[str, Any] = {
        "ok": False,
        "release_id": "",
        "required_targets": required,
        "min_passed_runs": min_passed,
        "passed_runs": 0,
        "failed_runs": 0,
        "targets": {},
        "reasons": [],
        "last_run_at": "",
        "evaluated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    if not bool(cfg.get("enabled", True)):
        result["reasons"].append("E2E_GATE_DISABLED：发布门禁被关闭，按失败关闭处理")
        return result
    if not runs:
        result["reasons"].append("E2E_EVIDENCE_MISSING：没有真实进程/网关端到端发布证据")
        return result
    latest = max(runs, key=lambda r: (float(r.get("ts_epoch") or 0), int(r.get("seq") or 0)))
    release_id = str(latest.get("release_id") or "")
    release_runs = [r for r in runs if str(r.get("release_id") or "") == release_id]
    result["release_id"] = release_id
    result["last_run_at"] = str(latest.get("ts") or "")
    result["failed_runs"] = sum(1 for r in release_runs if not r.get("passed"))
    result["passed_runs"] = sum(1 for r in release_runs if r.get("passed"))
    if result["failed_runs"]:
        result["reasons"].append("E2E_RELEASE_HAS_FAILED_RUN：该发布存在失败证据，需重新发布验证")
    for target in required:
        tr = [r for r in release_runs if str(r.get("target") or "") == target]
        valid = []
        bad_flags = []
        for r in tr:
            if not r.get("passed"):
                continue
            if bool(cfg.get("require_real_process", True)) and not r.get("real_process"):
                bad_flags.append("real_process")
                continue
            if bool(cfg.get("require_gateway", True)) and not r.get("via_gateway"):
                bad_flags.append("via_gateway")
                continue
            if target.endswith("model_chat") and bool(cfg.get("require_model_api", True)) \
                    and not r.get("model_api_called"):
                bad_flags.append("model_api_called")
                continue
            valid.append(r)
        result["targets"][target] = {
            "passed_runs": len(valid),
            "required_runs": min_passed,
            "ok": len(valid) >= min_passed,
            "missing_flags": sorted(set(bad_flags)),
        }
        if len(valid) < min_passed:
            result["reasons"].append("E2E_TARGET_INSUFFICIENT：%s 有效通过 %d/%d 次" % (
                target, len(valid), min_passed))
    if bool(cfg.get("require_model_api", True)):
        model_valid = [r for r in release_runs if r.get("passed") and r.get("model_api_called")
                       and r.get("real_process") and r.get("via_gateway")]
        if len(model_valid) < min_passed:
            result["reasons"].append("E2E_MODEL_API_INSUFFICIENT：真实模型 API 通过 %d/%d 次" % (
                len(model_valid), min_passed))
    result["ok"] = not result["reasons"] and bool(required)
    if not required:
        result["reasons"].append("E2E_TARGETS_NOT_CONFIGURED：未配置必须验证的目标")
        result["ok"] = False
    return result


def platform_promise_status(root: Optional[Any] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """对外承诺状态：以最新发布门禁为准，不做运行时持续判定；平台化生产就绪恒为 false。"""
    cfg = load_governance_config(root)
    pc = cfg.get("platform_commitment") if isinstance(cfg.get("platform_commitment"), dict) else {}
    hard_violations: List[str] = []
    for key in ("multi_tenant", "marketplace", "billing", "platform_shell",
                "external_untrusted_plugins_in_production"):
        if bool(pc.get(key)):
            hard_violations.append("HARD_CONSTRAINT_VIOLATED:%s" % key)
    gate = evaluate_e2e_gate(root)
    reasons = list(hard_violations) + list(gate.get("reasons") or [])
    disclosure: Dict[str, Any] = {}
    try:
        from . import admission
        rep = admission.extension_admission_report(root)
        disclosure = {
            "runtime_active_unadmitted": rep.get("summary", {}).get("runtime_active_unadmitted", 0),
            "statement": "未通过生产准入但仍在单用户运行面的扩展：运行中、未获生产准入",
            "items": [i for i in rep.get("items", []) if i.get("production_claim") == "运行中、未获生产准入"],
        }
    except Exception as exc:
        disclosure = {"error": str(exc)[:160]}
    claim_allowed = bool(gate.get("ok")) and not hard_violations
    return {
        "level": str(pc.get("level") or "single_user_production_with_controlled_inner_extensions"),
        "single_user_production_claim_allowed": claim_allowed,
        "platform_production_ready": False,
        "claim": ("single_user_production_with_controlled_inner_extensions"
                  if claim_allowed else ("single_user_production_blocked_by_hard_constraint"
                  if hard_violations else "single_user_production_pending_e2e_evidence")),
        "claim_state": "verified" if claim_allowed else ("blocked" if hard_violations else "pending_release_gate"),
        "hard_constraints": {k: bool(pc.get(k)) for k in (
            "multi_tenant", "marketplace", "billing", "platform_shell",
            "external_untrusted_plugins_in_production")},
        "hard_constraints_ok": not hard_violations,
        "e2e_gate": gate,
        "release_evidence_policy": "真实端到端证据是发布门禁，不是运行时持续承诺；发布时重新取得真实证据",
        "internal_trust": "日常内部信任由身份、权限、契约门禁、审计、健康度与回归测试等常规治理证据维持",
        "extensions_disclosure": disclosure,
        "reasons": reasons,
        "scope_note": "只承诺单用户生产级与可信内环受控扩展；不承诺平台化生产就绪、多租户、市场、计费或平台外壳",
    }
