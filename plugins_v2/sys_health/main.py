# -*- coding: utf-8 -*-
"""示例插件：依赖 clock 服务，演示 mpm 依赖顺序、跨插件取服务与事件钩子。"""
from miaoli_plugin import BasePlugin


class SysHealthPlugin(BasePlugin):

    async def onload(self) -> None:
        api = self.context.require("host", check=False)
        self.context.require("clock", check=False)

        def handler(args):
            try:
                with open("/proc/uptime", encoding="utf-8") as fh:
                    hours = float(fh.read().split()[0]) / 3600
            except Exception:
                hours = -1
            clock = self.context.require("clock", check=False)
            return "本机已运行 %.1f 小时；当前时间 %s" % (hours, clock.now())

        api.add_tool(
            name="uptime_report",
            handler=handler,
            description="报告本机运行时长，并带上当前时间（来自 clock 服务）",
            parameters={"type": "object", "properties": {}},
        )

        # 事件钩子：每轮开始往系统提示词里加一段，证明插件能改变上下文而不只是加工具
        async def hook(state, context):
            return {"prompts": {"plugin_sys_health": (
                "（插件 sys_health 已加载：运行时长来自 /proc/uptime，时间为宿主机本地时间）", 900)}}

        api.on_event("on_turn_start", hook, priority=0)

    async def unload(self) -> None:
        return None
