# -*- coding: utf-8 -*-
"""无 root 的包管理工具：盘点、证据、计划、禁用、恢复、验证。

权限上限（不 root）：
- `pm disable-user --user 0`：用户级禁用，重启后仍生效，可 `pm enable` 恢复。
- `pm uninstall --user 0`：用户级卸载，保留系统 APK，可 `cmd package install-existing` 恢复。
- 不能改 /system、不能改系统分区、不能绕过厂商签名保护；被保护的包会明确失败。
"""
from __future__ import annotations

import hashlib
import json
from typing import Optional

from aup_core import AUPError, aup_tool

from . import bridge, pending, policy

CATEGORY = "android"


def _raise_aup(e: Exception):
    code = getattr(e, "code", "ANDROID_PKG_ERROR")
    raise AUPError(code, str(e),
                   suggestion="检查包名/设备连接；被保护包不要重试硬禁，改用用户级替代方案") from e


def _evidence_summary(ev: dict) -> dict:
    return {
        "package": ev.get("package"),
        "installed": ev.get("installed"),
        "enabled": ev.get("enabled"),
        "disabled": ev.get("disabled"),
        "system": ev.get("system"),
        "path": ev.get("path"),
        "version_name": ev.get("version_name"),
        "flags": ev.get("flags"),
        "granted_permissions": (ev.get("granted_permissions") or [])[:30],
    }


