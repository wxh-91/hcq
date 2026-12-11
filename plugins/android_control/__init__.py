# -*- coding: utf-8 -*-
"""android_control —— Android 设备控制框架（只读观察 + 视觉兜底）。

当前阶段只注册 R0 只读工具：bridge 健康、设备列表、设备探测、观察、截图视觉。
写入类工具（tap/swipe/root_flash/pkg_disable）待 bridge 与确认状态机稳定后另模块接入。

视觉旁路定位：
- `android_observe` 在 UI 树为空/节点过少/bridge 标记 vision_suggested 时，自动截图并调用
  网页版 DeepSeek 视觉；结果只作为文本补充。
- `android_vision_probe` 用于动作后无法用树确认时，主动截图问“成功/失败/到哪一步”。
"""
from __future__ import annotations

import json
import os

from aup_core import AUPError, aup_tool

from . import bridge, observe, vision, root, packages

CATEGORY = "android"


def _raise_aup(e: Exception):
    code = getattr(e, "code", "ANDROID_ERROR")
    raise AUPError(code, str(e),
                   suggestion="检查 ANDROID_BRIDGE_URL、设备连接与截图路径；必要时先调用 android_bridge_health") from e


@aup_tool(
    name="android_bridge_health",
    description=(
        "[原子] Android bridge 健康检查：确认 Windows 侧 adb/fastboot 服务、设备授权与端口状态。"
        "任何 Android 工具报 BRIDGE_* 错误时先调它。"
    ),
    category=CATEGORY,
    is_danger=False,
    params_schema={"required": [], "properties": {}},
    suggestion_hint="bridge 未启动时检查 ANDROID_BRIDGE_URL 与 Windows 服务",
)
async def android_bridge_health() -> str:
    try:
        return json.dumps(await bridge.health(), ensure_ascii=False, indent=2)
    except Exception as e:
        _raise_aup(e)


@aup_tool(
    name="android_devices",
    description=(
        "[原子] 列出已连接的 Android 设备：serial、型号、Android 版本、授权状态。"
        "多设备时后续工具必须带 serial。"
    ),
    category=CATEGORY,
    is_danger=False,
    params_schema={"required": [], "properties": {}},
    suggestion_hint="无设备时检查 USB 调试授权与数据线",
)
async def android_devices() -> str:
    try:
        return json.dumps(await bridge.devices(), ensure_ascii=False, indent=2)
    except Exception as e:
        _raise_aup(e)


@aup_tool(
    name="android_probe",
    description=(
        "[原子·只读] 采集设备指纹：型号/codename/区域/ROM/build fingerprint/槽位/"
        "bootloader 解锁状态/分区。用于 root 可行性判断，不执行任何写入。"
    ),
    category=CATEGORY,
    is_danger=False,
    params_schema={
        "required": ["serial"],
        "properties": {"serial": {"type": "string", "description": "设备 serial"}},
    },
    suggestion_hint="设备未授权或 getprop 缺失时先检查 adb devices",
)
async def android_probe(serial: str) -> str:
    try:
        return json.dumps(await bridge.probe(serial), ensure_ascii=False, indent=2)
    except Exception as e:
        _raise_aup(e)


@aup_tool(
    name="android_root_feasibility",
    description=(
        "[原子·只读] Root 可行性分诊：读取设备指纹，判断 bootloader 状态，给出权限阶梯、"
        "候选路线、风险等级与下一步工具；不执行解锁/刷机。厂商等待期与区域限制必须再读"
        " android-root/references/vendor-matrix.md。"
    ),
    category=CATEGORY,
    is_danger=False,
    params_schema={
        "required": ["serial"],
        "properties": {
            "serial": {"type": "string", "description": "设备 serial"},
            "goal": {"type": "string", "description": "为什么 root：开发/去广告/备份/自动化/ownership"},
        },
    },
    suggestion_hint="状态未知时先补 fastboot getvar；不要在未知状态执行写入",
)
async def android_root_feasibility(serial: str, goal: str = None) -> str:
    try:
        probe = await bridge.probe(serial)
        device = probe.get("device") or {}
        result = root.assess(device, goal=goal)
        return json.dumps(result, ensure_ascii=False, indent=2)
    except Exception as e:
        _raise_aup(e)


