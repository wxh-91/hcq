# -*- coding: utf-8 -*-
"""Tool surface for the graph engine.

Two sources, one surface:
  * native read-only tools (this process, 3.14)
  * remote tools from the legacy host (venv310, over 127.0.0.1)

Every threshold comes from config_center/settings.py.
"""
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List

from langchain_core.tools import StructuredTool
from miaoli_tool import ToolRegistry

from . import config

ROOT = config.ROOT

SHELL_TIMEOUT = int(config.get("ENGINE_SHELL_TIMEOUT", 15))
READ_MAX_CHARS = int(config.get("ENGINE_READ_MAX_CHARS", 6000))
READ_MAX_BYTES = int(config.get("ENGINE_READ_MAX_BYTES", 2_000_000))
LIST_MAX_ROWS = int(config.get("ENGINE_LIST_MAX_ROWS", 80))


def system_status() -> str:
    """查看本机 CPU、内存、磁盘、运行时长。"""
    cpu = "?"
    try:
        load = os.getloadavg()[0]
        cores = os.cpu_count() or 1
        cpu = "%.0f%%" % (min(load / cores, 1.0) * 100)
    except Exception:
        pass
    mem_total = mem_avail = 0
    try:
        info = {}
        for line in open("/proc/meminfo", encoding="utf-8"):
            k, v = line.split(":", 1)
            info[k] = int(v.strip().split()[0])
        mem_total = info.get("MemTotal", 0) // 1024
        mem_avail = info.get("MemAvailable", 0) // 1024
    except Exception:
        pass
    disk = shutil.disk_usage("/")
    up = "?"
    try:
        with open("/proc/uptime", encoding="utf-8") as fh:
            secs = float(fh.read().split()[0])
        up = "%d 小时 %d 分" % (secs // 3600, (secs % 3600) // 60)
    except Exception:
        pass
    return (
        "CPU: %s\n内存: 已用 %dMB / 共 %dMB\n磁盘: 已用 %.0fGB / 共 %.0fGB\n运行时长: %s"
        % (cpu, mem_total - mem_avail, mem_total, disk.used / 1e9, disk.total / 1e9, up)
    )


def read_file(path: str, max_chars: int = READ_MAX_CHARS) -> str:
    """读取一个文本文件，最多返回 max_chars 个字符。"""
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = ROOT / p
    if not p.exists():
        return "文件不存在: %s" % p
    size = p.stat().st_size
    if size > READ_MAX_BYTES:
        return "文件过大（%.1f MB），拒绝整读" % (size / 1e6)
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return "不是 UTF-8 文本文件: %s" % p
    if len(text) > max_chars:
        return text[:max_chars] + "\n...(截断，共 %d 字符)" % len(text)
    return text


def list_dir(path: str = ".") -> str:
    """列出目录内容，含大小与修改时间。"""
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = ROOT / p
    if not p.is_dir():
        return "不是目录: %s" % p
    rows = []
    for item in sorted(p.iterdir())[:LIST_MAX_ROWS]:
        try:
            st = item.stat()
            kind = "d" if item.is_dir() else "f"
            rows.append("%s %10d  %s  %s" % (
                kind, st.st_size, time.strftime("%m-%d %H:%M", time.localtime(st.st_mtime)), item.name))
        except Exception:
            rows.append("?  %s" % item.name)
    return "\n".join(rows) or "(空目录)"


def shell(cmd: str, timeout: int = SHELL_TIMEOUT) -> str:
    """执行一条只读 shell 命令，返回 stdout+stderr。"""
    try:
        done = subprocess.run(
            cmd, shell=True, capture_output=True, text=True, timeout=timeout, cwd=str(ROOT)
        )
        out = (done.stdout or "") + (done.stderr or "")
        return out[:4000] or "(无输出，退出码 %d)" % done.returncode
    except subprocess.TimeoutExpired:
        return "命令超时（%ds）" % timeout


def build_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(StructuredTool.from_function(
        func=system_status, name="system_status", description="查看本机 CPU、内存、磁盘和运行时长"))
    registry.register(StructuredTool.from_function(
        func=read_file, name="read_file", description="读取一个文本文件的内容，参数 path 为绝对路径或相对项目根的路径"))
    registry.register(StructuredTool.from_function(
        func=list_dir, name="list_dir", description="列出目录内容，参数 path 默认项目根"))
    registry.register(StructuredTool.from_function(
        func=shell, name="shell", description="执行一条只读 shell 命令并返回输出，参数 cmd"))
    return registry


def openai_def(tool: Any) -> Dict[str, Any]:
    if hasattr(tool, "openai_def"):
        return tool.openai_def()
    from langchain_core.utils.function_calling import convert_to_openai_tool

    return convert_to_openai_tool(tool)


def _rank(tool: Any) -> tuple:
    """截断工具面时的优先级：原生只读优先，远程只读次之，高危最后。"""
    remote = hasattr(tool, "openai_def")
    danger = bool(getattr(tool, "is_danger", False))
    return (1 if remote else 0, 1 if danger else 0, tool.name)


def _hits(tool: Any, text: str) -> int:
    """按用户这句话里的词，给工具一个相关度分数。"""
    if not text:
        return 0
    low = text.lower()
    score = 0
    for part in str(tool.name).lower().split("_"):
        if len(part) > 2 and part in low:
            score += 2
    desc = str(getattr(tool, "description", ""))[:80].lower()
    for part in str(tool.name).lower().split("_"):
        if len(part) > 3 and part in desc and part in low:
            score += 1
    return score


def _order(tool: Any, text: str, pinned: set, cat_rank: dict) -> tuple:
    remote = hasattr(tool, "openai_def")
    danger = bool(getattr(tool, "is_danger", False))
    cat = getattr(tool, "category", "")
    return (
        0 if tool.name in pinned else 1,
        cat_rank.get(cat, 99),
        -_hits(tool, text),
        1 if remote else 0,
        1 if danger else 0,
        tool.name,
    )


async def build_surface(allow_shell: bool = False, text: str = ""):
    """组装本轮工具面：原生 + 远程，按平台开关过滤后截断。"""
    registry = build_registry()
    if not allow_shell and not config.as_bool("ENGINE_ALLOW_SHELL", False):
        for tool in list(registry.to_surface().tools):
            if tool.name == "shell":
                registry.unregister(tool)

    surface = registry.to_surface()

    from .remotetools import build_remote_tools

    deny = config.deny_set()
    existing = {tool.name for tool in surface.tools}
    for tool in await build_remote_tools():
        # 同名时以原生实现为准，避免同一能力占两个槽位
        if tool.name in existing:
            continue
        surface.add(tool)
        existing.add(tool.name)

    # 宿主插件贡献的工具（插件系统）
    try:
        from hcq_plugins import get_host

        host = await get_host()
        try:
            from governance.catalog import plugin_allowed as _plugin_allowed
        except Exception:
            _plugin_allowed = None
        for tool in host.api.tools():
            if tool.name in existing:
                continue
            owner = str(getattr(tool, "owner", "") or "")
            if _plugin_allowed is not None and owner:
                _ok, _why = _plugin_allowed(owner)
                if not _ok:
                    continue
            surface.add(tool)
            existing.add(tool.name)
    except Exception:
        pass

    keep = []
    allow_cats = {c.strip() for c in str(config.get("ENGINE_TOOL_ALLOW_CATEGORIES", "") or "")
                  .replace("\n", ",").split(",") if c.strip()}
    for tool in surface.tools:
        if tool.name in deny:
            continue
        cat = getattr(tool, "category", "")
        if allow_cats and cat and cat not in allow_cats:
            continue
        if getattr(tool, "need_confirm", False) and not config.as_bool("ENGINE_TOOL_ALLOW_CONFIRM"):
            continue
        if getattr(tool, "is_danger", False) and not config.as_bool("ENGINE_TOOL_ALLOW_DANGER"):
            continue
        keep.append(tool)

    pinned = config.pin_set()
    order_raw = str(config.get("ENGINE_TOOL_CATEGORY_ORDER", "") or "").replace("\n", ",")
    cat_rank = {name.strip(): idx for idx, name in enumerate(order_raw.split(",")) if name.strip()}
    keep.sort(key=lambda tool: _order(tool, text, pinned, cat_rank))
    cap = int(config.get("ENGINE_TOOL_MAX", 0) or 0)
    if cap > 0:
        keep = keep[:cap]

    surface.tools_mapping = {tool.name: tool for tool in keep}
    return surface


def surface_for(registry: ToolRegistry, allow_shell: bool = False):
    """兼容旧调用：只做原生工具面的收窄。"""
    surface = registry.to_surface()
    if not allow_shell:
        for name in ("shell",):
            tool = next((t for t in surface.tools if t.name == name), None)
            if tool is not None:
                surface.delete(tool)
    return surface
