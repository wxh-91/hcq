# -*- coding: utf-8 -*-
"""示例插件：提供时间服务，并注册一个 now 工具。时区可由配置文件热改。"""
from datetime import datetime
from zoneinfo import ZoneInfo

from miaoli_plugin import BasePlugin

DEFAULT_TZ = "Asia/Shanghai"


class ClockPlugin(BasePlugin):

    def now(self, tz: str = "") -> str:
        zone = ZoneInfo(tz or self.default_tz)
        return datetime.now(zone).strftime("%Y-%m-%d %H:%M:%S %A %Z")

    async def onload(self) -> None:
        settings = (self.config or {}).get("settings") or {}
        self.default_tz = str(settings.get("default_tz") or DEFAULT_TZ)

        # 先把服务挂出去，依赖它的插件才能 require 到
        self.context.provide("clock", self)

        api = self.context.require("host", check=False)

        def handler(args):
            return self.now(str((args or {}).get("tz") or ""))

        api.add_tool(
            name="now",
            handler=handler,
            description="查询本机当前时间，参数 tz 为 IANA 时区，默认取插件配置 default_tz",
            parameters={
                "type": "object",
                "properties": {
                    "tz": {"type": "string", "description": "IANA 时区，如 Asia/Shanghai"}
                },
            },
        )

    async def unload(self) -> None:
        return None
