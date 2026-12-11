# -*- coding: utf-8 -*-
"""HCQ Sentinel PC inbox (aiohttp, default 0.0.0.0:8098).

Endpoints
  GET  /health          liveness + event count
  GET  /rules           rules snapshot for the phone
  POST /events          phone event ingest
  GET  /events/recent   white-box event feed
  POST /actions         action receipt from the phone

Auth: set HCQ_SENTINEL_TOKEN and send X-Sentinel-Token.  Empty token means
LAN-only convenience mode; bind to 127.0.0.1 if you do not trust the LAN.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Dict, List

from aiohttp import web

from plugins.core_utils.butler import events as butler_events
from plugins.core_utils.butler import memory as butler_memory

from .rules import ALLOWED_KINDS, RULES_VERSION, evaluate_event, rules_snapshot

logger = logging.getLogger("hcq.sentinel")

TOKEN = os.getenv("HCQ_SENTINEL_TOKEN", "").strip()
WATCHLIST = [x.strip() for x in os.getenv("HCQ_SENTINEL_WATCHLIST", "").split(",") if x.strip()]
MAX_BODY = 1024 * 1024


def _payload(body: Dict[str, Any]) -> Dict[str, Any]:
    value = body.get("payload")
    if isinstance(value, dict):
        return value
    if value is None:
        return {}
    return {"value": str(value)[:2000]}


async def health(request: web.Request) -> web.Response:
    try:
        stats = butler_memory.stats()
    except Exception:
        stats = {}
    return web.json_response({
        "ok": True,
        "service": "hcq-sentinel",
        "rules_version": RULES_VERSION,
        "stats": stats,
        "ts": int(time.time()),
    })


async def rules(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "rules": rules_snapshot(WATCHLIST)})


async def ingest_event(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "body must be object"}, status=400)

    kind = str(body.get("kind") or "").strip()
    if kind not in ALLOWED_KINDS:
        return web.json_response({"ok": False, "error": "unsupported kind"}, status=400)
    source = str(body.get("source") or "mobile").strip()[:80] or "mobile"
    payload = _payload(body)
    if len(json.dumps(payload, ensure_ascii=False)) > 128 * 1024:
        return web.json_response({"ok": False, "error": "payload too large"}, status=413)

    advice = evaluate_event({"kind": kind, "payload": payload}, WATCHLIST)
    try:
        stored = butler_events.emit_event(source=source, kind=kind, payload=payload)
    except Exception as exc:
        logger.error("event store failed: %s", exc, exc_info=True)
        return web.json_response({"ok": False, "error": "event store failed"}, status=500)
    return web.json_response({"ok": True, "event_id": stored.get("id"), "advice": advice})


async def recent_events(request: web.Request) -> web.Response:
    try:
        limit = max(1, min(int(request.query.get("limit", "50")), 500))
        min_salience = max(0.0, min(float(request.query.get("min_salience", "0")), 1.0))
    except ValueError:
        return web.json_response({"ok": False, "error": "bad numeric query"}, status=400)
    try:
        items = butler_events.recent_events(limit=limit, min_salience=min_salience)
    except Exception as exc:
        logger.error("event query failed: %s", exc, exc_info=True)
        return web.json_response({"ok": False, "error": "event query failed"}, status=500)
    return web.json_response({"ok": True, "count": len(items), "events": items})


async def action_receipt(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "body must be object"}, status=400)
    payload = _payload(body)
    payload["receipt"] = True
    try:
        stored = butler_events.emit_event(source="mobile:action", kind="action", payload=payload)
    except Exception as exc:
        logger.error("action store failed: %s", exc, exc_info=True)
        return web.json_response({"ok": False, "error": "action store failed"}, status=500)
    return web.json_response({"ok": True, "event_id": stored.get("id")})


@web.middleware
async def auth_middleware(request: web.Request, handler):
    if TOKEN and request.path != "/health":
        if request.headers.get("X-Sentinel-Token") != TOKEN:
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    return await handler(request)


def create_app() -> web.Application:
    app = web.Application(middlewares=[auth_middleware], client_max_size=MAX_BODY)
    app.add_routes([
        web.get("/health", health),
        web.get("/rules", rules),
        web.post("/events", ingest_event),
        web.get("/events/recent", recent_events),
        web.post("/actions", action_receipt),
    ])
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    host = os.getenv("HCQ_SENTINEL_HOST", "0.0.0.0")
    port = int(os.getenv("HCQ_SENTINEL_PORT", "8098"))
    logger.info("HCQ Sentinel listening on %s:%s (auth=%s)", host, port, bool(TOKEN))
    web.run_app(create_app(), host=host, port=port, print=None)


if __name__ == "__main__":
    main()
