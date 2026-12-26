# -*- coding: utf-8 -*-
"""qq_chat_export —— HCQ 的 QQ 聊天记录导出（AUP 入口）。

用户不需要记固定指令：在 HCQ Core 里说“抓取 QQ 好友咔情今年 12 月 1 日到
12 月 11 日的聊天记录”，模型识别意图后把原话交给本工具；本工具解析好友、
日期范围；只支持私聊。再按定稿格式生成纯文本并登记为可下载附件。
"""
from __future__ import annotations

from aup_core import AUPError, aup_tool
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


@aup_tool(
    name="export_qq_chat",
    description=_DESCRIPTION,
    category="info_retrieval",
    is_danger=False,
    params_schema={
        "required": ["request"],
        "properties": {
            "request": {
                "type": "string",
                "description": "用户原话，例如“抓取QQ好友咔情今年12月1日到12月11日的聊天记录”",
            },
            "friend": {"type": "string", "description": "好友名；可省略，省略时从 request 解析或沿用上次"},
            "start_date": {"type": "string", "description": "可选，YYYY-MM-DD；一般不要填，让 request 解析"},
            "end_date": {"type": "string", "description": "可选，YYYY-MM-DD；一般不要填"},
        },
    },
    suggestion_hint="先确认 QQ 聊天记录面板已启动、密钥已提取；日期缺失时先追问用户。",
)
async def export_qq_chat(request: str, friend: str = "", start_date: str = "",
                         end_date: str = "") -> str:
    raw = (request or "").strip()
    if not raw and (friend or start_date or end_date):
        raw = " ".join(part for part in (friend, start_date, end_date) if part)
    try:
        return export_chat(
            request=raw,
            friend=friend or "",
            start_date=start_date or "",
            end_date=end_date or "",
            include_groups=False,
        )
    except AUPError:
        raise
    except Exception as exc:
        raise AUPError(
            "QQ_EXPORT_FAILED",
            "QQ 聊天记录导出失败：%s" % exc,
            suggestion="确认 QQ 聊天记录面板在线，且好友名和日期范围说清楚了。",
        ) from exc


def _register_tools() -> None:
    try:
        from tool_center.registry_manager import register_tool

        try:
            register_tool(name="export_qq_chat", func=export_qq_chat, category="info_retrieval")
        except Exception:
            pass
    except Exception:
        pass


_register_tools()
