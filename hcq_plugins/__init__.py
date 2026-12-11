# -*- coding: utf-8 -*-
"""进程内唯一的插件宿主（惰性初始化）。"""
import asyncio

from .api import HostAPI, PluginTool  # noqa: F401
from .host import PluginHost
from .paths import config_root, disabled_set, get, plugin_root, trust_enabled

_HOST: PluginHost | None = None
_LOCK: asyncio.Lock | None = None


def _lock() -> asyncio.Lock:
    global _LOCK
    if _LOCK is None:
        _LOCK = asyncio.Lock()
    return _LOCK


async def get_host() -> PluginHost:
    global _HOST
    if _HOST is not None:
        return _HOST
    async with _lock():
        if _HOST is not None:
            return _HOST
        host = PluginHost(plugin_root(), HostAPI(), config_dir=config_root(),
                          trust=trust_enabled())
        if bool(get("ENGINE_PLUGIN_AUTOLOAD", True)):
            await host.load(host.discover(disabled_set()))
        _HOST = host
        return _HOST


async def reload_host() -> PluginHost:
    host = await get_host()
    await host.reload(disabled_set())
    return host
