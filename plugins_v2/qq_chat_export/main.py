# -*- coding: utf-8 -*-
"""qq_chat_export（插件 v2）—— HCQ 图引擎侧的同一个导出能力。"""
from __future__ import annotations

import json

from miaoli_plugin import BasePlugin

from plugins.core_utils.qq_chat_export import export_chat

_DESCRIPTION = (
    "自然语言导出 QQ 聊天记录（默认私聊，输出定稿纯文本）。"
    "当用户说“抓取/导出/提取/拉取/下载 QQ 好友某某的聊天记录”，"
    "或说“今年12月1日到12月11日”“最近一周”“上个月”时调用。"
    "优先把用户原话放进 request，不要自己改写日期；本工具会解析好友名（带不带引号都行）、"
    "今年/去年/本月/上个月、起止日期；只支持私聊，群聊请求直接拒绝。"
    "好友名本轮省略时可沿用上下文，本工具也会记住上次目标；日期缺失时不要猜，先追问用户要哪段时间。"
    "输出格式固定为 #N 角色: 内容；"
    "默认本人角色是“傑”、对方角色是好友名（例如“傑和张三”）；"
    "只有用户明确说“傑的称呼是男方，对方是女方”或“我是男方，对方是女方”时，才改用男方/女方。"
    "引用写作 →#原消息号，不重复原文。"
)


class QQChatExportPlugin(BasePlugin):

    async def onload(self) -> None:
        settings = (self.config or {}).get("settings") or {}
        self.context.provide("qq_chat_export", self)
        api = self.context.require("host", check=False)

        async def handler(args):
            args = args or {}
            raw = str(args.get("request") or "").strip()
            friend = str(args.get("friend") or "").strip()
            start_date = str(args.get("start_date") or "").strip()
            end_date = str(args.get("end_date") or "").strip()
            if not raw and (friend or start_date or end_date):
                raw = " ".join(part for part in (friend, start_date, end_date) if part)
            return export_chat(
                request=raw,
                friend=friend,
                start_date=start_date,
                end_date=end_date,
                include_groups=False,
                settings=settings,
            )

        api.add_tool(
            name="export_qq_chat",
            handler=handler,
            description=_DESCRIPTION,
            parameters={
                "type": "object",
                "properties": {
                    "request": {
                        "type": "string",
                        "description": "用户原话，例如“抓取QQ好友咔情今年12月1日到12月11日的聊天记录”",
                    },
                    "friend": {"type": "string", "description": "好友名；可省略，省略时从 request 解析或沿用上次"},
                    "start_date": {"type": "string", "description": "可选，YYYY-MM-DD；一般不要填"},
                    "end_date": {"type": "string", "description": "可选，YYYY-MM-DD；一般不要填"},
                },
            },
        )

    async def unload(self) -> None:
        return None
