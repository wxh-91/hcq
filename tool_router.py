# -*- coding: utf-8 -*-
"""Main-chat tool routing.

The full registry is large (~79 tools / ~7k schema tokens).  Normal chat only
needs a small core; task-specific tools are added by deterministic keywords.
No model call and no extra round-trip happen here.
"""
from __future__ import annotations

from typing import Iterable, List, Set

CORE_TOOLS: Set[str] = {
    "read_file", "write_file", "execute_shell", "system_status",
    "list_admin", "add_admin", "del_admin",
    "deliver_file", "deliver_image",
    "web_search", "lc_web_search", "search_and_read", "read_webpage",
    "recall_conversation", "query_knowledge",
    "agent_manager", "get_xmkj",
    "http_request", "auth_http_request", "auth_playwright_fetch",
}

TOOL_GROUPS: dict[str, Set[str]] = {
    "search": {
        "web_search", "lc_web_search", "search_and_read", "read_webpage",
        "ask_cend_ai",
    },
    "web": {
        "interactive_browser", "read_webpage",
        "browser_mcp_navigate", "browser_mcp_snapshot", "browser_mcp_click",
        "browser_mcp_type", "browser_mcp_find", "browser_mcp_screenshot",
        "browser_mcp_tabs", "browser_mcp_close",
    },
    "download": {
        "download_file", "download_m3u8", "download_task_status",
        "download_audio_mp3", "crawl_video_link", "crawl_custom_by_id",
        "download_video_by_url",
    },
    "code": {
        "read_file", "write_file", "replace_line", "insert_line", "delete_line",
        "execute_shell", "run_bash_script", "aup_execute_shell",
        "system_status", "json_query", "regex_extract", "text_diff",
    },
    "file": {
        "read_file", "lc_file_extract", "lc_pdf_extract", "summarize_large_file",
        "json_query", "regex_extract", "text_diff",
    },
    "draw": {"draw_geometric_shapes", "draw_math_functions", "render_python_code"},
    "schedule": {"schedule_task", "list_scheduled_tasks", "cancel_scheduled_task"},
    "shopping": {"gui_shopping_assistant"},
    "admin": {"add_admin", "del_admin", "list_admin",
              "get_group_chat_status", "set_group_chat_enabled"},
    "windows": {"win_shell", "win_ui_automation"},
    "qq": {"export_qq_chat"},
    "security": {"web_security_audit"},
    "media": {"clean_media"},
    "proposal": {"submit_system_proposal"},
    "checkin": {"checkin"},
    "network": {"ping_host"},
    "backup": {"backup_project"},
}

GROUP_KEYWORDS: dict[str, tuple[str, ...]] = {
    "search": ("搜索", "搜一下", "搜搜", "查询", "最新", "新闻", "价格", "多少钱",
               "对比", "评测", "资料", "天气", "官网", "网页", "链接"),
    "web": ("浏览器", "打开网页", "访问网页", "点击", "截图", "页面", "网站", "browser"),
    "download": ("下载", "视频", "音频", "mp3", "m3u8", "爬取", "短剧", "影视", "b站", "bilibili"),
    "code": ("代码", "脚本", "修改", "修复", "修", "实现", "开发", "重构", "命令",
             "shell", "bash", "报错", "bug", "函数"),
    "file": ("文件", "pdf", "docx", "xlsx", "表格", "文档", "日志", "csv", "json", "读取", "摘要"),
    "draw": ("画", "绘图", "绘制", "函数图", "几何图", "海报", "插画"),
    "schedule": ("定时", "每天", "每周", "每月", "提醒", "日程", "cron"),
    "shopping": ("购物", "买", "下单", "支付", "付款", "京东", "淘宝", "拼多多",
                 "购物车", "商品", "订单", "退款", "收货"),
    "admin": ("管理员", "群聊", "权限"),
    "windows": ("windows", "电脑", "桌面", "软件", "进程", "注册表", "powershell", "cmd"),
    "qq": ("qq", "聊天记录", "导出聊天"),
    "security": ("安全", "漏洞", "渗透", "巡检", "泄露", "xss", "sqli"),
    "media": ("清理", "媒体", "mp4", "mp3"),
    "proposal": ("提案", "配置修改", "白名单", "放权"),
    "checkin": ("签到",),
    "network": ("ping", "主机", "网络连通"),
    "backup": ("备份", "归档"),
}

_ANDROID_WORDS = ("安卓", "android", "手机", "adb", "fastboot", "root", "刷机", "apk", "包名", "设备")
_ALL_WORDS = ("所有工具", "全部工具", "任意工具", "完整工具")


def _hit(text: str, words: Iterable[str]) -> bool:
    low = (text or "").lower()
    return any(str(w).lower() in low for w in words)


def _ordered(names: Iterable[str]) -> List[str]:
    """P3 排序：impact=read 优先；同 impact 内健康工具优先（unhealthy/quarantined 降权）。
    只改顺序，绝不删减或隐藏工具。"""
    items = [str(n) for n in names]
    contracts: dict = {}
    health: dict = {}
    try:
        from tool_center.contract import contracts_map
        contracts = contracts_map(active_only=False)
    except Exception:
        contracts = {}
    try:
        from plugins.core_utils import tool_health
        health = tool_health.report().get("tools") or {}
    except Exception:
        health = {}

    def _key(name: str):
        c = contracts.get(name) or {}
        impact_rank = 0 if c.get("impact") == "read" else 1
        st = (health.get(name) or {}).get("state") or "healthy"
        health_rank = {"healthy": 0, "unhealthy": 1, "quarantined": 2}.get(st, 0)
        return (impact_rank, health_rank, name)

    return sorted(items, key=_key)


def select_main_tools(prompt: str, available_names: Iterable[str]) -> List[str]:
    """Return the names to expose for this turn.

    Long/ambiguous prompts fall back to the full registry; this keeps the
    optimization conservative and avoids hiding a needed niche tool.
    """
    text = str(prompt or "")
    available = {str(n) for n in available_names}
    if not available:
        return []
    if len(text) >= 240 or _hit(text, _ALL_WORDS):
        return _ordered(available)

    selected: Set[str] = set(CORE_TOOLS & available)
    for group, words in GROUP_KEYWORDS.items():
        if _hit(text, words):
            selected |= TOOL_GROUPS[group] & available
    if _hit(text, _ANDROID_WORDS):
        selected |= {n for n in available if n.startswith("android_")}

    # 用户明确点名某个工具时，不要因为路由猜不到就把它藏掉。
    low = text.lower()
    for name in available:
        if name.lower() in low:
            selected.add(name)

    if not selected:
        return _ordered(available)
    return _ordered(selected & available)
