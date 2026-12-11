# -*- coding: utf-8 -*-
"""Package policy: critical protection + vendor bloat candidates.

目标：在不 root 的前提下，把可禁用的厂商广告/遥测/商店类包与系统关键包分开。
策略宁可漏判（unknown），不可误杀（protected）。
"""
from __future__ import annotations

import re
from typing import Optional

# 策略版本：规则变更时必须同步修改，否则旧的 confirmation_id 仍会被接受。
POLICY_VERSION = "debloat-2026-11-29.3"

PROTECTED_EXACT = {
    "android",
    "com.android.systemui",
    "com.android.settings",
    "com.android.shell",
    "com.android.packageinstaller",
    "com.google.android.packageinstaller",
    "com.android.permissioncontroller",
    "com.google.android.permissioncontroller",
    "com.android.phone",
    "com.android.mms",
    "com.android.dialer",
    "com.android.incallui",
    "com.android.bluetooth",
    "com.android.nfc",
    "com.android.se",
    "com.android.keychain",
    "com.android.certinstaller",
    "com.android.emergency",
    "com.android.vpndialogs",
    "com.android.captiveportallogin",
    "com.android.launcher3",
    "com.android.inputmethod.latin",
    "com.android.documentsui",
    "com.android.externalstorage",
    "com.android.webview",
    "com.google.android.webview",
    "com.google.android.gms",
    "com.google.android.gsf",
    "com.miui.securitycenter",
    "com.miui.powerkeeper",
    "com.miui.hybrid",
    "com.miui.voicetrigger",
    "com.vivo.permissionmanager",
}

PROTECTED_PREFIXES = (
    "com.android.providers.",
    "com.android.telephony",
    "com.android.ims",
    "com.google.android.gms",
    "com.google.android.gsf",
    "com.google.android.packageinstaller",
    "com.google.android.permissioncontroller",
    "com.miui.security",
    "com.miui.powerkeeper",
    "com.oplus.security",
    "com.coloros.security",
    "com.vivo.security",
    "com.vivo.permissionmanager",
)

PROTECTED_PERMISSIONS = {
    "android.permission.BIND_DEVICE_ADMIN",
    "android.permission.BIND_ACCESSIBILITY_SERVICE",
    "android.permission.BIND_INPUT_METHOD",
    "android.permission.BIND_NOTIFICATION_LISTENER_SERVICE",
    "android.permission.BIND_VPN_SERVICE",
    "android.permission.BIND_CARRIER_SERVICES",
    "android.permission.BIND_TELECOM_CONNECTION_SERVICE",
}

# 只收“厂商变现/遥测/内容入口”这类，不把工具类（计算器/相册/时钟）默认当垃圾。
CANDIDATE_PATTERNS = [
    (r"^com\.miui\.msa$", "小米 MSA 广告 SDK"),
    (r"^com\.miui\.analytics$", "小米分析/遥测"),
    (r"^com\.xiaomi\.security\.onetrack$", "小米安全埋点/遥测"),
    (r"^com\.xiaomi\.metoknlp$", "系统 NLP/埋点遥测"),
    (r"^com\.xiaomi\.ugd$", "用户增长/推荐数据"),
    (r"^com\.xiaomi\.aireco$", "小爱建议/推荐内容"),
    (r"^com\.xiaomi\.ab$", "A/B 实验/售后支持"),
    (r"^com\.xiaomi\.barrage$", "弹幕通知/内容入口"),
    (r"^com\.miui\.daemon$", "系统质量/诊断服务"),
    (r"^com\.mobiletools\.systemhelper$", "后台监管/系统助手"),
    (r"^com\.miui\.miservice$", "服务与反馈"),
    (r"^com\.miui\.bugreport$", "用户反馈/日志上报"),
    (r"^com\.miui\.systemAdSolution$", "小米系统广告服务"),
    (r"^com\.miui\.personalassistant$", "智能助理/负一屏内容"),
    (r"^com\.xiaomi\.migameservice$", "小米游戏服务"),
    (r"^com\.miui\.ad", "小米广告组件"),
    (r"^com\.xiaomi\.mipicks$", "小米应用商店"),
    (r"^com\.xiaomi\.gamecenter", "小米游戏中心"),
    (r"^com\.miui\.video$", "小米视频"),
    (r"^com\.miui\.player$", "小米音乐"),
    (r"^com\.miui\.news$", "小米资讯"),
    (r"^com\.miui\.browser$", "小米浏览器"),
    (r"^com\.miui\.weather2$", "小米天气"),
    (r"^com\.miui\.mishop$", "小米商城"),
    (r"^com\.oppo\.ads", "OPPO 广告"),
    (r"^com\.coloros\.ads", "ColorOS 广告"),
    (r"^com\.oplus\.ads", "OPPO/OnePlus 广告"),
    (r"^com\.heytap\.browser$", "HeyTap 浏览器"),
    (r"^com\.heytap\.market$", "HeyTap 应用商店"),
    (r"^com\.heytap\.themestore$", "HeyTap 主题商店"),
    (r"^com\.coloros\.gamespace", "ColorOS 游戏空间"),
    (r"^com\.oppo\.gamecenter", "OPPO 游戏中心"),
    (r"^com\.heytap\.news", "HeyTap 资讯"),
    (r"^com\.vivo\.ads", "vivo 广告"),
    (r"^com\.vivo\.appstore$", "vivo 应用商店"),
    (r"^com\.vivo\.browser$", "vivo 浏览器"),
    (r"^com\.vivo\.game", "vivo 游戏中心"),
    (r"^com\.vivo\.news", "vivo 资讯"),
    (r"^com\.vivo\.video", "vivo 视频"),
    (r"^com\.vivo\.weather", "vivo 天气"),
    (r"^com\.vivo\.themestore", "vivo 主题商店"),
]

