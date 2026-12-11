# -*- coding: utf-8 -*-
"""Legacy tool host (runs in venv310).

Exposes the existing 78-tool registry over 127.0.0.1 so the graph engine
(venv314) can use it without importing this dependency-heavy process.

    venv310/bin/python hcq_toolhost.py --port 8090

Endpoints:
    GET  /health   -> {ok, tools}
    GET  /tools    -> {ok, tools:[{name, description, parameters, ...}]}
    POST /call     -> {ok, content, elapsed, status}
"""
import argparse
import asyncio
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import admin

ADMIN_SENDER = "1556998894"  # 主管理员：只读工具据此通过权限判定
TOOLS = admin.TOOLS


def _parameters(raw) -> dict:
    """schema_json 可能是 OpenAI function 定义字符串、dict，或空对象。"""
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw or "{}")
        except Exception:
            data = {}
    if not isinstance(data, dict):
        return {"type": "object", "properties": {}}
    fn = data.get("function")
    if isinstance(fn, dict) and isinstance(fn.get("parameters"), dict):
        return fn["parameters"]
    if data.get("type") == "object" and "properties" in data:
        return data
    return {"type": "object", "properties": {}}


def _manifest() -> list:
    rows = []
    for name, info in TOOLS.items():
        if not isinstance(info, dict):
            continue
        if not info.get("is_active", True):
            continue
        rows.append({
            "name": name,
            "description": info.get("description") or name,
            "parameters": _parameters(info.get("schema_json")),
            "category": info.get("category") or "",
            "is_danger": bool(info.get("is_danger")),
            "need_confirm": bool(info.get("need_confirm")),
        })
    rows.sort(key=lambda item: item["name"])
    return rows


MANIFEST = _manifest()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _send(self, code: int, body: dict) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"ok": True, "tools": len(MANIFEST)})
            return
        if self.path == "/tools":
            self._send(200, {"ok": True, "tools": MANIFEST})
            return
        self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        if self.path != "/call":
            self._send(404, {"ok": False, "error": "not found"})
            return
        try:
            payload = self._body()
        except Exception as exc:  # noqa: BLE001
            self._send(400, {"ok": False, "error": "无效 JSON: %s" % exc})
            return

        name = str(payload.get("name") or "")
        args = payload.get("args") or {}
        sender = str(payload.get("sender_id") or ADMIN_SENDER)
        if name not in TOOLS:
            self._send(200, {"ok": False, "error": "未知工具: %s" % name})
            return

        started = time.time()
        try:
            content = asyncio.run(admin.execute_tool_directly(name, args, sender))
            status = "success"
        except Exception as exc:  # noqa: BLE001
            content = "工具异常: %s" % exc
            status = "error"
        elapsed = round(time.time() - started, 3)
        self._send(200, {
            "ok": status == "success",
            "content": "" if content is None else str(content),
            "status": status,
            "elapsed": elapsed,
        })


def main() -> int:
    ap = argparse.ArgumentParser(description="Legacy tool host for the graph engine")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8090)
    args = ap.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print("[toolhost] %d tools on http://%s:%d" % (len(MANIFEST), args.host, args.port), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
