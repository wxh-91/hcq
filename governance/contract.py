# -*- coding: utf-8 -*-
"""统一能力契约：校验、风险分层、兼容判定与执行前门禁。

本模块只做纯判定，不读写磁盘、不调用工具。不同来源（工具注册表、引擎插件、
后端插件包、DSH 插件、Skill）先被目录适配器归一化为同一种描述，再经这里
给出唯一解释。高风险能力声明不完整或与运行时元数据冲突时默认拒绝。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from . import CONTRACT_API_VERSION, HOST_API_VERSION

KINDS = ("tool", "plugin", "package", "skill")
IMPACTS = ("none", "read", "write", "external", "destructive", "privileged")
TRUST_LEVELS = ("trusted_internal", "trusted_reviewed", "external_unreviewed", "untrusted")
LIFECYCLE_STATES = ("active", "inactive", "quarantined", "disabled", "review_required", "candidate", "retired")
DATA_CLASSIFICATIONS = ("public", "internal", "local_private", "sensitive")
EGRESS_LEVELS = ("none", "allowlisted", "external")
APPROVAL_MODES = ("automatic", "action", "task")
RECOVERY_MODES = ("auto_retry", "compensate_or_retry", "manual_takeover", "not_guaranteed")
COST_CLASSES = ("low", "mid", "high")

_REQUIRED_TOP = (
    "api_version", "kind", "id", "version", "owner", "source", "trust", "title",
    "effect", "authorization", "execution", "failure", "cost", "data",
    "compatibility", "lifecycle",
)
_REQUIRED_SUB = {
    "effect": ("impact", "reversible", "idempotent", "verification", "compensation"),
    "authorization": ("roles", "identity_required", "approval"),
    "execution": ("timeout_seconds", "isolation"),
    "failure": ("error_semantics", "retry", "recovery"),
    "cost": ("class", "budget_units"),
    "data": ("classification", "egress", "secret_in_output"),
    "compatibility": ("contract", "host"),
    "lifecycle": ("status", "kill_switch"),
}

# 与 admin.py 中 DANGER_TOOLS 对齐的静态高风险兜底名称；只用于风险上归类，
# 不替代执行层权限检查，也不因注册元数据漏标而降低风险。
KNOWN_DANGER_TOOLS = frozenset({
    "execute_shell", "aup_execute_shell", "run_bash_script", "run_shell",
    "write_file", "replace_line", "delete_line", "insert_line", "clean_media",
    "add_admin", "del_admin", "win_shell", "win_ui_automation",
})

_VER_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?(?:[-+][A-Za-z0-9._-]+)?$")


def parse_version(value: Any) -> Optional[Tuple[int, int, int]]:
    m = _VER_RE.match(str(value or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def version_in_range(version: Any, spec: Any) -> bool:
    """简单且可判定的版本范围：>= <= > < == 逗号组合。非法输入失败关闭。"""
    ver = parse_version(version)
    if ver is None:
        return False
    text = str(spec or "").strip()
    if not text or text == "*":
        return True
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if not parts:
        return False
    for part in parts:
        m = re.match(r"^(>=|<=|>|<|==)?\s*(\d+\.\d+(?:\.\d+)?)$", part)
        if not m:
            return False
        op = m.group(1) or "=="
        bound = parse_version(m.group(2))
        if bound is None:
            return False
        if op == ">=" and not (ver >= bound):
            return False
        if op == "<=" and not (ver <= bound):
            return False
        if op == ">" and not (ver > bound):
            return False
        if op == "<" and not (ver < bound):
            return False
        if op == "==" and not (ver == bound):
            return False
    return True


def _issue(code: str, field: str, message: str, severity: str = "error") -> Dict[str, str]:
    return {"code": code, "field": field, "message": message, "severity": severity}


def validate_descriptor(desc: Any) -> List[Dict[str, str]]:
    """返回问题清单；空清单表示契约结构完整、取值合法。"""
    issues: List[Dict[str, str]] = []
    if not isinstance(desc, dict):
        return [_issue("CONTRACT_MISSING", "$", "能力描述不是对象")]
    for key in _REQUIRED_TOP:
        if key not in desc or desc.get(key) in (None, ""):
            issues.append(_issue("CONTRACT_FIELD_MISSING", key, "缺少契约字段 %s" % key))
    for section, fields in _REQUIRED_SUB.items():
        val = desc.get(section)
        if not isinstance(val, dict):
            if section in desc and desc.get(section) is not None:
                issues.append(_issue("CONTRACT_FIELD_INVALID", section, "%s 必须是对象" % section))
            continue
        for field in fields:
            if field not in val or val.get(field) in (None, ""):
                issues.append(_issue("CONTRACT_FIELD_MISSING", "%s.%s" % (section, field),
                                     "缺少契约字段 %s.%s" % (section, field)))

    if desc.get("api_version") and not version_in_range(desc.get("api_version"), ">=%s,<%s" % (
            CONTRACT_API_VERSION, str(int(HOST_API_VERSION.split(".")[0]) + 1) + ".0")):
        issues.append(_issue("CONTRACT_API_UNSUPPORTED", "api_version",
                             "契约 API 版本不受支持: %s" % desc.get("api_version")))
    if desc.get("kind") not in KINDS:
        issues.append(_issue("CONTRACT_FIELD_INVALID", "kind", "kind 必须属于 %s" % (KINDS,)))
    if desc.get("trust") not in TRUST_LEVELS:
        issues.append(_issue("CONTRACT_FIELD_INVALID", "trust", "未知 trust: %r" % desc.get("trust")))
    if parse_version(desc.get("version")) is None:
        issues.append(_issue("CONTRACT_FIELD_INVALID", "version", "version 必须是 semver 形式"))

    effect = desc.get("effect") or {}
    if isinstance(effect, dict):
        if effect.get("impact") not in IMPACTS:
            issues.append(_issue("CONTRACT_FIELD_INVALID", "effect.impact",
                                 "未知 impact: %r" % effect.get("impact")))
        for f in ("reversible", "idempotent"):
            if f in effect and not isinstance(effect.get(f), bool):
                issues.append(_issue("CONTRACT_FIELD_INVALID", "effect.%s" % f, "%s 必须是布尔值" % f))

    auth = desc.get("authorization") or {}
    if isinstance(auth, dict):
        roles = auth.get("roles")
        if not isinstance(roles, list) or not roles:
            issues.append(_issue("CONTRACT_FIELD_INVALID", "authorization.roles", "roles 必须是非空列表"))
        if auth.get("approval") not in APPROVAL_MODES:
            issues.append(_issue("CONTRACT_FIELD_INVALID", "authorization.approval",
                                 "approval 必须属于 %s" % (APPROVAL_MODES,)))
        if "identity_required" in auth and not isinstance(auth.get("identity_required"), bool):
            issues.append(_issue("CONTRACT_FIELD_INVALID", "authorization.identity_required",
                                 "identity_required 必须是布尔值"))

    execution = desc.get("execution") or {}
    if isinstance(execution, dict):
        t = execution.get("timeout_seconds")
        if not isinstance(t, (int, float)) or isinstance(t, bool) or t <= 0:
            issues.append(_issue("CONTRACT_FIELD_INVALID", "execution.timeout_seconds",
                                 "timeout_seconds 必须是正数"))

    failure = desc.get("failure") or {}
    if isinstance(failure, dict):
        es = failure.get("error_semantics")
        if not isinstance(es, list) or not es:
            issues.append(_issue("CONTRACT_FIELD_INVALID", "failure.error_semantics",
                                 "error_semantics 必须是非空列表"))
        if failure.get("recovery") not in RECOVERY_MODES:
            issues.append(_issue("CONTRACT_FIELD_INVALID", "failure.recovery",
                                 "recovery 必须属于 %s" % (RECOVERY_MODES,)))

    cost = desc.get("cost") or {}
    if isinstance(cost, dict):
        if cost.get("class") not in COST_CLASSES:
            issues.append(_issue("CONTRACT_FIELD_INVALID", "cost.class", "cost.class 取值非法"))
        bu = cost.get("budget_units")
        if not isinstance(bu, (int, float)) or isinstance(bu, bool) or bu < 0:
            issues.append(_issue("CONTRACT_FIELD_INVALID", "cost.budget_units", "budget_units 必须是非负数"))

    data = desc.get("data") or {}
    if isinstance(data, dict):
        if data.get("classification") not in DATA_CLASSIFICATIONS:
            issues.append(_issue("CONTRACT_FIELD_INVALID", "data.classification", "classification 取值非法"))
        if data.get("egress") not in EGRESS_LEVELS:
            issues.append(_issue("CONTRACT_FIELD_INVALID", "data.egress", "egress 取值非法"))
        if "secret_in_output" in data and not isinstance(data.get("secret_in_output"), bool):
            issues.append(_issue("CONTRACT_FIELD_INVALID", "data.secret_in_output", "secret_in_output 必须是布尔值"))

    compat = desc.get("compatibility") or {}
    if isinstance(compat, dict):
        for field in ("contract", "host"):
            if not version_in_range(HOST_API_VERSION, compat.get(field)):
                issues.append(_issue("CONTRACT_INCOMPATIBLE", "compatibility.%s" % field,
                                     "宿主版本 %s 不满足兼容范围 %r" % (HOST_API_VERSION, compat.get(field))))

    lifecycle = desc.get("lifecycle") or {}
    if isinstance(lifecycle, dict) and lifecycle.get("status") not in LIFECYCLE_STATES:
        issues.append(_issue("CONTRACT_FIELD_INVALID", "lifecycle.status", "lifecycle.status 取值非法"))
    return issues


def risk_tier(desc: Any, runtime: Optional[Dict[str, Any]] = None) -> str:
    """风险不确定时向上归类：无法判定的一律按 high。"""
    if not isinstance(desc, dict):
        return "high"
    runtime = runtime or {}
    effect = desc.get("effect") if isinstance(desc.get("effect"), dict) else {}
    impact = str(effect.get("impact") or "")
    cid = str(desc.get("id") or "")
    tool_name = str(runtime.get("tool_name") or cid.replace("tool:", ""))
    if (impact in ("destructive", "privileged")
            or bool(runtime.get("is_danger")) or bool(runtime.get("need_confirm"))
            or tool_name in KNOWN_DANGER_TOOLS
            or effect.get("reversible") is False and impact not in ("none", "read")):
        return "high"
    data = desc.get("data") if isinstance(desc.get("data"), dict) else {}
    if impact in ("write", "external") or data.get("egress") in ("external", "allowlisted"):
        return "medium"
    if impact in ("none", "read"):
        return "low"
    return "high"


def _consistency_issues(desc: Dict[str, Any], runtime: Optional[Dict[str, Any]]) -> List[Dict[str, str]]:
    if not runtime or desc.get("kind") != "tool":
        return []
    effect = desc.get("effect") or {}
    impact = str(effect.get("impact") or "")
    issues: List[Dict[str, str]] = []
    if runtime.get("is_danger") and impact in ("none", "read"):
        issues.append(_issue("CONTRACT_MISMATCH", "effect.impact",
                             "运行时标记为危险工具，但契约声明影响为 %s" % impact))
    if runtime.get("need_confirm") and impact == "none":
        issues.append(_issue("CONTRACT_MISMATCH", "effect.impact",
                             "运行时要求确认，但契约声明无副作用"))
    if impact in ("destructive", "privileged") and not (runtime.get("is_danger") or runtime.get("need_confirm")):
        issues.append(_issue("CONTRACT_MISMATCH", "effect.impact",
                             "契约声明 %s，但运行时未标记危险/需确认" % impact))
    if runtime.get("roles") is not None:
        auth = desc.get("authorization") if isinstance(desc.get("authorization"), dict) else {}
        expected = set(str(r) for r in (auth.get("roles") or []))
        actual = set(str(r) for r in (runtime.get("roles") or []))
        if expected and actual and expected != actual:
            issues.append(_issue("CONTRACT_MISMATCH", "authorization.roles",
                                 "契约角色 %s 与运行时角色 %s 不一致" % (sorted(expected), sorted(actual))))
    return issues


def _bypass_active(bypass: Optional[Dict[str, Any]], now: float,
                   capability: str = "", tool_name: str = "") -> bool:
    if not isinstance(bypass, dict):
        return False
    try:
        exp = float(bypass.get("expires_at") or 0)
    except Exception:
        return False
    scope = str(bypass.get("scope") or "").strip()
    if not (exp > now and bypass.get("approver") and bypass.get("reason") and scope):
        return False
    if not capability and not tool_name:
        return True
    targets = [t for t in (capability, tool_name) if t]
    for target in targets:
        if scope == target:
            return True
        pat = r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(target)
        if re.search(pat, scope):
            return True
    return False


def _result(action: str, code: str, reason: str, *, capability: str = "", risk: str = "high",
            issues: Optional[List[Dict[str, str]]] = None, warnings: Optional[List[str]] = None,
            bypass: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "action": action,
        "code": code,
        "reason": reason,
        "capability": capability,
        "risk_tier": risk,
        "issues": issues or [],
        "warnings": warnings or [],
        "bypass": bypass if action == "allow_with_warning" else None,
        "decided_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


def evaluate_gate(desc: Optional[Dict[str, Any]], *, runtime: Optional[Dict[str, Any]] = None,
                  principal: Optional[Dict[str, Any]] = None, disabled: bool = False,
                  bypass: Optional[Dict[str, Any]] = None, now: Optional[float] = None,
                  extra_issues: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
    """执行前门禁。返回 action: allow | allow_with_warning | deny。"""
    now = time.time() if now is None else float(now)
    if not isinstance(desc, dict):
        cap_id = str((runtime or {}).get("tool_name") or "unknown")
        return _result("deny", "CONTRACT_MISSING", "能力未声明契约，不能执行", capability=cap_id, risk="high")
    cap_id = str(desc.get("id") or (runtime or {}).get("tool_name") or "unknown")
    risk = risk_tier(desc, runtime)
    issues = list(extra_issues or []) + validate_descriptor(desc)
    issues.extend(_consistency_issues(desc, runtime))

    compat_issues = [i for i in issues if i["code"] in ("CONTRACT_INCOMPATIBLE", "CONTRACT_API_UNSUPPORTED")]
    if compat_issues:
        return _result("deny", "CONTRACT_INCOMPATIBLE", compat_issues[0]["message"],
                       capability=cap_id, risk=risk, issues=issues)

    # 身份边界不可被应急旁路绕过：旁路只越过停用/字段缺陷。
    principal = principal or {}
    data = desc.get("data") if isinstance(desc.get("data"), dict) else {}
    auth = desc.get("authorization") if isinstance(desc.get("authorization"), dict) else {}
    needs_identity = bool(auth.get("identity_required")) or data.get("egress") in ("external", "allowlisted")
    if needs_identity and not principal.get("authenticated", False):
        return _result("deny", "IDENTITY_REQUIRED", "该能力需要可信身份，当前请求未通过身份认证",
                       capability=cap_id, risk=risk, issues=issues)

    tool_name = str((runtime or {}).get("tool_name") or cap_id.replace("tool:", ""))
    # 带范围、期限与审批来源的应急旁路可以越过停用/字段缺陷，但不能越过兼容性或身份约束。
    if _bypass_active(bypass, now, capability=cap_id, tool_name=tool_name):
        return _result("allow_with_warning", "EMERGENCY_BYPASS",
                       "已使用受范围、期限和审计约束的应急旁路", capability=cap_id,
                       risk=risk, issues=issues, warnings=["应急旁路生效: %s" % bypass.get("reason")],
                       bypass=bypass)

    lifecycle = desc.get("lifecycle") if isinstance(desc.get("lifecycle"), dict) else {}
    status = str(lifecycle.get("status") or "")
    if disabled or status in ("disabled", "inactive", "retired"):
        return _result("deny", "CAPABILITY_DISABLED", "能力已被停用或处于非活跃状态",
                       capability=cap_id, risk=risk, issues=issues)
    if status in ("quarantined", "review_required"):
        return _result("deny", "CAPABILITY_QUARANTINED", "能力处于隔离/待审查状态，不能执行",
                       capability=cap_id, risk=risk, issues=issues)

    hard_issues = [i for i in issues if i.get("severity", "error") == "error"]
    # 声明与运行时行为不一致属于契约缺陷：无论风险档位都拒绝并隔离。
    if any(i.get("code") == "CONTRACT_MISMATCH" for i in hard_issues):
        first = next(i for i in hard_issues if i.get("code") == "CONTRACT_MISMATCH")
        return _result("deny", "CONTRACT_MISMATCH", first["message"],
                       capability=cap_id, risk=risk, issues=issues)
    if hard_issues:
        if risk == "low":
            warnings = [i["message"] for i in hard_issues]
            return _result("allow_with_warning", "CONTRACT_WARN", "低风险能力契约不完整，仅告警并审计",
                           capability=cap_id, risk=risk, issues=issues, warnings=warnings)
        code = "CONTRACT_MISMATCH" if any(i["code"] == "CONTRACT_MISMATCH" for i in hard_issues) else "CONTRACT_INCOMPLETE"
        return _result("deny", code, hard_issues[0]["message"], capability=cap_id, risk=risk, issues=issues)

    # 外部出口/敏感数据：未认证主体不能触发；高风险动作要求 admin。
    if risk == "high" and needs_identity and str(principal.get("role") or "") != "admin":
        return _result("deny", "FORBIDDEN", "高风险外部能力只允许管理员身份执行",
                       capability=cap_id, risk=risk, issues=issues)

    if hard_issues:
        # 只有低风险才可能到达这里；保留分支以便未来 severity 调整时失败关闭。
        return _result("deny", "CONTRACT_INVALID", hard_issues[0]["message"],
                       capability=cap_id, risk=risk, issues=issues)
    return _result("allow", "OK", "契约通过", capability=cap_id, risk=risk, issues=issues)


def descriptor_digest(desc: Dict[str, Any]) -> str:
    raw = json.dumps(desc, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
