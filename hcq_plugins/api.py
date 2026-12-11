# -*- coding: utf-8 -*-
"""Host-owned plugin API.

Plugins never build a loader. The host process owns one PluginHost, exposes this
API through the shared service named "host", and plugins register capabilities
here during onload.
"""
from inspect import isawaitable
from typing import Any, Callable, Dict, List, Optional, Tuple


class PluginTool:
    """A tool contributed by a plugin; duck-typed like a langchain tool."""

    category = "plugin"
    is_danger = False
    need_confirm = False
    from_plugin = True

    def __init__(self, name: str, description: str, parameters: Optional[dict],
                 handler: Callable[[dict], Any], owner: str):
        self.name = name
        self.description = description or name
        self.parameters = parameters or {"type": "object", "properties": {}}
        self.handler = handler
        self.owner = owner

    def openai_def(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    async def ainvoke(self, args: Any) -> str:
        payload = args if isinstance(args, dict) else {}
        try:
            out = self.handler(payload)
            if isawaitable(out):
                out = await out
        except Exception as exc:  # noqa: BLE001
            return "插件工具执行失败: %s" % exc
        return "" if out is None else str(out)


class HostAPI:
    """Capabilities the host lends to plugins: tools, event hooks, logs."""

    def __init__(self) -> None:
        self._tools: Dict[str, PluginTool] = {}
        self._hooks: Dict[str, List[Tuple[int, Callable, str]]] = {}
        self._owner: str = ""

    # ---- ownership bookkeeping -------------------------------------------
    def begin(self, owner: str) -> None:
        self._owner = owner

    def end(self) -> None:
        self._owner = ""

    # ---- tools ------------------------------------------------------------
    def add_tool(self, name: str, handler: Callable[[dict], Any],
                 description: str = "", parameters: Optional[dict] = None,
                 owner: str = "") -> PluginTool:
        who = owner or self._owner or "unknown"
        if name in self._tools:
            raise ValueError("插件工具重名: %s（已被 %s 注册）" % (name, self._tools[name].owner))
        tool = PluginTool(name, description, parameters, handler, who)
        self._tools[name] = tool
        return tool

    def drop_tool(self, name: str) -> None:
        self._tools.pop(name, None)

    # ---- event hooks -------------------------------------------------------
    def on_event(self, event: str, handler: Callable[..., Any],
                 priority: int = 0, owner: str = "") -> None:
        """挂一个事件钩子。数值越大越先执行；返回值应是 state 增量 dict 或 None。"""
        who = owner or self._owner or "unknown"
        self._hooks.setdefault(event, []).append((int(priority), handler, who))

    def event_handlers(self, event: str) -> List[Tuple[int, Callable]]:
        rows = sorted(self._hooks.get(event, []), key=lambda item: -item[0])
        return [(priority, handler) for priority, handler, _ in rows]

    def events(self) -> Dict[str, int]:
        return {event: len(rows) for event, rows in self._hooks.items() if rows}

    # ---- bulk cleanup ------------------------------------------------------
    def drop_owner(self, owner: str) -> List[str]:
        names = [name for name, tool in self._tools.items() if tool.owner == owner]
        for name in names:
            self._tools.pop(name, None)
        for event, rows in list(self._hooks.items()):
            kept = [row for row in rows if row[2] != owner]
            if kept:
                self._hooks[event] = kept
            else:
                self._hooks.pop(event, None)
        return names

    def purge(self) -> None:
        self._tools.clear()
        self._hooks.clear()

    def tools(self) -> List[PluginTool]:
        return sorted(self._tools.values(), key=lambda tool: tool.name)

    def names(self) -> List[str]:
        return sorted(self._tools)