USER_CHOICE_PATTERNS = [
    (r"^com\.android\.vending$", "Play 商店：禁用后无法更新/安装付费应用"),
    (r"^com\.android\.chrome$", "Chrome：可能是默认浏览器"),
    (r"^com\.google\.android\.youtube$", "YouTube：用户应用"),
    (r"^com\.google\.android\.apps\.photos$", "Google 相册：可能存照片"),
    (r"^com\.miui\.cloudservice$", "小米云服务：备份/查找设备依赖"),
    (r"^com\.miui\.backup$", "小米备份"),
    (r"^com\.miui\.gallery$", "小米相册：可能含本地照片"),
    (r"^com\.miui\.contentcatcher$", "长按识屏/内容抓取，可选"),
    (r"^com\.miui\.contentextension$", "内容扩展/传送门，可选"),
    (r"^com\.miui\.thirdappassistant$", "第三方应用助手，可选"),
    (r"^com\.miui\.touchassistant$", "触控助手/悬浮球，可选"),
    (r"^com\.miui\.voiceassist$", "小爱同学，可选"),
    (r"^com\.xiaomi\.market$", "小米应用商店：系统更新通道"),
]

_CANDIDATE = [(re.compile(p), r) for p, r in CANDIDATE_PATTERNS]
_USER = [(re.compile(p), r) for p, r in USER_CHOICE_PATTERNS]


def _protected_reason(pkg: str) -> Optional[str]:
    if pkg in PROTECTED_EXACT:
        return "关键系统/安全/通信包"
    for prefix in PROTECTED_PREFIXES:
        if pkg.startswith(prefix):
            return "关键系统/安全/通信包（前缀 %s）" % prefix
    return None


def classify(pkg: str, evidence: Optional[dict] = None) -> dict:
    pkg = (pkg or "").strip()
    reasons = []
    category = "unknown"
    risk = "R2"
    allowed = False

    protected = _protected_reason(pkg)
    if protected:
        category, risk, reasons = "protected", "R3", [protected]
    else:
        perms = set((evidence or {}).get("granted_permissions") or [])
        hit = sorted(perms & PROTECTED_PERMISSIONS)
        if hit:
            category, risk = "protected", "R3"
            reasons = ["持有敏感绑定权限：%s" % ", ".join(hit)]
        else:
            for pat, reason in _CANDIDATE:
                if pat.search(pkg):
                    category, risk, reasons, allowed = "candidate", "R1", [reason], True
                    break
            if category == "unknown":
                for pat, reason in _USER:
                    if pat.search(pkg):
                        category, risk, reasons, allowed = "user_choice", "R1", [reason], False
                        break

    if not reasons:
        reasons = ["未命中白名单/黑名单，需看证据与用户用途"]

    return {
        "package": pkg,
        "category": category,
        "risk_level": risk,
        "disable_allowed": allowed,
        "reasons": reasons,
        "policy_note": (
            "disable-user 只是用户级禁用，重启后仍生效，可用 enable 恢复；"
            "uninstall-user 更激进，保留 APK 但当前用户不可见"
            if allowed else "不要直接禁用，先确认依赖与用户用途"
        ),
    }
