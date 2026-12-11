# -*- coding: utf-8 -*-
"""Android 控制桥客户端（Windows 侧 adb/fastboot 服务的本地 HTTP 封装）。

本模块只做传输，不做 ADB 命令拼接；设备锁、超时、审计在 bridge 进程内完成。
配置：
  ANDROID_BRIDGE_URL   必填，例如 http://127.0.0.1:8099
  ANDROID_BRIDGE_TOKEN 可选，写入 X-Bridge-Token
"""
from __future__ import annotations

import json
import os
from typing import Optional

import aiohttp


class BridgeError(RuntimeError):
    """桥接层错误，带稳定 code 供工具层转成 AUPError。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def bridge_url() -> str:
    return (os.getenv("ANDROID_BRIDGE_URL") or "").rstrip("/")


def is_configured() -> bool:
    return bool(bridge_url())


def _headers() -> dict:
    headers = {"Content-Type": "application/json"}
    token = (os.getenv("ANDROID_BRIDGE_TOKEN") or "").strip()
    if token:
        headers["X-Bridge-Token"] = token
    return headers


async def _request(method: str, path: str, payload: Optional[dict] = None,
                   params: Optional[dict] = None, timeout: float = 30.0) -> dict:
    base = bridge_url()
    if not base:
        raise BridgeError(
            "BRIDGE_NOT_CONFIGURED",
            "未配置 ANDROID_BRIDGE_URL；请先启动 Windows 侧 Android bridge",
        )
    url = base + path
    try:
        timeout_obj = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(headers=_headers(), timeout=timeout_obj) as session:
            async with session.request(method, url, json=payload, params=params) as resp:
                text = await resp.text()
    except aiohttp.ClientError as e:
        raise BridgeError("BRIDGE_UNREACHABLE", f"Android bridge 不可达：{e}") from e
    except Exception as e:
        raise BridgeError("BRIDGE_ERROR", f"Android bridge 请求失败：{e}") from e

    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        raise BridgeError(
            "BRIDGE_BAD_RESPONSE",
            f"Android bridge 返回非 JSON（HTTP {resp.status}）：{text[:200]}",
        )
    if resp.status >= 400 or data.get("ok") is False:
        raise BridgeError(
            str(data.get("code") or "BRIDGE_HTTP_%s" % resp.status),
            str(data.get("error") or data.get("message") or text[:300]),
        )
    return data


async def health() -> dict:
    return await _request("GET", "/health", timeout=10.0)


async def devices() -> dict:
    return await _request("GET", "/devices", timeout=15.0)


async def probe(serial: str) -> dict:
    return await _request("POST", "/probe", {"serial": serial}, timeout=45.0)


async def observe(serial: Optional[str] = None, include_screenshot: bool = True) -> dict:
    return await _request(
        "POST", "/observe",
        {"serial": serial, "include_screenshot": include_screenshot},
        timeout=45.0,
    )


async def screenshot(serial: Optional[str] = None) -> dict:
    return await _request("POST", "/screenshot", {"serial": serial}, timeout=45.0)


async def packages(serial: Optional[str] = None, system_only: bool = True,
                   include_uninstalled: bool = False) -> dict:
    return await _request(
        "GET", "/packages",
        params={
            "serial": serial or "",
            "system_only": "1" if system_only else "0",
            "include_uninstalled": "1" if include_uninstalled else "0",
        },
        timeout=75.0,
    )


async def package_evidence(serial: str, package: str) -> dict:
    return await _request("POST", "/package/evidence",
                          {"serial": serial, "package": package}, timeout=60.0)


async def package_status(serial: str, package: str) -> dict:
    return await _request("POST", "/package/status",
                          {"serial": serial, "package": package}, timeout=45.0)


async def package_action(serial: str, package: str, action: str, mode: str,
                         confirmation_id: Optional[str] = None) -> dict:
    return await _request("POST", "/package/action", {
        "serial": serial,
        "package": package,
        "action": action,
        "mode": mode,
        "confirmation_id": confirmation_id or "",
    }, timeout=60.0)
