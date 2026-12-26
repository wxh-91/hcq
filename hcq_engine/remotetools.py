# -*- coding: utf-8 -*-
"""Bridge to the legacy 78-tool surface, which runs in venv310 as a local service.

Engine (3.14) never imports admin.py: it fetches a manifest once and calls tools
over 127.0.0.1. A tool crash stays on the host side and comes back as an error
ToolMessage, which the model can see and recover from.
"""
import json
from typing import Any, Dict, List

import httpx

from . import config


class RemoteTool:
    """Duck-typed stand-in for a langchain BaseTool (name/description/ainvoke)."""

    def __init__(self, entry: Dict[str, Any], base_url: str, timeout: float):
        self.name = str(entry.get("name") or "")
        self.description = str(entry.get("description") or self.name)
        self.parameters = entry.get("parameters") or {"type": "object", "properties": {}}
        self.is_danger = bool(entry.get("is_danger"))
        self.need_confirm = bool(entry.get("need_confirm"))
        self.category = str(entry.get("category") or "")
        self._base = base_url.rstrip("/")
        self._timeout = timeout

    # langchain 的 bind_tools 接受 OpenAI 工具字典，这里直接给出同形状定义
    def openai_def(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    async def ainvoke(self, args: Any) -> str:
        from . import identity

        payload = {"name": self.name, "args": args if isinstance(args, dict) else {}}
        payload.update(identity.payload_fields())
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(self._base + "/call", json=payload)
            data = resp.json()
        if not data.get("ok"):
            return "工具执行失败：%s" % (data.get("error") or resp.status_code)
        return str(data.get("content") or "")

    def __repr__(self) -> str:
        return "<RemoteTool %s>" % self.name


async def fetch_manifest(timeout: float | None = None) -> List[Dict[str, Any]]:
    base = str(config.get("ENGINE_TOOL_HOST", "")).rstrip("/")
    if not base:
        return []
    limit = float(timeout if timeout is not None else config.get("ENGINE_TOOL_TIMEOUT", 60))
    async with httpx.AsyncClient(timeout=limit) as client:
        resp = await client.get(base + "/tools")
        resp.raise_for_status()
        data = resp.json()
    return list(data.get("tools") or [])


async def build_remote_tools() -> List[RemoteTool]:
    base = str(config.get("ENGINE_TOOL_HOST", "")).rstrip("/")
    if not base:
        return []
    try:
        entries = await fetch_manifest()
    except Exception:
        # 宿主没起时降级为原生工具，绝不因此让整轮对话失败
        return []
    timeout = float(config.get("ENGINE_TOOL_TIMEOUT", 60))
    tools = []
    for entry in entries:
        if not entry.get("name"):
            continue
        tools.append(RemoteTool(entry, base, timeout))
    return tools
