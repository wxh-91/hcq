# -*- coding: utf-8 -*-
"""Android bridge —— WSL 侧 HTTP 服务，封装 Windows adb.exe。

职责边界：
- 只做 adb/fastboot 调用的结构化封装；不提供任意 shell 透传。
- 设备锁、超时、输出解析、截图落盘在这里完成。
- 插件层 plugins/android_control 只通过 HTTP 调用本服务。

启动：
  cd /home/wxh/robot
  ANDROID_BRIDGE_PORT=8099 venv310/bin/python -m android_bridge.server
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Optional

from aiohttp import web

ADB_CANDIDATES = [
    os.getenv("ADB_BIN", ""),
    "/mnt/d/DevEnv/tools/platform-tools/platform-tools-latest-windows/platform-tools/adb.exe",
    "/usr/bin/adb",
    "adb",
]
DEFAULT_SHOT_DIR = "/home/wxh/robot/workspace/android_bridge/shots"
MAX_TREE_NODES = 500
ADB_PORT = os.getenv("ANDROID_ADB_PORT", "").strip()
PREFERRED_SERIAL = os.getenv("ANDROID_SERIAL", "").strip()


class ApiError(RuntimeError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def _adb_bin() -> str:
    for candidate in ADB_CANDIDATES:
        if not candidate:
            continue
        if os.path.isabs(candidate):
            if os.path.isfile(candidate):
                return candidate
        else:
            return candidate
    raise ApiError("ADB_NOT_FOUND", "找不到 adb.exe；设置 ADB_BIN", 503)


async def _run(args: list, timeout: float = 30.0, binary: bool = False):
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise ApiError("ADB_TIMEOUT", "adb 命令超时：%s" % " ".join(args), 504)
    if proc.returncode != 0:
        text = (err or out or b"").decode("utf-8", "replace")[:400]
        raise ApiError("ADB_FAILED", "adb 返回 %s：%s" % (proc.returncode, text))
    return out if binary else out.decode("utf-8", "replace")


async def _adb(serial: Optional[str], *args, timeout: float = 30.0, binary: bool = False):
    cmd = [_adb_bin()]
    if ADB_PORT:
        cmd += ["-P", ADB_PORT]
    if serial:
        cmd += ["-s", serial]
    cmd += list(args)
    return await _run(cmd, timeout=timeout, binary=binary)


_DEV_RE = re.compile(r"^(?P<serial>\S+)\s+(?P<state>\S+)(?P<rest>.*)$")


def _parse_devices(text: str) -> list:
    devices = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        m = _DEV_RE.match(line)
        if not m:
            continue
        item = {"serial": m.group("serial"), "state": m.group("state")}
        for part in m.group("rest").split():
            if ":" in part:
                k, v = part.split(":", 1)
                item[k] = v
        devices.append(item)
    return devices


async def _select_serial(serial: Optional[str]) -> str:
    if serial:
        return serial
    if PREFERRED_SERIAL:
        return PREFERRED_SERIAL
    text = await _adb(None, "devices", timeout=10)
    for dev in _parse_devices(text):
        if dev.get("state") == "device":
            return dev["serial"]
    raise ApiError("DEVICE_NOT_FOUND", "没有已授权的 Android 设备", 404)


async def health(request: web.Request):
    try:
        version = (await _adb(None, "version", timeout=10)).strip().splitlines()
        text = await _adb(None, "devices", timeout=10)
        devices = _parse_devices(text)
    except ApiError as e:
        return web.json_response({"ok": False, "code": e.code, "error": str(e)}, status=e.status)
    return web.json_response({
        "ok": True,
        "adb": version[0] if version else "unknown",
        "version": version[1] if len(version) > 1 else "",
        "devices": len(devices),
    })


async def devices(request: web.Request):
    try:
        text = await _adb(None, "devices", "-l", timeout=15)
        found = _parse_devices(text)
        if PREFERRED_SERIAL:
            found = [d for d in found if d.get("serial") == PREFERRED_SERIAL]
        return web.json_response({"ok": True, "devices": found})
    except ApiError as e:
        return web.json_response({"ok": False, "code": e.code, "error": str(e)}, status=e.status)


_PROP_RE = re.compile(r"^\[(.+?)\]: \[(.*?)\]$")


def _parse_props(text: str) -> dict:
    props = {}
    for line in text.splitlines():
        m = _PROP_RE.match(line.strip())
        if m:
            props[m.group(1)] = m.group(2)
    return props


async def probe(request: web.Request):
    body = await request.json() if request.can_read_body else {}
    try:
        serial = await _select_serial(body.get("serial"))
        props = _parse_props(await _adb(serial, "shell", "getprop", timeout=30))
        info = {
            "serial": serial,
            "state": "device",
            "manufacturer": props.get("ro.product.manufacturer"),
            "brand": props.get("ro.product.brand"),
            "model": props.get("ro.product.model"),
            "codename": props.get("ro.product.device"),
            "product": props.get("ro.product.name"),
            "android": props.get("ro.build.version.release"),
            "sdk": props.get("ro.build.version.sdk"),
            "build_fingerprint": props.get("ro.build.fingerprint"),
            "abi": props.get("ro.product.cpu.abi"),
            "slot": props.get("ro.boot.slot_suffix"),
            "bootloader": props.get("ro.boot.flash.locked"),
            "verified_boot_state": props.get("ro.boot.verifiedbootstate"),
            "vbmeta_state": props.get("ro.boot.vbmeta.device_state"),
            "secure": props.get("ro.secure"),
            "props": {k: v for k, v in props.items()
                      if k.startswith(("ro.product.", "ro.build.", "ro.boot."))},
        }
        return web.json_response({"ok": True, "device": info})
    except ApiError as e:
        return web.json_response({"ok": False, "code": e.code, "error": str(e)}, status=e.status)


def _parse_focus(window_text: str) -> dict:
    m = re.search(r"mCurrentFocus=Window\{[^}]*?\s([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)\}",
                  window_text)
    if not m:
        m = re.search(r"mFocusedApp=.*?\s([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)", window_text)
    if not m:
        m = re.search(r"mResumedActivity:.*?\s([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)",
                      window_text)
    if not m:
        return {"package": "unknown", "activity": "unknown"}
    return {"package": m.group(1), "activity": m.group(2)}


def _parse_screen(window_text: str, input_text: str) -> dict:
    size = re.search(r"Override size:\s*(\d+)x(\d+)", window_text)
    if not size:
        size = re.search(r"Physical size:\s*(\d+)x(\d+)", window_text)
    width = int(size.group(1)) if size else None
    height = int(size.group(2)) if size else None

    rot = re.search(r"SurfaceOrientation:\s*(\d+)", input_text)
    rotation = int(rot.group(1)) if rot else None
    locked = bool(re.search(r"mShowingLockscreen=true|isStatusBarKeyguard=true|"
                            r"mDreamingLockscreen=true", window_text))
    return {"width": width, "height": height, "rotation": rotation, "locked": locked}


def _bounds(value: str):
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", value or "")
    if not m:
        return None
    return [int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))]


NODE_ATTRS = ("text", "content-desc", "resource-id", "class", "package",
              "clickable", "enabled", "visible-to-user", "scrollable",
              "checkable", "checked", "password", "selected", "bounds")


def _walk_nodes(el, depth=0, out=None, lines=None) -> tuple:
    if out is None:
        out, lines = [], []
    attrs = {k: el.get(k) for k in NODE_ATTRS if el.get(k) is not None}
    text = attrs.get("text") or ""
    desc = attrs.get("content-desc") or ""
    rid = attrs.get("resource-id") or ""
    cls = attrs.get("class") or ""
    clickable = attrs.get("clickable") == "true"
    if text or desc or clickable or rid:
        node = {
            "text": text,
            "desc": desc,
            "resource_id": rid,
            "class": cls,
            "package": attrs.get("package"),
            "clickable": clickable,
            "enabled": attrs.get("enabled") != "false",
            "visible": attrs.get("visible-to-user") != "false",
            "bounds": attrs.get("bounds"),
            "bounds_xy": _bounds(attrs.get("bounds")),
        }
        out.append(node)
        label = text or desc or rid or cls.split(".")[-1]
        lines.append("%s%s%s%s" % (
            "  " * depth,
            label[:120],
            " [clickable]" if clickable else "",
            " " + (attrs.get("bounds") or ""),
        ))
    for child in list(el):
        _walk_nodes(child, depth + 1, out, lines)
    return out, lines


async def _ui_tree(serial: str) -> tuple:
    try:
        await _adb(serial, "shell", "uiautomator", "dump",
                   "/sdcard/window_dump.xml", timeout=30)
        xml_text = await _adb(serial, "exec-out", "cat",
                              "/sdcard/window_dump.xml", timeout=30)
    except ApiError:
        return [], ""
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError:
        return [], ""
    nodes, lines = _walk_nodes(root)
    return nodes[:MAX_TREE_NODES], "\n".join(lines[:MAX_TREE_NODES])


async def _capture(serial: str) -> str:
    data = await _adb(serial, "exec-out", "screencap", "-p", timeout=45, binary=True)
    if not data.startswith(b"\x89PNG"):
        raise ApiError("SCREENSHOT_BAD_FORMAT", "screencap 返回的不是 PNG")
    shot_dir = os.getenv("ANDROID_BRIDGE_SHOTS", DEFAULT_SHOT_DIR)
    os.makedirs(shot_dir, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", serial)[:40]
    path = os.path.join(shot_dir, "%s_%s.png" % (
        safe, datetime.now().strftime("%Y%m%d_%H%M%S_%f")))
    with open(path, "wb") as f:
        f.write(data)
    return path


async def observe(request: web.Request):
    body = await request.json() if request.can_read_body else {}
    try:
        serial = await _select_serial(body.get("serial"))
        window_text = await _adb(serial, "shell", "dumpsys", "window", "windows",
                                 timeout=30)
        input_text = await _adb(serial, "shell", "dumpsys", "input", timeout=30)
        nodes, tree_text = await _ui_tree(serial)
        screenshot_path = None
        screenshot_error = None
        if body.get("include_screenshot", True):
            try:
                screenshot_path = await _capture(serial)
            except ApiError as e:
                screenshot_error = "%s: %s" % (e.code, e)
        return web.json_response({"ok": True, "observation": {
            "serial": serial,
            "mode": "android",
            "foreground": _parse_focus(window_text),
            "screen": _parse_screen(window_text, input_text),
            "node_count": len(nodes),
            "nodes": nodes,
            "tree_text": tree_text,
            "vision_suggested": (not tree_text) or len(nodes) < 5,
            "screenshot_path": screenshot_path,
            "screenshot_error": screenshot_error,
        }})
    except ApiError as e:
        return web.json_response({"ok": False, "code": e.code, "error": str(e)}, status=e.status)


async def screenshot(request: web.Request):
    body = await request.json() if request.can_read_body else {}
    try:
        serial = await _select_serial(body.get("serial"))
        return web.json_response({"ok": True, "path": await _capture(serial)})
    except ApiError as e:
        return web.json_response({"ok": False, "code": e.code, "error": str(e)}, status=e.status)


_PKG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")


def _validate_pkg(pkg: str) -> str:
    pkg = (pkg or "").strip()
    if not _PKG_RE.match(pkg):
        raise ApiError("INVALID_PACKAGE", "非法包名：%s" % pkg[:100])
    return pkg


def _parse_pkg_lines(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("package:"):
            continue
        body = line[len("package:"):]
        if "=" in body:
            path, name = body.rsplit("=", 1)
        else:
            path, name = None, body
        out[name.strip()] = path.strip() if path else None
    return out


async def _pkg_sets(serial: str) -> tuple:
    disabled = _parse_pkg_lines(await _adb(
        serial, "shell", "pm", "list", "packages", "-d", "--user", "0", timeout=45))
    enabled = _parse_pkg_lines(await _adb(
        serial, "shell", "pm", "list", "packages", "-e", "--user", "0", timeout=45))
    return set(disabled), set(enabled)


async def _pkg_status(serial: str, pkg: str) -> dict:
    path = None
    try:
        path_text = await _adb(serial, "shell", "pm", "path", pkg, timeout=30)
        path = path_text.strip().splitlines()[0].replace("package:", "").strip() or None
    except ApiError:
        path = None
    disabled, enabled = await _pkg_sets(serial)
    return {
        "package": pkg,
        "installed": bool(path),
        "path": path,
        "disabled": pkg in disabled,
        "enabled": pkg in enabled,
    }


_PKG_DUMP_PATTERNS = {
    "version_name": re.compile(r"versionName=([^\s]+)"),
    "version_code": re.compile(r"versionCode=([^\s]+)"),
    "installer": re.compile(r"installerPackageName=([^\s]+)"),
    "code_path": re.compile(r"codePath=([^\s]+)"),
    "flags": re.compile(r"flags=\[([^\]]*)\]"),
    "stopped": re.compile(r"stopped=([^\s]+)"),
}


def _parse_pkg_dump(text: str) -> dict:
    info = {}
    for key, pat in _PKG_DUMP_PATTERNS.items():
        m = pat.search(text)
        info[key] = m.group(1) if m else None
    info["system"] = bool(
        "SYSTEM" in (info.get("flags") or "").upper()
        or (info.get("code_path") or "").startswith("/system/")
    )
    perms = []
    in_granted = False
    for line in text.splitlines():
        if line.strip().startswith("grantedPermissions:"):
            in_granted = True
            continue
        if in_granted:
            if not line.strip():
                break
            m = re.search(r"(android\.permission\.[A-Za-z0-9_]+)", line)
            if m:
                perms.append(m.group(1))
    info["granted_permissions"] = perms[:80]
    return info


def _audit(serial: str, action: str, package: str, mode: str, ok: bool, detail: str):
    path = os.getenv("ANDROID_BRIDGE_AUDIT", "/home/wxh/robot/workspace/android_bridge/audit.log")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": datetime.now().isoformat(timespec="seconds"),
                "serial": serial,
                "action": action,
                "package": package,
                "mode": mode,
                "ok": ok,
                "detail": detail[:300],
            }, ensure_ascii=False) + "\n")
    except OSError:
        pass


async def packages(request: web.Request):
    try:
        serial = await _select_serial(request.query.get("serial"))
        system_only = request.query.get("system_only", "1") not in ("0", "false", "no")
        include_uninstalled = request.query.get("include_uninstalled", "0") in ("1", "true", "yes")
        args = ["list", "packages", "-f", "--user", "0"]
        if system_only:
            args.append("-s")
        if include_uninstalled:
            args.append("-u")
        all_pkgs = _parse_pkg_lines(await _adb(serial, "shell", "pm", *args, timeout=60))
        disabled, enabled = await _pkg_sets(serial)
        installed = _parse_pkg_lines(await _adb(
            serial, "shell", "pm", "list", "packages", "--user", "0", timeout=45))
        system_set = _parse_pkg_lines(await _adb(
            serial, "shell", "pm", "list", "packages", "-s", "--user", "0", timeout=45))
        items = []
        for pkg, path in sorted(all_pkgs.items()):
            if not include_uninstalled and pkg not in installed:
                continue
            items.append({
                "package": pkg,
                "apk_path": path,
                "system": pkg in system_set,
                "installed": pkg in installed,
                "disabled": pkg in disabled,
                "enabled": pkg in enabled,
            })
        return web.json_response({"ok": True, "serial": serial, "count": len(items),
                                   "packages": items})
    except ApiError as e:
        return web.json_response({"ok": False, "code": e.code, "error": str(e)}, status=e.status)


async def package_evidence(request: web.Request):
    body = await request.json() if request.can_read_body else {}
    try:
        serial = await _select_serial(body.get("serial"))
        pkg = _validate_pkg(body.get("package"))
        status = await _pkg_status(serial, pkg)
        dump = ""
        try:
            dump = await _adb(serial, "shell", "dumpsys", "package", pkg, timeout=45)
        except ApiError as e:
            dump = ""
            if not status["installed"]:
                raise e
        info = _parse_pkg_dump(dump)
        return web.json_response({"ok": True, "evidence": {
            **status,
            **info,
            "package": pkg,
            "dump_excerpt": dump[:2500],
        }})
    except ApiError as e:
        return web.json_response({"ok": False, "code": e.code, "error": str(e)}, status=e.status)


async def package_action(request: web.Request):
    body = await request.json() if request.can_read_body else {}
    action = (body.get("action") or "").strip().lower()
    try:
        serial = await _select_serial(body.get("serial"))
        pkg = _validate_pkg(body.get("package"))
        if action in ("disable", "uninstall") and not (body.get("confirmation_id") or "").strip():
            raise ApiError("CONFIRMATION_REQUIRED", "写操作必须带 confirmation_id", 403)
        mode = (body.get("mode") or "disable-user").strip()
        if action == "disable":
            cmd = ["disable-user", "--user", "0", pkg] if mode == "disable-user" else None
            if cmd is None:
                raise ApiError("INVALID_MODE", "disable 支持 mode=disable-user")
            out = await _adb(serial, "shell", "pm", *cmd, timeout=45)
            state = await _pkg_status(serial, pkg)
            ok = state["disabled"]
            _audit(serial, "disable", pkg, mode, ok, out)
            return web.json_response({"ok": True, "result_ok": ok,
                                       "output": out.strip()[:500], "state": state})
        if action == "uninstall":
            if mode != "uninstall-user":
                raise ApiError("INVALID_MODE", "uninstall 只支持 mode=uninstall-user")
            out = await _adb(serial, "shell", "pm", "uninstall", "--user", "0", pkg,
                             timeout=45)
            state = await _pkg_status(serial, pkg)
            ok = (not state["installed"]) and ("Success" in out)
            _audit(serial, "uninstall-user", pkg, mode, ok, out)
            return web.json_response({"ok": True, "result_ok": ok,
                                       "output": out.strip()[:500], "state": state})
        if action == "enable":
            out = await _adb(serial, "shell", "pm", "enable", pkg, timeout=45)
            state = await _pkg_status(serial, pkg)
            _audit(serial, "enable", pkg, "enable", state["enabled"], out)
            return web.json_response({"ok": True, "result_ok": state["enabled"],
                                       "output": out.strip()[:500], "state": state})
        if action == "restore":
            out = await _adb(serial, "shell", "cmd", "package", "install-existing",
                             "--user", "0", pkg, timeout=45)
            state = await _pkg_status(serial, pkg)
            _audit(serial, "restore", pkg, "install-existing", state["installed"], out)
            return web.json_response({"ok": True, "result_ok": state["installed"],
                                       "output": out.strip()[:500], "state": state})
        raise ApiError("INVALID_ACTION", "action 只能是 disable/uninstall/enable/restore")
    except ApiError as e:
        return web.json_response({"ok": False, "code": e.code, "error": str(e)}, status=e.status)


async def package_status(request: web.Request):
    body = await request.json() if request.can_read_body else {}
    try:
        serial = await _select_serial(body.get("serial"))
        pkg = _validate_pkg(body.get("package"))
        return web.json_response({"ok": True, "state": await _pkg_status(serial, pkg)})
    except ApiError as e:
        return web.json_response({"ok": False, "code": e.code, "error": str(e)}, status=e.status)


@web.middleware
async def auth_middleware(request: web.Request, handler):
    token = os.getenv("ANDROID_BRIDGE_TOKEN", "").strip()
    if token and request.path != "/health":
        if request.headers.get("X-Bridge-Token") != token:
            return web.json_response({"ok": False, "code": "UNAUTHORIZED",
                                      "error": "X-Bridge-Token 不匹配"}, status=401)
    return await handler(request)


def create_app() -> web.Application:
    app = web.Application(middlewares=[auth_middleware])
    app.add_routes([
        web.get("/health", health),
        web.get("/devices", devices),
        web.post("/probe", probe),
        web.post("/observe", observe),
        web.post("/screenshot", screenshot),
        web.get("/packages", packages),
        web.post("/package/evidence", package_evidence),
        web.post("/package/action", package_action),
        web.post("/package/status", package_status),
    ])
    return app


def main():
    host = os.getenv("ANDROID_BRIDGE_HOST", "127.0.0.1")
    port = int(os.getenv("ANDROID_BRIDGE_PORT", "8099"))
    web.run_app(create_app(), host=host, port=port, print=None)


if __name__ == "__main__":
    main()
