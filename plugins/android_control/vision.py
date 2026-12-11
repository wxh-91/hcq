# -*- coding: utf-8 -*-
"""截图视觉旁路：把手机截图送进网页版 DeepSeek，回传结构化文字。

定位：只在 UI 树缺失、界面无法用文本确认、动作后验失败时使用；
不替代常规文本观察，不作为主对话模型的多模态入口。
"""
from __future__ import annotations

import json
import os
from typing import Optional


class VisionError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


async def analyze_screenshot(image_path: str, goal: Optional[str] = None,
                             prompt: Optional[str] = None,
                             timeout_seconds: float = None) -> dict:
    if not image_path or not os.path.isfile(image_path):
        raise VisionError("SCREENSHOT_NOT_FOUND", "截图不存在：%s" % image_path)
    try:
        import deepseek_web_integration as dv
    except Exception as e:
        raise VisionError("VISION_IMPORT_FAILED", "无法加载 DeepSeek 网页通道：%s" % e) from e
    if not dv.is_enabled():
        raise VisionError("VISION_DISABLED", "web_deepseek 通道未启用（models.json）")
    return await dv.ask_web_deepseek_vision(
        image_path=image_path,
        goal=goal,
        prompt=prompt,
        user_id="android_vision",
        timeout_seconds=timeout_seconds,
    )


def format_analysis(result: dict) -> str:
    """把 vision 结果压缩成模型可读的短文本；保留原始 JSON 以便追溯。"""
    if not result or not result.get("ok"):
        return "[VISION] 失败：%s" % json.dumps(result or {}, ensure_ascii=False)[:300]
    parsed = result.get("parsed") or {}
    if parsed.get("_parse_error"):
        return "[VISION] 模型未返回 JSON，原文：\n%s" % (result.get("raw") or "")[:1200]

    lines = ["[VISION] %s" % (parsed.get("screen_summary") or "unknown")]
    lines.append("app=%s state=%s goal=%s confidence=%s" % (
        parsed.get("app") or "unknown",
        parsed.get("screen_state") or "unknown",
        parsed.get("goal_status") or "unknown",
        parsed.get("confidence"),
    ))
    keys = parsed.get("key_texts") or []
    if keys:
        lines.append("关键文字：%s" % " | ".join(str(x) for x in keys[:20]))
    acts = parsed.get("actionable") or []
    if acts:
        labels = [str(a.get("label")) for a in acts[:15] if a.get("label")]
        lines.append("可操作：%s" % " | ".join(labels))
    blocking = parsed.get("blocking") or []
    if blocking:
        lines.append("阻塞：%s" % " | ".join(str(x) for x in blocking[:10]))
    lines.append("原始：%s" % json.dumps(parsed, ensure_ascii=False)[:800])
    return "\n".join(lines)
