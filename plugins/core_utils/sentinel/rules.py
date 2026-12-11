# -*- coding: utf-8 -*-
"""Deterministic phone-guard rules.

The phone runs the same rules locally so it can act while the PC is off.
This copy exists so the PC can explain decisions, keep an audit trail and
serve a rules snapshot to the phone.  No model judgement here: only package
classes and explicit owner watchlists.
"""
from __future__ import annotations

from typing import Any, Dict, List

RULES_VERSION = "2026-12-06.1"

# Anything here must never be auto-killed.  Prefixes cover vendor launchers,
# input methods, telephony and the accessibility/notification plumbing itself.
PROTECTED_PACKAGES = {
    "android",
    "com.hcq.core",
    "com.android.systemui",
    "com.android.settings",
    "com.android.phone",
    "com.android.server.telecom",
    "com.android.permissioncontroller",
    "com.android.bluetooth",
    "com.android.nfc",
    "com.android.emergency",
    "moe.shizuku.privileged.api",
}

PROTECTED_PREFIXES = (
    "com.android.",
    "com.google.android.",
    "com.miui.",
    "com.huawei.",
    "com.coloros.",
    "com.oppo.",
    "com.vivo.",
    "com.samsung.android.",
    "com.sec.android.",
    "com.oneplus.",
    "com.realme.",
)

# Package-level hints only.  Ad SDKs usually live *inside* an app, so the real
# action is disabling ad components (AppManager-style), not killing the host.
AD_SDK_HINTS = (
    "com.google.android.gms.ads",
    "com.facebook.ads",
    "com.applovin",
    "com.unity3d.ads",
    "com.bytedance.sdk",
    "com.tencent.gdt",
    "com.kwad",
    "com.baidu.mobads",
    "com.miui.analytics",
    "com.umeng.analytics",
)

ALLOWED_KINDS = {
    "notification", "foreground", "process", "heartbeat", "action",
    "boot", "permission", "file", "clipboard",
}


def _matches_prefix(package: str, prefixes: tuple) -> bool:
    return any(package == p.rstrip(".") or package.startswith(p) for p in prefixes)


def classify_package(package: str, watchlist: List[str] | None = None) -> str:
    pkg = str(package or "").strip()
    if not pkg:
        return "unknown"
    if pkg in PROTECTED_PACKAGES or _matches_prefix(pkg, PROTECTED_PREFIXES):
        return "protected"
    if any(h in pkg for h in AD_SDK_HINTS):
        return "ad_risk"
    if pkg in set(watchlist or []):
        return "watch"
    return "unknown"


def evaluate_event(event: Dict[str, Any], watchlist: List[str] | None = None) -> Dict[str, Any]:
    """Return one advisory action.  The phone may ignore it while auto-kill is off."""
    kind = str(event.get("kind") or "").strip()
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    pkg = str(payload.get("package") or event.get("package") or "").strip()
    klass = classify_package(pkg, watchlist)

    if klass == "protected":
        return {"action": "none", "reason": "protected package", "severity": 0,
                "package": pkg, "class": klass}

    if kind == "notification":
        if klass in ("ad_risk", "watch"):
            return {"action": "mute_notifications", "reason": "owner watchlist/ad hint",
                    "severity": 2, "package": pkg, "class": klass}
        return {"action": "none", "reason": "ordinary notification", "severity": 0,
                "package": pkg, "class": klass}

    if kind == "foreground":
        if klass == "ad_risk":
            return {"action": "freeze_suggested", "reason": "ad-risk package in foreground",
                    "severity": 2, "package": pkg, "class": klass}
        if klass == "watch":
            return {"action": "observe", "reason": "watchlist package in foreground",
                    "severity": 1, "package": pkg, "class": klass}
        return {"action": "none", "reason": "ordinary foreground", "severity": 0,
                "package": pkg, "class": klass}

    if kind == "process":
        try:
            cpu = float(payload.get("cpu") or 0)
        except (TypeError, ValueError):
            cpu = 0.0
        if klass in ("watch", "ad_risk") and cpu >= 30.0:
            return {"action": "force_stop", "reason": "watchlist/ad package cpu>=30%",
                    "severity": 3, "package": pkg, "class": klass, "cpu": cpu}
        return {"action": "observe", "reason": "process sample", "severity": 1,
                "package": pkg, "class": klass, "cpu": cpu}

    if kind in ("heartbeat", "boot", "permission"):
        return {"action": "none", "reason": kind, "severity": 0,
                "package": pkg, "class": klass}

    if kind == "action":
        return {"action": "record", "reason": "action receipt", "severity": 0,
                "package": pkg, "class": klass}

    return {"action": "none", "reason": "unknown kind", "severity": 0,
            "package": pkg, "class": klass}


def rules_snapshot(watchlist: List[str] | None = None) -> Dict[str, Any]:
    return {
        "version": RULES_VERSION,
        "protected_packages": sorted(PROTECTED_PACKAGES),
        "protected_prefixes": list(PROTECTED_PREFIXES),
        "ad_sdk_hints": list(AD_SDK_HINTS),
        "watchlist": list(watchlist or []),
        "auto_kill_allowed": False,
        "note": "手机侧默认只观察；auto_kill 必须由主人在本机配置里显式打开。",
    }
