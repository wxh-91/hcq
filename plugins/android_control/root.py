# -*- coding: utf-8 -*-
"""Root 可行性预判（只读，不执行解锁/刷机）。

只做“权限阶梯 + 路线候选 + 下一步该读哪份矩阵”的分诊；
厂商的等待期、深测工具、区域限制等细节以 Skill 的 vendor-matrix.md 为准，不在代码里复制。
"""
from __future__ import annotations

import hashlib
from typing import Optional


def _vendor(device: dict) -> str:
    text = " ".join(str(device.get(k) or "") for k in
                    ("manufacturer", "brand", "model", "codename")).lower()
    if any(x in text for x in ("xiaomi", "redmi", "poco", "mi ")):
        return "xiaomi"
    if any(x in text for x in ("oppo", "oneplus", "realme")):
        return "oppo"
    if any(x in text for x in ("vivo", "iqoo")):
        return "vivo"
    return "other"


def _locked(device: dict) -> Optional[bool]:
    flash = str(device.get("bootloader") or "").lower()
    vbmeta = str(device.get("vbmeta_state") or "").lower()
    verified = str(device.get("verified_boot_state") or "").lower()
    if flash in ("1", "true", "locked"):
        return True
    if flash in ("0", "false", "unlocked"):
        return False
    if vbmeta in ("locked", "green"):
        return True
    if vbmeta in ("unlocked", "orange"):
        return False
    if verified == "green":
        return True
    return None


def _device_key(device: dict) -> str:
    raw = "|".join(str(device.get(k) or "") for k in
                    ("brand", "codename", "android", "build_fingerprint", "slot"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _goal_ladder(goal: Optional[str]) -> tuple:
    g = (goal or "").lower()
    if any(x in g for x in ("广告", "组件", "精简", "禁用", "debloat")):
        return "L2", "先用 Shizuku/ADB 做用户级禁用；系统级组件再评估 root"
    if any(x in g for x in ("开发", "调试", "adb", "测试")):
        return "L1", "ADB 调试通常足够，不必 root"
    if any(x in g for x in ("备份", "刷机", "rom", "美化", "模块")):
        return "L4", "需要解锁 + 永久 root 或自定义 ROM"
    if any(x in g for x in ("自动化", "脚本", "点击")):
        return "L2", "先 Shizuku/ADB；需要注入系统级事件再上临时 root"
    return "L3", "先临时 root 验证收益，再决定是否永久"


def assess(device: dict, goal: Optional[str] = None) -> dict:
    vendor = _vendor(device)
    locked = _locked(device)
    base_ladder, why = _goal_ladder(goal)
    routes = []

    if locked is True:
        routes.append({
            "id": "official_unlock",
            "name": "官方解锁 bootloader",
            "requires": ["官方解锁工具/账号", "设备端确认", "清数据"],
            "risk": "R3",
            "reversible": False,
            "next": "root_unlock（未实现，需人工确认）",
            "note": "解锁政策、等待期、区域限制查 vendor-matrix",
        })
        routes.append({
            "id": "shizuku_no_unlock",
            "name": "不解锁：Shizuku/ADB 用户级控制",
            "requires": ["USB 调试", "Shizuku 授权"],
            "risk": "R1",
            "reversible": True,
            "next": "pkg_disable（未实现）",
            "note": "适合去广告/禁用户级组件，不碰系统分区",
        })
    elif locked is False:
        routes.append({
            "id": "magisk_patch",
            "name": "Magisk 补丁 boot/init_boot",
            "requires": ["原厂固件", "boot 备份", "fastboot"],
            "risk": "R3",
            "reversible": True,
            "next": "root_patch → root_flash（未实现）",
            "note": "先确认 A/B 槽位与 init_boot 是否存在",
        })
        routes.append({
            "id": "kernelsu_apatch",
            "name": "KernelSU/APatch 路线",
            "requires": ["内核/镜像匹配", "GKI 信息"],
            "risk": "R3",
            "reversible": True,
            "next": "root_patch（未实现）",
            "note": "按 codename/ROM 查兼容性，不跨机型套包",
        })
    else:
        routes.append({
            "id": "probe_unknown",
            "name": "解锁状态未知，先补只读探测",
            "requires": ["fastboot getvar", "ro.boot 属性"],
            "risk": "R0",
            "reversible": True,
            "next": "android_probe / fastboot_getvar（后者未实现）",
            "note": "不要在状态未知时执行任何写入",
        })

    return {
        "ok": True,
        "readonly": True,
        "vendor": vendor,
        "device_key": _device_key(device),
        "bootloader_locked": locked,
        "suggested_ladder": base_ladder,
        "why": why,
        "routes": routes,
        "vendor_matrix": "android-root/references/vendor-matrix.md",
        "permission_ladder": "android-root/references/permission-ladder.md",
        "disclaimer": "这是分诊建议，不是执行授权；解锁/刷机前必须访谈、备份、typed confirmation",
    }
