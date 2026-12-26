# -*- coding: utf-8 -*-
"""生产扩展准入与遗留适配器容忍边界。

硬条件（缺少任一即不具备生产准入资格）：
  - 可信来源：trusted_internal / trusted_reviewed，且不能是外部未审核；
  - 灰度能力：声明并具备灰度/分批发布手段；
  - 回滚能力：声明并具备回滚/恢复手段；
  - 紧急停用：有 kill_switch 且运行时停用链路可执行；
  - 端到端证据：该能力在最新发布中有真实运行路径的通过证据。

遗留适配器（backend plugins/* 无包级 manifest）允许临时存在，
但写明退出条件与容忍边界：一旦出现问题并影响项目推进，立即不再允许继续存在。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import evidence
from .e2e import list_e2e_runs, load_governance_config

_EXT_KINDS = ("plugin", "package")
_TRUSTED = ("trusted_internal", "trusted_reviewed")
_MISSING = ("", "none", "not_supported", "unknown")
_LEGACY_DEFAULT = {
    "allowed": True,
    "scope": ["backend_plugin_package_manifest"],
    "exit_condition": "新包级 manifest 适配器准备完成后替换 legacy_adapter",
    "tolerance_boundary": "旧兼容适配器出现问题并影响项目推进进度时，不再允许其继续存在",
    "no_deadline": True,
    "no_review_signal": True,
    "do_not_default_to_permanent": True,
}


def _root(root: Optional[Any] = None) -> Path:
    if root is not None:
        return Path(root)
    return Path(os.environ.get("PROJECT_ROOT") or Path(__file__).resolve().parent.parent)


def _latest_release_id(root: Optional[Any]) -> str:
    runs = list_e2e_runs(root, limit=1000)
    if not runs:
        return ""
    latest = max(runs, key=lambda r: (float(r.get("ts_epoch") or 0), int(r.get("seq") or 0)))
    return str(latest.get("release_id") or "")


def _capability_e2e_passed(capability_id: str, root: Optional[Any]) -> bool:
    latest = _latest_release_id(root)
    if not latest:
        return False
    for r in list_e2e_runs(root, limit=1000):
        if str(r.get("release_id") or "") != latest:
            continue
        if not r.get("passed") or not r.get("real_process"):
            continue
        target = str(r.get("target") or "")
        if target in (capability_id, "capability:%s" % capability_id, capability_id.split(":", 1)[-1]):
            return True
    return False


def evaluate_extension_admission(desc: Dict[str, Any], *, root: Optional[Any] = None) -> Dict[str, Any]:
    base = _root(root)
    kind = str(desc.get("kind") or "")
    cid = str(desc.get("id") or "")
    lifecycle = desc.get("lifecycle") if isinstance(desc.get("lifecycle"), dict) else {}
    trust = str(desc.get("trust") or "")
    status = str(lifecycle.get("status") or "")
    grayscale = str(lifecycle.get("grayscale") or "").strip().lower()
    rollback = str(lifecycle.get("rollback") or "").strip().lower()
    kill_switch = str(lifecycle.get("kill_switch") or "").strip()
    checks = {
        "extension_kind": kind in _EXT_KINDS,
        "trusted": trust in _TRUSTED,
        "active": status == "active",
        "grayscale": grayscale not in _MISSING,
        "rollback": rollback not in _MISSING,
        "emergency_stop": bool(kill_switch) and kind in _EXT_KINDS,
        "e2e_verified": _capability_e2e_passed(cid, base),
    }
    reasons = [("MISSING_%s" % k.upper()) for k, ok in checks.items() if not ok]
    admitted = all(checks.values())
    runtime_active = status == "active"
    production_claim = ("已获生产准入" if admitted else
                        ("运行中、未获生产准入" if runtime_active else "未运行且未获生产准入"))
    return {
        "capability": cid,
        "kind": kind,
        "title": desc.get("title") or cid,
        "source": desc.get("source") or "",
        "trust": trust,
        "lifecycle_status": status,
        "runtime_active": runtime_active,
        "admitted": admitted,
        "production_claim": production_claim,
        "checks": checks,
        "reasons": reasons,
    }


def extension_admission_report(root: Optional[Any] = None) -> Dict[str, Any]:
    from . import catalog
    base = _root(root)
    cat = catalog.build_catalog(base)
    items: List[Dict[str, Any]] = []
    try:
        from . import qq_policy
    except Exception:
        qq_policy = None
    for desc in sorted(cat.items.values(), key=lambda d: str(d.get("id") or "")):
        if desc.get("kind") not in _EXT_KINDS:
            continue
        item = evaluate_extension_admission(desc, root=base)
        if qq_policy is not None:
            try:
                cls = qq_policy.classify_extension_for_multi_user(str(item.get("capability") or ""), root=base)
                item["multi_user_class"] = cls.get("class")
                item["multi_user_allowed"] = cls.get("allowed_in_multi_user")
            except Exception:
                pass
        items.append(item)
    by_kind: Dict[str, Dict[str, int]] = {}
    for item in items:
        k = str(item.get("kind") or "?")
        bucket = by_kind.setdefault(k, {"total": 0, "admitted": 0, "blocked": 0})
        bucket["total"] += 1
        if item.get("admitted"):
            bucket["admitted"] += 1
        else:
            bucket["blocked"] += 1
    admitted = sum(1 for i in items if i.get("admitted"))
    running_unadmitted = [i for i in items if (not i.get("admitted")) and i.get("runtime_active")]
    mu_allowed = [i.get("capability") for i in items if i.get("multi_user_allowed")]
    mu_local = [i.get("capability") for i in items if not i.get("multi_user_allowed")]
    return {
        "policy": "灰度、回滚、紧急停用、可信来源与端到端证据是所有生产扩展的准入硬条件",
        "summary": {
            "total": len(items), "admitted": admitted, "blocked": len(items) - admitted,
            "runtime_active_unadmitted": len(running_unadmitted),
            "multi_user_allowed": len(mu_allowed),
            "multi_user_local_only": len(mu_local),
            "disclosure": "运行中、未获生产准入",
            "by_kind": by_kind,
        },
        "multi_user": {"allowed": mu_allowed, "local_only_or_blocked": mu_local,
                       "policy": "本地型旧工具不允许进入多用户场景；通用型可在安全边界内下放；多用户新能力需新增或自写插件/工具"},
        "items": items,
        "legacy_adapter": legacy_adapter_status(base),
        "evaluated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


def _incidents_path(root: Optional[Any]) -> Path:
    return evidence.governance_dir(root) / "legacy_adapter_incidents.jsonl"


def legacy_adapter_status(root: Optional[Any] = None) -> Dict[str, Any]:
    base = _root(root)
    cfg = load_governance_config(base)
    raw = cfg.get("legacy_adapter_policy") if isinstance(cfg.get("legacy_adapter_policy"), dict) else {}
    policy = dict(_LEGACY_DEFAULT)
    policy.update(raw)
    incidents: List[Dict[str, Any]] = []
    path = _incidents_path(base)
    if path.exists():
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    if isinstance(rec, dict):
                        incidents.append(rec)
                except Exception:
                    continue
        except OSError:
            pass
    blocking = [i for i in incidents if bool(i.get("affects_progress")) and not bool(i.get("resolved"))]
    allowed = bool(policy.get("allowed", True)) and not blocking
    from . import catalog
    cat = catalog.build_catalog(base)
    count = sum(1 for issues in cat.issues.values() for i in issues
                if i.get("code") == "PACKAGE_LEGACY_ADAPTER")
    reasons: List[str] = []
    if not bool(policy.get("allowed", True)):
        reasons.append("LEGACY_ADAPTER_POLICY_DISABLED")
    if blocking:
        reasons.append("LEGACY_ADAPTER_INCIDENT_BLOCKS_PROGRESS:%d" % len(blocking))
    return {
        "allowed": allowed,
        "present": count > 0,
        "count": count,
        "scope": list(policy.get("scope") or []),
        "exit_condition": str(policy.get("exit_condition") or ""),
        "tolerance_boundary": str(policy.get("tolerance_boundary") or ""),
        "incidents": len(incidents),
        "blocking_incidents": len(blocking),
        "no_deadline": bool(policy.get("no_deadline", True)),
        "no_review_signal": bool(policy.get("no_review_signal", True)),
        "do_not_default_to_permanent": bool(policy.get("do_not_default_to_permanent", True)),
        "reasons": reasons,
    }


def record_legacy_incident(*, summary: str, affects_progress: bool = False,
                           actor: str = "", root: Optional[Any] = None) -> Dict[str, Any]:
    base = _root(root)
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "summary": str(summary or "")[:300],
        "affects_progress": bool(affects_progress),
        "actor": str(actor or "")[:120],
        "resolved": False,
    }
    path = _incidents_path(base)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    ev = evidence.append_event(
        kind="legacy_adapter_incident", action="report", actor=str(actor or ""),
        capability="legacy_adapter:backend_plugins_dir",
        decision="blocked" if rec["affects_progress"] else "recorded",
        reason=rec["summary"], meta=rec, root=base,
    )
    rec["evidence_seq"] = ev.get("seq")
    return {"ok": True, "incident": rec, "legacy_adapter": legacy_adapter_status(base)}