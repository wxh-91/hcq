# -*- coding: utf-8 -*-
"""Local mock Android bridge for tests (not part of the plugin)."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SCREENSHOT = "/home/wxh/robot/tests/android_control/sample_screen.png"
DEVICE = {
    "serial": "mock-001",
    "state": "device",
    "model": "Mock Phone",
    "codename": "mock",
    "android": "15",
}
PACKAGES = {
    "com.android.systemui": {"path": "/system/priv-app/SystemUI/SystemUI.apk", "flags": " SYSTEM "},
    "com.miui.msa": {"path": "/system/priv-app/Msa/Msa.apk", "flags": " SYSTEM "},
    "com.miui.analytics": {"path": "/system/priv-app/Analytics/Analytics.apk", "flags": " SYSTEM "},
    "com.vendor.browser": {"path": "/system/priv-app/Browser/Browser.apk", "flags": " SYSTEM "},
}
STATE = {"disabled": [], "uninstalled": []}


def _pkg_item(pkg):
    return {
        "package": pkg,
        "apk_path": PACKAGES[pkg]["path"],
        "system": True,
        "installed": pkg not in STATE["uninstalled"],
        "disabled": pkg in STATE["disabled"],
        "enabled": pkg not in STATE["disabled"] and pkg not in STATE["uninstalled"],
    }


def _state(pkg):
    return {
        "package": pkg,
        "installed": pkg not in STATE["uninstalled"],
        "path": PACKAGES.get(pkg, {}).get("path"),
        "disabled": pkg in STATE["disabled"],
        "enabled": pkg not in STATE["disabled"] and pkg not in STATE["uninstalled"],
    }


class Handler(BaseHTTPRequestHandler):
    def _send(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self._send({"ok": True, "adb": "mock", "devices": 1})
        elif parsed.path == "/devices":
            self._send({"ok": True, "devices": [DEVICE]})
        elif parsed.path == "/packages":
            q = parse_qs(parsed.query)
            include_uninstalled = q.get("include_uninstalled", ["0"])[0] in ("1", "true")
            items = [_pkg_item(p) for p in PACKAGES
                     if include_uninstalled or p not in STATE["uninstalled"]]
            self._send({"ok": True, "serial": DEVICE["serial"],
                        "count": len(items), "packages": items})
        else:
            self._send({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        pkg = body.get("package")
        if self.path == "/probe":
            self._send({"ok": True, "device": {**DEVICE, "bootloader": "locked",
                                               "slot": "a", "partition": "boot"}})
        elif self.path == "/observe":
            self._send({"ok": True, "observation": {
                "serial": body.get("serial") or DEVICE["serial"],
                "mode": "android",
                "foreground": {"package": "com.android.settings",
                               "activity": ".Settings"},
                "screen": {"width": 1080, "height": 1920, "rotation": 0, "locked": False},
                "node_count": 5,
                "tree_text": "Settings\nWLAN / Connected to HCQ-Test\nBluetooth / On\n"
                             "Mobile network / 5G\nDeveloper options / USB debugging: ON",
                "vision_suggested": True,
                "screenshot_path": SCREENSHOT,
            }})
        elif self.path == "/screenshot":
            self._send({"ok": True, "path": SCREENSHOT})
        elif self.path == "/package/evidence":
            meta = PACKAGES.get(pkg, {})
            self._send({"ok": True, "evidence": {
                **_state(pkg),
                "package": pkg,
                "system": True,
                "version_name": "1.0",
                "flags": meta.get("flags", " SYSTEM "),
                "granted_permissions": ["android.permission.INTERNET"],
                "dump_excerpt": "mock",
            }})
        elif self.path == "/package/status":
            self._send({"ok": True, "state": _state(pkg)})
        elif self.path == "/package/action":
            action = (body.get("action") or "").lower()
            if pkg not in PACKAGES:
                self._send({"ok": False, "code": "PACKAGE_NOT_FOUND", "error": pkg}, 404)
                return
            protected = pkg in ("com.android.systemui",)
            if action == "disable":
                if not protected and pkg not in STATE["disabled"]:
                    STATE["disabled"].append(pkg)
                result_ok = (not protected) and pkg in STATE["disabled"]
                self._send({"ok": True, "result_ok": result_ok,
                            "output": "Package %s new state: disabled-user" % pkg,
                            "state": _state(pkg)})
            elif action == "uninstall":
                if not protected and pkg not in STATE["uninstalled"]:
                    STATE["uninstalled"].append(pkg)
                result_ok = (not protected) and pkg in STATE["uninstalled"]
                self._send({"ok": True, "result_ok": result_ok,
                            "output": "Success" if result_ok else "protected",
                            "state": _state(pkg)})
            elif action == "enable":
                STATE["disabled"] = [x for x in STATE["disabled"] if x != pkg]
                self._send({"ok": True, "result_ok": _state(pkg)["enabled"],
                            "output": "Package %s new state: enabled" % pkg,
                            "state": _state(pkg)})
            elif action == "restore":
                STATE["uninstalled"] = [x for x in STATE["uninstalled"] if x != pkg]
                self._send({"ok": True, "result_ok": _state(pkg)["installed"],
                            "output": "installed",
                            "state": _state(pkg)})
            else:
                self._send({"ok": False, "code": "INVALID_ACTION", "error": action}, 400)
        else:
            self._send({"ok": False, "error": "not found"}, 404)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 18099), Handler).serve_forever()