def _evidence_hash(ev: dict) -> str:
    payload = json.dumps(_evidence_summary(ev), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _recommendation(category: str) -> str:
    return {
        "protected": "不要禁用：关键系统/安全/通信包，禁用会导致权限、通话、输入或系统 UI 缺失",
        "candidate": "可进入禁用计划；先看它是否被其他应用依赖，再让用户确认",
        "user_choice": "让用户决定：可能是默认浏览器/商店/云备份，禁用会影响日常使用",
        "unknown": "证据不足：先查用途、依赖与使用频率，不默认禁用",
    }.get(category, "需人工判断")


@aup_tool(
    name="android_pkg_inventory",
    description=(
        "[原子·只读] 盘点系统包并做初筛：区分 protected（关键包）、candidate（厂商广告/遥测/商店）、"
        "user_choice（可能影响日常）、unknown。默认只返回候选与摘要，不倾倒全量列表。"
    ),
    category=CATEGORY,
    is_danger=False,
    params_schema={
        "required": [],
        "properties": {
            "serial": {"type": "string", "description": "设备 serial；单设备可省略"},
            "system_only": {"type": "boolean", "description": "只列系统包，默认 true"},
            "include_uninstalled": {"type": "boolean", "description": "包含已用户级卸载的包，默认 false"},
            "view": {"type": "string", "description": "candidates/all/protected，默认 candidates"},
            "limit": {"type": "integer", "description": "最多返回条数，默认 80"},
        },
    },
    suggestion_hint="候选太多时先按厂商包名前缀筛选；禁用前必须逐个看 evidence",
)
async def android_pkg_inventory(serial: str = None, system_only: bool = True,
                                include_uninstalled: bool = False,
                                view: str = "candidates", limit: int = 80) -> str:
    if view not in ("candidates", "all", "protected"):
        raise AUPError("INVALID_ARGUMENT", "view 只能是 candidates/all/protected")
    limit = max(1, min(int(limit or 80), 300))
    try:
        data = await bridge.packages(serial=serial, system_only=system_only,
                                     include_uninstalled=include_uninstalled)
        items = data.get("packages") or []
        classified = []
        for item in items:
            c = policy.classify(item.get("package"), item)
            classified.append({**item, **c})
        counts = {}
        for item in classified:
            counts[item["category"]] = counts.get(item["category"], 0) + 1
        if view == "candidates":
            selected = [x for x in classified if x["category"] in ("candidate", "user_choice")]
        elif view == "protected":
            selected = [x for x in classified if x["category"] == "protected"]
        else:
            selected = classified
        return json.dumps({
            "ok": True,
            "serial": data.get("serial"),
            "total": len(classified),
            "counts": counts,
            "view": view,
            "truncated": len(selected) > limit,
            "items": selected[:limit],
            "note": "candidate 只是初筛，不等于可无脑禁用；下一步用 android_pkg_evidence 看依赖/权限",
        }, ensure_ascii=False, indent=2)
    except Exception as e:
        _raise_aup(e)


@aup_tool(
    name="android_pkg_evidence",
    description=(
        "[原子·只读] 单个包的证据：安装状态、系统标记、版本、APK 路径、授予权限、"
        "策略分类与建议。禁用/卸载前必须先调用它。"
    ),
    category=CATEGORY,
    is_danger=False,
    params_schema={
        "required": ["serial", "package"],
        "properties": {
            "serial": {"type": "string", "description": "设备 serial"},
            "package": {"type": "string", "description": "包名，如 com.miui.msa"},
        },
    },
    suggestion_hint="包不存在或 dumpsys 失败时确认包名与设备状态",
)
async def android_pkg_evidence(serial: str, package: str) -> str:
    try:
        data = await bridge.package_evidence(serial, package)
        ev = data.get("evidence") or {}
        c = policy.classify(package, ev)
        return json.dumps({
            "ok": True,
            "classification": c,
            "evidence": _evidence_summary(ev),
            "recommendation": _recommendation(c["category"]),
        }, ensure_ascii=False, indent=2)
    except Exception as e:
        _raise_aup(e)


@aup_tool(
    name="android_pkg_plan",
    description=(
        "[原子·只读] 生成禁用/卸载计划并签发一次性 confirmation_id（15 分钟）。"
        "protected 包直接拒绝；candidate/user_choice 可签发，但必须由用户明确同意后再执行。"
    ),
    category=CATEGORY,
    is_danger=False,
    params_schema={
        "required": ["serial", "package"],
        "properties": {
            "serial": {"type": "string", "description": "设备 serial"},
            "package": {"type": "string", "description": "包名"},
            "action": {"type": "string", "description": "disable/uninstall，默认 disable"},
            "mode": {"type": "string", "description": "disable-user/uninstall-user，默认 disable-user"},
            "reason": {"type": "string", "description": "为什么禁用，例如“广告/遥测/占内存”"},
            "allow_unknown": {"type": "boolean", "description": "仅用户明确要求时，允许 unknown 包进入计划"},
        },
    },
    suggestion_hint="protected 不要绕过；user_choice 先问用户是否接受功能损失",
)
async def android_pkg_plan(serial: str, package: str, action: str = "disable",
                           mode: str = "disable-user", reason: str = "",
                           allow_unknown: bool = False) -> str:
    action = (action or "disable").strip().lower()
    mode = (mode or "disable-user").strip().lower()
    if action not in ("disable", "uninstall"):
        raise AUPError("INVALID_ARGUMENT", "action 只能是 disable/uninstall")
    if mode not in ("disable-user", "uninstall-user"):
        raise AUPError("INVALID_ARGUMENT", "mode 只能是 disable-user/uninstall-user")
    if action == "disable" and mode != "disable-user":
        raise AUPError("INVALID_ARGUMENT", "disable 必须配 mode=disable-user")
    if action == "uninstall" and mode != "uninstall-user":
        raise AUPError("INVALID_ARGUMENT", "uninstall 必须配 mode=uninstall-user")
    try:
        data = await bridge.package_evidence(serial, package)
        ev = data.get("evidence") or {}
        c = policy.classify(package, ev)
        blocked = c["category"] == "protected"
        if action == "uninstall" and c["category"] not in ("candidate", "user_choice"):
            blocked = True
        if c["category"] == "unknown" and not allow_unknown:
            blocked = True
        if blocked:
            return json.dumps({
                "ok": False,
                "blocked": True,
                "classification": c,
                "message": "该包未通过策略（%s），不能执行 %s；如确需处理请人工评估或显式 allow_unknown" % (
                    c["category"], action),
            }, ensure_ascii=False, indent=2)

        evidence_hash = _evidence_hash(ev)
        token, expires = pending.issue(
            serial, package, action, mode,
            policy_version=policy.POLICY_VERSION,
            evidence_hash=evidence_hash,
        )
        return json.dumps({
            "ok": True,
            "blocked": False,
            "classification": c,
            "evidence": _evidence_summary(ev),
            "mandate": {
                "policy_version": policy.POLICY_VERSION,
                "evidence_hash": evidence_hash,
                "strength": "explicit",
                "scope": {
                    "serial": serial,
                    "package": package,
                    "action": action,
                    "mode": mode,
                },
            },
            "plan": {
                "serial": serial,
                "package": package,
                "action": action,
                "mode": mode,
                "reason": reason,
                "confirmation_id": token,
                "expires_at": expires,
                "next_tool": "android_pkg_disable",
                "permanent": True,
                "warning": (
                    "disable-user 在重启后仍生效，可用 android_pkg_enable 恢复；"
                    "uninstall-user 会隐藏当前用户的应用，恢复用 install-existing。"
                    "系统更新/恢复出厂可能恢复厂商包。"
                ),
                "note": "先向用户展示包名、用途、风险；用户明确同意后，再把 confirmation_id 传给 android_pkg_disable",
            },
        }, ensure_ascii=False, indent=2)
    except Exception as e:
        _raise_aup(e)


@aup_tool(
    name="android_pkg_disable",
    description=(
        "[原子·写入] 执行用户级禁用/卸载：必须带 android_pkg_plan 签发的 confirmation_id。"
        "默认 disable-user（重启后仍生效、可恢复）；uninstall-user 更激进，需显式 mode。"
    ),
    category=CATEGORY,
    is_danger=True,
    need_confirm=True,
    params_schema={
        "required": ["serial", "package", "confirmation_id"],
        "properties": {
            "serial": {"type": "string", "description": "设备 serial"},
            "package": {"type": "string", "description": "包名"},
            "confirmation_id": {"type": "string", "description": "android_pkg_plan 返回的一次性 token"},
            "mode": {"type": "string", "description": "disable-user/uninstall-user，默认 disable-user"},
        },
    },
    suggestion_hint="token 过期/不匹配时重新 plan；被保护包不要反复硬试",
)
async def android_pkg_disable(serial: str, package: str, confirmation_id: str,
                              mode: str = "disable-user") -> str:
    mode = (mode or "disable-user").strip().lower()
    if mode not in ("disable-user", "uninstall-user"):
        raise AUPError("INVALID_ARGUMENT", "mode 只能是 disable-user/uninstall-user")
    action = "disable" if mode == "disable-user" else "uninstall"
    try:
        pending.consume(confirmation_id, serial, package, action,
                       policy_version=policy.POLICY_VERSION)
        data = await bridge.package_action(serial, package, action, mode, confirmation_id)
        state = data.get("state") or {}
        key = "disabled" if mode == "disable-user" else "installed"
        expected = True if mode == "disable-user" else False
        ok = bool(data.get("result_ok")) and state.get(key) == expected
        if not ok:
            raise AUPError("PACKAGE_NOT_DISABLED",
                           "系统拒绝或未生效：%s" % (data.get("output") or data.get("state")),
                           suggestion="被保护/依赖包不要硬禁；换用户级替代方案或跳过")
        return json.dumps({
            "ok": True,
            "permanent": True,
            "mode": mode,
            "output": data.get("output"),
            "state": data.get("state"),
            "rollback": "android_pkg_enable" if mode == "disable-user" else "android_pkg_enable(mode=restore)",
        }, ensure_ascii=False, indent=2)
    except AUPError:
        raise
    except Exception as e:
        _raise_aup(e)


@aup_tool(
    name="android_pkg_enable",
    description=(
        "[原子·写入] 恢复被用户级禁用/卸载的包：mode=enable 调 pm enable；"
        "mode=restore 调 cmd package install-existing。恢复动作不需要 confirmation。"
    ),
    category=CATEGORY,
    is_danger=False,
    params_schema={
        "required": ["serial", "package"],
        "properties": {
            "serial": {"type": "string", "description": "设备 serial"},
            "package": {"type": "string", "description": "包名"},
            "mode": {"type": "string", "description": "enable/restore，默认 enable"},
        },
    },
    suggestion_hint="恢复失败时先 verify 当前状态，再决定 enable 还是 restore",
)
async def android_pkg_enable(serial: str, package: str, mode: str = "enable") -> str:
    mode = (mode or "enable").strip().lower()
    if mode not in ("enable", "restore"):
        raise AUPError("INVALID_ARGUMENT", "mode 只能是 enable/restore")
    action = "enable" if mode == "enable" else "restore"
    try:
        data = await bridge.package_action(serial, package, action,
                                           "enable" if mode == "enable" else "install-existing")
        return json.dumps({
            "ok": bool(data.get("result_ok")),
            "mode": mode,
            "output": data.get("output"),
            "state": data.get("state"),
        }, ensure_ascii=False, indent=2)
    except Exception as e:
        _raise_aup(e)


@aup_tool(
    name="android_pkg_verify",
    description=(
        "[原子·只读] 验证包状态：installed/enabled/disabled/APK 路径。"
        "禁用后、重启后、恢复后都应调用；不把“命令返回成功”当最终成功。"
    ),
    category=CATEGORY,
    is_danger=False,
    params_schema={
        "required": ["serial", "package"],
        "properties": {
            "serial": {"type": "string", "description": "设备 serial"},
            "package": {"type": "string", "description": "包名"},
        },
    },
    suggestion_hint="状态与预期不符时重新 evidence，不要直接重复写入",
)
async def android_pkg_verify(serial: str, package: str) -> str:
    try:
        data = await bridge.package_status(serial, package)
        return json.dumps({"ok": True, "state": data.get("state")},
                          ensure_ascii=False, indent=2)
    except Exception as e:
        _raise_aup(e)


TOOLS = (
    android_pkg_inventory,
    android_pkg_evidence,
    android_pkg_plan,
    android_pkg_disable,
    android_pkg_enable,
    android_pkg_verify,
)
