# -*- coding: utf-8 -*-
"""Local engine service (venv314).

The legacy backend (3.10) never imports this package: it POSTs to /turn or
/shadow over 127.0.0.1. That keeps the two dependency worlds apart.

    .venv314/bin/python -m hcq_engine.service --port 8091
"""
import argparse
import asyncio
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config

LOOP = asyncio.new_event_loop()
threading.Thread(target=LOOP.run_forever, daemon=True, name="engine-loop").start()

_STATE = {"pipeline": None, "saver": None}
_LOCK = None


def _lock() -> asyncio.Lock:
    global _LOCK
    if _LOCK is None:
        _LOCK = asyncio.Lock()
    return _LOCK


async def _pipeline():
    if _STATE["pipeline"] is None:
        from .build import build

        checkpoint = str(config.rpath("ENGINE_CHECKPOINT", "workspace/engine/checkpoints.db"))
        pipeline, saver = await build(checkpoint)
        _STATE["pipeline"] = pipeline
        _STATE["saver"] = saver
    return _STATE["pipeline"]


def _new_turn_id() -> str:
    return "turn-" + uuid.uuid4().hex[:10]


def _context(payload: dict, turn_id: str, source: str) -> dict:
    return {
        "session_id": str(payload.get("session_id") or payload.get("thread") or "engine"),
        "turn_id": turn_id,
        "user_id": str(payload.get("user_id") or "local-admin"),
        "role": str(payload.get("role") or ""),
        "max_rounds": int(payload.get("max_rounds") or config.get("ENGINE_MAX_ROUNDS", 8)),
        "allow_shell": bool(payload.get("allow_shell")),
        "source": source,
        "shadow": source == "shadow",
    }


async def _one_turn(payload: dict, source: str, thread_suffix: str = "") -> dict:
    from langchain_core.messages import HumanMessage

    from .build import build as build_pipeline

    message = str(payload.get("message") or "").strip()
    if not message:
        return {"ok": False, "error": "message 不能为空"}
    thread = str(payload.get("thread") or "service") + thread_suffix
    turn_id = str(payload.get("turn_id") or _new_turn_id())
    context = _context(payload, turn_id, source)

    if source != "shadow":
        try:
            from plugins.core_utils.correlation import set_current
            set_current(session_id=context["session_id"], user_id=context["user_id"], turn_id=turn_id)
        except Exception:
            pass
        if payload.get("log_user", True):
            try:
                from plugins.core_utils.conversation_log import append as log_append
                log_append(context["session_id"], "user", message, user_id=context["user_id"],
                           source=source, scope=context["session_id"], turn_id=turn_id)
            except Exception:
                pass

    started = time.time()
    async with _lock():
        if source == "shadow":
            checkpoint = str(config.rpath("ENGINE_SHADOW_CHECKPOINT", "workspace/engine/shadow.db"))
            pipeline, saver = await build_pipeline(checkpoint)
        else:
            pipeline, saver = await _pipeline(), None
        try:
            result = await pipeline.ainvoke(
                {"messages": [HumanMessage(content=message)]},
                thread_id=thread,
                context=context,
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": "管线中止: %s" % exc, "turn_id": turn_id}
        finally:
            if saver is not None:
                await saver.close()

    elapsed = round(time.time() - started, 2)
    return {
        "ok": True,
        "reply": result.get("reply") or "",
        "trace": result.get("trace") or [],
        "turn_id": turn_id,
        "thread": thread,
        "elapsed": elapsed,
        "model": context.get("model_name"),
    }


async def run_turn(payload: dict) -> dict:
    return await _one_turn(payload, "chat")


async def _plugins_summary(reload: bool = False, only: str = "") -> dict:
    from hcq_plugins import get_host
    from hcq_plugins.paths import disabled_set

    host = await get_host()
    if reload:
        await host.reload(disabled_set(), only=only or None)
    return host.summary()


async def _shadow_job(payload: dict) -> None:
    payload = dict(payload)
    payload.setdefault("thread", "shadow")
    outcome = await _one_turn(payload, "shadow", thread_suffix=":shadow")
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "thread": payload.get("thread"),
        "session_id": payload.get("session_id"),
        "model": payload.get("model") or payload.get("engine_model"),
        "message": payload.get("message"),
        "old_reply": payload.get("old_reply"),
        "old_elapsed": payload.get("old_elapsed"),
        "old_tools": payload.get("old_tools"),
        "engine_reply": outcome.get("reply") if outcome.get("ok") else None,
        "engine_ok": bool(outcome.get("ok")),
        "engine_error": outcome.get("error"),
        "engine_elapsed": outcome.get("elapsed"),
        "trace": outcome.get("trace"),
        "turn_id": outcome.get("turn_id"),
    }
    try:
        path = config.rpath("ENGINE_SHADOW_LOG", "workspace/engine/shadow.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _shadow_now(payload: dict) -> None:
    asyncio.run_coroutine_threadsafe(_shadow_job(payload), LOOP)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音，避免污染 stdout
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
            self._send(200, {
                "ok": True,
                "mode": config.mode(),
                "model": config.get("ENGINE_MODEL"),
                "tool_host": config.get("ENGINE_TOOL_HOST"),
            })
            return
        if self.path == "/plugins":
            try:
                future = asyncio.run_coroutine_threadsafe(_plugins_summary(), LOOP)
                data = future.result(timeout=30)
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"ok": False, "error": str(exc)})
                return
            self._send(200, {"ok": True, **data})
            return
        self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        try:
            payload = self._body()
        except Exception as exc:  # noqa: BLE001
            self._send(400, {"ok": False, "error": "无效 JSON: %s" % exc})
            return

        if self.path == "/turn":
            timeout = float(config.get("ENGINE_REQUEST_TIMEOUT", 180))
            try:
                future = asyncio.run_coroutine_threadsafe(run_turn(payload), LOOP)
                result = future.result(timeout=timeout)
            except Exception as exc:  # noqa: BLE001
                self._send(504, {"ok": False, "error": "引擎超时/异常: %s" % exc})
                return
            self._send(200 if result.get("ok") else 500, result)
            return

        if self.path == "/shadow":
            try:
                _shadow_now(payload)
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"ok": False, "error": str(exc)})
                return
            self._send(202, {"ok": True, "accepted": True})
            return

        if self.path == "/plugins/reload":
            only = str(payload.get("name") or "")
            try:
                future = asyncio.run_coroutine_threadsafe(_plugins_summary(reload=True, only=only), LOOP)
                data = future.result(timeout=60)
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"ok": False, "error": str(exc)})
                return
            self._send(200, {"ok": True, **data})
            return

        self._send(404, {"ok": False, "error": "not found"})


def main() -> int:
    ap = argparse.ArgumentParser(description="HCQ graph engine service")
    ap.add_argument("--host", default=str(config.get("ENGINE_SERVICE_HOST", "127.0.0.1")))
    ap.add_argument("--port", type=int, default=8091)
    args = ap.parse_args()

    # 端口从配置里取，与 dz.py 的 ENGINE_SERVICE_URL 对应
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    try:
        boot = asyncio.run_coroutine_threadsafe(_plugins_summary(), LOOP)
        data = boot.result(timeout=60)
        print("[engine] plugins: %d loaded, %d failed"
              % (len(data.get("plugins") or []), len(data.get("failures") or [])), flush=True)
    except Exception as exc:  # noqa: BLE001
        print("[engine] plugin boot failed: %s" % exc, flush=True)
    print("[engine] listening on http://%s:%d mode=%s" % (args.host, args.port, config.mode()), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
