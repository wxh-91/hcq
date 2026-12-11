# -*- coding: utf-8 -*-
"""notify_bridge —— 本地通知出口（2026-11-28 起只落本地 outbox）。

设计目的：
    「定时任务 / 提醒 / 工具心跳 / 防御巡检报警」统一留痕。
    所有通知统一写入本地 outbox（JSONL，按天分文件），默认
    /mnt/d/dsh-custom/_notify/YYYY-MM-DD.jsonl；Windows 侧 DSH、PowerShell、
    文本编辑器都能直接读。任何异常都被吞掉并记日志：通知失败不允许拖垮调度器或巡检流程。

对外接口：
    outbox_path(day=None) -> str
    async notify(text, title="通知", level="info") -> dict
    notify_sync(text, title="通知", level="info") -> dict
    read_recent(limit=20) -> list[dict]
"""
from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime

logger = logging.getLogger("notify_bridge")

OUTBOX_DIR = os.getenv("NOTIFY_OUTBOX_DIR", "/mnt/d/dsh-custom/_notify")


def outbox_path(day: str | None = None) -> str:
    day = day or datetime.now().strftime("%Y-%m-%d")
    return os.path.join(OUTBOX_DIR, day + ".jsonl")


def _write_local(text: str, title: str, level: str, extra: dict | None) -> str:
    try:
        os.makedirs(OUTBOX_DIR, exist_ok=True)
        rec = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "title": title,
            "level": level,
            "text": text,
        }
        if extra:
            rec.update(extra)
        path = outbox_path()
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return path
    except Exception as e:
        logger.error("[notify] 本地落盘失败: %s", e)
        return ""


async def notify(text: str, title: str = "通知", level: str = "info") -> dict:
    """统一通知入口：只写本地 outbox，永不抛异常。"""
    text = "" if text is None else str(text)
    path = _write_local(text, title, level, None)
    delivered = ["local"] if path else []
    logger.info("[notify] title=%s level=%s channels=%s path=%s", title, level, delivered, path)
    return {"delivered": delivered, "path": path}


def notify_sync(text: str, title: str = "通知", level: str = "info") -> dict:
    """同步版（给非 async 调用方用）：只写本地 outbox。"""
    path = _write_local(text, title, level, None)
    delivered = ["local"] if path else []
    return {"delivered": delivered, "path": path}


def read_recent(limit: int = 20) -> list:
    """读取最近的通知（供 DSH / PowerShell 侧巡检用）。"""
    try:
        path = outbox_path()
        if not os.path.isfile(path):
            return []
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
        return [json.loads(x) for x in lines[-limit:] if x.strip()]
    except Exception as e:
        logger.warning("[notify] 读取 outbox 失败: %s", e)
        return []


if __name__ == "__main__":
    # 自检：python3 plugins/core_utils/notify_bridge.py "测试文本"
    msg = " ".join(sys.argv[1:]) or "notify_bridge 自检"
    print(json.dumps(notify_sync(msg, title="自检"), ensure_ascii=False))
