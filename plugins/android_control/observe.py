# -*- coding: utf-8 -*-
"""Android 文本观察 + 视觉兜底。

观察优先级：
1) UI 树 / 前台应用 / 屏幕状态（文本）
2) 树为空、节点过少、或 bridge 标记 vision_suggested 时，截图 -> DeepSeek 视觉旁路
3) 视觉结果只作为补充文本，不替代树；两者冲突时以树为准并标注
"""
from __future__ import annotations

from typing import Optional

from . import bridge, vision


def _obs_payload(resp: dict) -> dict:
    if isinstance(resp.get("observation"), dict):
        return resp["observation"]
    if isinstance(resp.get("data"), dict):
        return resp["data"]
    return resp


def _format_tree(obs: dict) -> str:
    fg = obs.get("foreground") or {}
    screen = obs.get("screen") or {}
    lines = [
        "[ANDROID] mode=%s serial=%s" % (obs.get("mode") or "android", obs.get("serial") or "-"),
        "foreground=%s/%s" % (fg.get("package") or "unknown", fg.get("activity") or "unknown"),
        "screen=%sx%s rotation=%s locked=%s" % (
            screen.get("width") or "?", screen.get("height") or "?",
            screen.get("rotation") if screen.get("rotation") is not None else "?",
            screen.get("locked") if screen.get("locked") is not None else "?",
        ),
        "nodes=%s" % (obs.get("node_count") if obs.get("node_count") is not None else "?"),
    ]
    tree_text = (obs.get("tree_text") or "").strip()
    if tree_text:
        lines.append(tree_text[:6000])
    return "\n".join(lines)


def should_use_vision(obs: dict, mode: str) -> bool:
    if mode == "never":
        return False
    if mode == "always":
        return True
    node_count = obs.get("node_count")
    return bool(
        obs.get("vision_suggested")
        or not (obs.get("tree_text") or "").strip()
        or (isinstance(node_count, int) and node_count <= 0)
    )


async def observe(serial: Optional[str] = None, goal: Optional[str] = None,
                   use_vision: str = "auto") -> str:
    resp = await bridge.observe(serial=serial, include_screenshot=True)
    obs = _obs_payload(resp)
    text = _format_tree(obs)

    if not should_use_vision(obs, use_vision):
        return text

    path = obs.get("screenshot_path")
    if not path:
        shot = await bridge.screenshot(serial=serial)
        path = shot.get("path") or (shot.get("data") or {}).get("path")
    if not path:
        return text + "\n[VISION] 跳过：bridge 未返回截图路径"

    try:
        result = await vision.analyze_screenshot(path, goal=goal)
        text += "\n\n" + vision.format_analysis(result)
    except Exception as e:
        text += "\n[VISION] 跳过：%s: %s" % (type(e).__name__, e)
    return text


async def vision_probe(serial: Optional[str] = None, goal: Optional[str] = None) -> str:
    shot = await bridge.screenshot(serial=serial)
    path = shot.get("path") or (shot.get("data") or {}).get("path")
    if not path:
        raise vision.VisionError("SCREENSHOT_NOT_RETURNED", "bridge 未返回截图路径")
    result = await vision.analyze_screenshot(path, goal=goal)
    return vision.format_analysis(result)