@aup_tool(
    name="android_observe",
    description=(
        "[原子·只读] 获取当前手机状态：前台应用、屏幕、UI 树文本、可操作节点。"
        "use_vision=auto 时，若树为空/节点过少/界面无法用文本确认，会自动截图并调用"
        "网页版 DeepSeek 视觉，把结果作为补充文本。每次动作后都应调用本工具验证结果。"
    ),
    category=CATEGORY,
    is_danger=False,
    params_schema={
        "required": [],
        "properties": {
            "serial": {"type": "string", "description": "设备 serial；单设备可省略"},
            "goal": {"type": "string", "description": "可选：当前任务目标，用于视觉判断 success/failed/in_progress"},
            "use_vision": {"type": "string", "description": "auto / always / never，默认 auto"},
        },
    },
    suggestion_hint="树为空或结果不确定时用 android_vision_probe 主动看截图",
)
async def android_observe(serial: str = None, goal: str = None,
                          use_vision: str = "auto") -> str:
    if use_vision not in ("auto", "always", "never"):
        raise AUPError("INVALID_ARGUMENT", "use_vision 只能是 auto/always/never")
    try:
        return await observe.observe(serial=serial, goal=goal, use_vision=use_vision)
    except Exception as e:
        _raise_aup(e)


@aup_tool(
    name="android_vision",
    description=(
        "[原子·只读] 对本地截图做视觉解析：返回屏幕摘要、前台应用、关键文字、可操作项、"
        "阻塞项与 goal_status。图片会上传到网页版 DeepSeek；只在树不够用时调用，不替代文本观察。"
    ),
    category=CATEGORY,
    is_danger=False,
    params_schema={
        "required": ["image_path"],
        "properties": {
            "image_path": {"type": "string", "description": "本地截图绝对路径（PNG/JPG）"},
            "goal": {"type": "string", "description": "可选：要判断的任务目标"},
            "prompt": {"type": "string", "description": "可选：自定义视觉提示词"},
        },
    },
    suggestion_hint="截图不存在或通道未启用时说明原因",
)
async def android_vision(image_path: str, goal: str = None, prompt: str = None) -> str:
    try:
        result = await vision.analyze_screenshot(image_path, goal=goal, prompt=prompt)
        return vision.format_analysis(result)
    except Exception as e:
        _raise_aup(e)


@aup_tool(
    name="android_vision_probe",
    description=(
        "[原子·只读] 现场截图并做视觉判断：用于动作后 UI 树无法确认“成功/失败/到哪一步”，"
        "或界面是游戏/WebView/Flutter 等树盲区。返回结构化文字，不返回图片本身。"
    ),
    category=CATEGORY,
    is_danger=False,
    params_schema={
        "required": [],
        "properties": {
            "serial": {"type": "string", "description": "设备 serial；单设备可省略"},
            "goal": {"type": "string", "description": "要判断的任务目标，例如“USB 调试已打开”"},
        },
    },
    suggestion_hint="截图失败先检查 bridge 与设备授权",
)
async def android_vision_probe(serial: str = None, goal: str = None) -> str:
    try:
        return await observe.vision_probe(serial=serial, goal=goal)
    except Exception as e:
        _raise_aup(e)


def _register_tools():
    if os.getenv("ANDROID_CONTROL_NO_REGISTER") == "1":
        return
    try:
        from tool_center.registry_manager import register_tool
        for fn in (android_bridge_health, android_devices, android_probe,
                   android_root_feasibility,
                   android_observe, android_vision, android_vision_probe) + packages.TOOLS:
            try:
                register_tool(name=fn.__name__, func=fn, category=CATEGORY)
            except Exception as e:
                import logging
                logging.getLogger("plugins.android_control").warning(
                    "[android_control] 注册 %s 失败: %s", fn.__name__, type(e).__name__)
    except Exception:
        pass


_register_tools()
