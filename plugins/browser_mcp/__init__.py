# -*- coding: utf-8 -*-
"""AUP × Playwright MCP 桥接插件（单机单管理员模式）。

开源实现：https://github.com/microsoft/playwright-mcp
- 后台线程维持一个持久 stdio MCP 会话，浏览器页面跨 AUP 工具调用保留。
- 只暴露导航、快照、点击、输入、查找、截图、标签页、关闭 8 个动作。
- 不暴露 browser_run_code_unsafe / browser_evaluate，避免任意 JS 执行面。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import re
import shutil
import sys
import threading
from typing import Any
from urllib.parse import urlparse

from aup_core import AUPError, aup_tool

logger = logging.getLogger("plugins.browser_mcp")

_PROJECT_ROOT = "/home/wxh/robot"
_DEFAULT_OUTPUT = os.path.join(_PROJECT_ROOT, "browser_mcp_output")
_FALLBACK_OUTPUT = "/tmp/browser_mcp_output"
_MCP_CMD = "npx"
_MCP_ARGS = [
    "-y", "@playwright/mcp@0.0.86",
    "--headless", "--browser", "chromium",
    "--isolated", "--no-sandbox",
    "--viewport-size", "1280x720",
    "--output-dir", _DEFAULT_OUTPUT,
]

_LOCK = threading.Lock()
_WORK_THREAD: threading.Thread | None = None
_READY = threading.Event()
_LAST_ERROR = ""
_WORK_LOOP: asyncio.AbstractEventLoop | None = None
_WORK_Q: "asyncio.Queue[Any] | None" = None


def _output_dir() -> str:
    for p in (_DEFAULT_OUTPUT, _FALLBACK_OUTPUT):
        try:
            os.makedirs(p, exist_ok=True)
            if os.access(p, os.W_OK):
                return p
        except Exception:
            continue
    return "/tmp"


def _worker() -> None:
    global _LAST_ERROR
    try:
        asyncio.run(_worker_main())
    except BaseException as exc:
        _LAST_ERROR = repr(exc)
        logger.error("[browser_mcp] worker stopped: %s", exc, exc_info=True)
    finally:
        _READY.clear()


async def _worker_main() -> None:
    global _LAST_ERROR, _WORK_LOOP, _WORK_Q
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    _WORK_LOOP = asyncio.get_running_loop()
    _WORK_Q = asyncio.Queue()
    out_dir = _output_dir()
    args = list(_MCP_ARGS)
    try:
        args[args.index("--output-dir") + 1] = out_dir
    except ValueError:
        args += ["--output-dir", out_dir]
    cmd = shutil.which(_MCP_CMD) or "/usr/bin/npx"
    env = dict(os.environ)
    env.setdefault("HOME", "/home/wxh")
    env.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/home/wxh/.cache/ms-playwright")
    log_path = os.path.join(out_dir, "mcp-server.log")
    errlog = open(log_path, "a", encoding="utf-8", buffering=1)
    params = StdioServerParameters(command=cmd, args=args, env=env, cwd=_PROJECT_ROOT)
    try:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=90) as session:
                await session.initialize()
                _READY.set()
                logger.info("[browser_mcp] Playwright MCP ready (output=%s)", out_dir)
                while True:
                    item = await _WORK_Q.get()
                    if item is None:
                        break
                    name, arguments, future = item
                    if future.cancelled():
                        continue
                    try:
                        result = await session.call_tool(name, arguments, read_timeout_seconds=90)
                        if not future.cancelled():
                            future.set_result(_render_mcp_result(result))
                    except BaseException as exc:
                        if not future.cancelled():
                            future.set_exception(exc)
    finally:
        _WORK_Q = None
        try:
            errlog.close()
        except Exception:
            pass


def _render_mcp_result(result: Any) -> str:
    texts = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if text:
            texts.append(str(text))
    text = "\n".join(texts).strip()
    if not text:
        text = "(MCP 返回空文本结果)"
    if getattr(result, "isError", False) or getattr(result, "is_error", False) or text.startswith("### Error"):
        raise AUPError("MCP_TOOL_ERROR", text[:600])
    return text


def _ensure_worker() -> None:
    global _WORK_THREAD, _LAST_ERROR, _WORK_LOOP, _WORK_Q
    with _LOCK:
        if _WORK_THREAD is not None and _WORK_THREAD.is_alive() and _READY.is_set():
            return
        _READY.clear()
        _LAST_ERROR = ""
        _WORK_LOOP = None
        _WORK_Q = None
        _WORK_THREAD = threading.Thread(target=_worker, name="playwright-mcp", daemon=True)
        _WORK_THREAD.start()
    if not _READY.wait(timeout=40):
        raise AUPError("MCP_START_FAILED", _LAST_ERROR or "Playwright MCP 启动超时（40s）")


async def _call_mcp(name: str, arguments: dict[str, Any], timeout: float = 60.0) -> str:
    _ensure_worker()
    future: concurrent.futures.Future = concurrent.futures.Future()
    loop = _WORK_LOOP
    work_q = _WORK_Q
    if loop is None or work_q is None:
        raise AUPError("MCP_NOT_READY", "Playwright MCP 工作线程未就绪")
    try:
        loop.call_soon_threadsafe(work_q.put_nowait, (name, arguments, future))
    except Exception as exc:
        raise AUPError("MCP_DISPATCH_FAILED", "MCP 请求分发失败: %s" % exc)
    try:
        return await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout)
    except asyncio.TimeoutError:
        future.cancel()
        raise AUPError("MCP_TIMEOUT", "Playwright MCP 调用超时：%s" % name)


def _check_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        raise AUPError("MISSING_URL", "必须提供 URL")
    if len(url) > 2048:
        raise AUPError("URL_TOO_LONG", "URL 长度超过 2048")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https", "about"):
        raise AUPError("URL_NOT_ALLOWED", "只允许 http/https/about:blank，拒绝：%s" % parsed.scheme)
    if parsed.scheme == "about" and url != "about:blank":
        raise AUPError("URL_NOT_ALLOWED", "about: 只允许 about:blank")
    return url


def _check_name(value: str, label: str, max_len: int = 2048) -> str:
    value = (value or "").strip()
    if not value:
        raise AUPError("MISSING_PARAM", "必须提供 %s" % label)
    if len(value) > max_len:
        raise AUPError("PARAM_TOO_LONG", "%s 长度超过 %s" % (label, max_len))
    return value


# ==================== AUP 工具 ====================

@aup_tool(
    name="browser_mcp_navigate",
    description="用 Playwright MCP 打开网页并返回标题/URL/前 3000 字快照；后续 snapshot/click/type 复用同一页面。",
    category="network",
    params_schema={"required": ["url"], "properties": {"url": {"type": "string", "description": "http/https URL"}}},
    version="1.0.0",
)
async def browser_mcp_navigate(url: str) -> str:
    url = _check_url(url)
    nav = await _call_mcp("browser_navigate", {"url": url}, timeout=60)
    try:
        snap = await _call_mcp("browser_snapshot", {}, timeout=45)
    except AUPError:
        snap = ""
    return nav + ("\n\n### Snapshot (first 3000 chars)\n" + snap[:3000] if snap else "")


@aup_tool(
    name="browser_mcp_snapshot",
    description="读取当前页面 accessibility snapshot，可限制深度/字数；用于定位 ref 后点击或输入。",
    category="network",
    params_schema={"properties": {"depth": {"type": "integer", "description": "快照深度，0=不限"}, "max_chars": {"type": "integer", "description": "最多返回字符数，默认 6000"}}},
    version="1.0.0",
)
async def browser_mcp_snapshot(depth: int = 0, max_chars: int = 6000) -> str:
    args: dict[str, Any] = {}
    if int(depth or 0) > 0:
        args["depth"] = int(depth)
    text = await _call_mcp("browser_snapshot", args, timeout=45)
    limit = max(500, min(int(max_chars or 6000), 20000))
    return text[:limit]


@aup_tool(
    name="browser_mcp_click",
    description="按 snapshot 中的 ref 或 CSS selector 点击页面元素；element 为人类可读描述。",
    category="network",
    params_schema={"required": ["target"], "properties": {"target": {"type": "string", "description": "snapshot ref 或 CSS selector"}, "element": {"type": "string", "description": "元素描述"}, "double_click": {"type": "boolean"}}},
    version="1.0.0",
)
async def browser_mcp_click(target: str, element: str = "", double_click: bool = False) -> str:
    target = _check_name(target, "target")
    args = {"target": target}
    if element:
        args["element"] = str(element)[:500]
    if double_click:
        args["doubleClick"] = True
    return await _call_mcp("browser_click", args, timeout=45)


@aup_tool(
    name="browser_mcp_type",
    description="向 snapshot ref / CSS selector 输入文本；submit=true 会回车提交。",
    category="network",
    params_schema={"required": ["target", "text"], "properties": {"target": {"type": "string"}, "text": {"type": "string"}, "submit": {"type": "boolean"}}},
    version="1.0.0",
)
async def browser_mcp_type(target: str, text: str, submit: bool = False) -> str:
    target = _check_name(target, "target", 1024)
    text = str(text or "")
    if len(text) > 20000:
        raise AUPError("TEXT_TOO_LONG", "输入文本超过 20000 字符")
    args = {"target": target, "text": text}
    if submit:
        args["submit"] = True
    return await _call_mcp("browser_type", args, timeout=45)


@aup_tool(
    name="browser_mcp_find",
    description="在当前页面 snapshot 中搜索文本，返回匹配行；用于快速定位链接/按钮 ref。",
    category="network",
    params_schema={"required": ["text"], "properties": {"text": {"type": "string"}, "max_results": {"type": "integer"}}},
    version="1.0.0",
)
async def browser_mcp_find(text: str, max_results: int = 20) -> str:
    text = _check_name(text, "text", 500)
    args = {"text": text, "maxResults": max(1, min(int(max_results or 20), 100))}
    return await _call_mcp("browser_find", args, timeout=30)


@aup_tool(
    name="browser_mcp_screenshot",
    description="对当前页面截图，返回保存路径；filename 为空则自动命名。",
    category="network",
    params_schema={"properties": {"filename": {"type": "string"}, "full_page": {"type": "boolean"}}},
    version="1.0.0",
)
async def browser_mcp_screenshot(filename: str = "", full_page: bool = False) -> str:
    args: dict[str, Any] = {"scale": "css"}
    if filename:
        safe = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]", "_", str(filename))[:180]
        args["filename"] = safe
    if full_page:
        args["fullPage"] = True
    text = await _call_mcp("browser_take_screenshot", args, timeout=45)
    return text or "截图已保存"


@aup_tool(
    name="browser_mcp_tabs",
    description="管理标签页：list/new/close/select；new 可带 url。",
    category="network",
    params_schema={"required": ["action"], "properties": {"action": {"type": "string", "enum": ["list", "new", "close", "select"]}, "index": {"type": "integer"}, "url": {"type": "string"}}},
    version="1.0.0",
)
async def browser_mcp_tabs(action: str, index: int = -1, url: str = "") -> str:
    action = (action or "").strip().lower()
    if action not in ("list", "new", "close", "select"):
        raise AUPError("INVALID_ACTION", "action 仅支持 list/new/close/select")
    args: dict[str, Any] = {"action": action}
    if action in ("close", "select"):
        if int(index) < 0:
            raise AUPError("MISSING_INDEX", "%s 需要 index" % action)
        args["index"] = int(index)
    if action == "new" and url:
        args["url"] = _check_url(url)
    return await _call_mcp("browser_tabs", args, timeout=45)


@aup_tool(
    name="browser_mcp_close",
    description="关闭浏览器与所有标签页，释放 Playwright MCP 当前页面。",
    category="network",
    params_schema={"required": [], "properties": {}},
    version="1.0.0",
)
async def browser_mcp_close() -> str:
    return await _call_mcp("browser_close", {}, timeout=30)


# ==================== 注册进 tool_center.db ====================

_TOOLS = (
    ("browser_mcp_navigate", browser_mcp_navigate, "用 Playwright MCP 打开网页并返回标题/URL/前 3000 字快照。", {"required": ["url"], "properties": {"url": {"type": "string"}}}),
    ("browser_mcp_snapshot", browser_mcp_snapshot, "读取当前页面 accessibility snapshot。", {"properties": {"depth": {"type": "integer"}, "max_chars": {"type": "integer"}}}),
    ("browser_mcp_click", browser_mcp_click, "按 snapshot ref 或 CSS selector 点击页面元素。", {"required": ["target"], "properties": {"target": {"type": "string"}, "element": {"type": "string"}, "double_click": {"type": "boolean"}}}),
    ("browser_mcp_type", browser_mcp_type, "向页面元素输入文本。", {"required": ["target", "text"], "properties": {"target": {"type": "string"}, "text": {"type": "string"}, "submit": {"type": "boolean"}}}),
    ("browser_mcp_find", browser_mcp_find, "在页面 snapshot 中搜索文本。", {"required": ["text"], "properties": {"text": {"type": "string"}, "max_results": {"type": "integer"}}}),
    ("browser_mcp_screenshot", browser_mcp_screenshot, "对当前页面截图。", {"properties": {"filename": {"type": "string"}, "full_page": {"type": "boolean"}}}),
    ("browser_mcp_tabs", browser_mcp_tabs, "管理 Playwright MCP 标签页。", {"required": ["action"], "properties": {"action": {"type": "string"}, "index": {"type": "integer"}, "url": {"type": "string"}}}),
    ("browser_mcp_close", browser_mcp_close, "关闭浏览器。", {"required": [], "properties": {}}),
)

try:
    from tool_center.registry_manager import register_tool
    for _name, _fn, _desc, _params in _TOOLS:
        register_tool(
            _name, _fn, description=_desc, category="network",
            schema_json=__import__("json").dumps(
                {"type": "function", "function": {"name": _name, "description": _desc, "parameters": _params}},
                ensure_ascii=False,
            ),
            is_danger=False, is_active=True, need_confirm=False,
            params_desc=_params, module_path="plugins.browser_mcp", func_name=_name,
        )
    logger.info("[browser_mcp] 8 个工具已注册")
except Exception as exc:
    logger.warning("[browser_mcp] 注册失败: %s", exc)
