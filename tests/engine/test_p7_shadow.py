#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""P7 route-bucket, old-tool evidence, shadow persistence and report tests."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path("/home/wxh/robot")
SB = Path(tempfile.mkdtemp(prefix="hcq_p7_test_"))
os.environ["PROJECT_ROOT"] = str(SB)
os.environ["HCQ_ROOT"] = str(ROOT)
os.environ["HCQ_CONVERSATION_DIR"] = str(SB / "conversations")
os.environ.pop("HCQ_ENGINE_MODE", None)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(SB)

import dz
from plugins.core_utils import correlation, tool_ledger
from hcq_engine import service
from tools import shadow_report

PASS = []


def ok(name, condition, note=""):
    if not condition:
        raise AssertionError("FAIL %s %s" % (name, note))
    PASS.append(name)
    print("[PASS]", name, note)


class FakeRequest:
    headers = {}
    client = SimpleNamespace(host="127.0.0.1")

    def __init__(self, payload):
        self.payload = payload

    async def json(self):
        return dict(self.payload)


def response_json(response):
    return json.loads(bytes(response.body).decode("utf-8"))


async def test_route_buckets():
    originals = {name: getattr(dz, name) for name in (
        "_resolve_model", "ask_ai", "sanitize_output", "set_request_context",
        "clear_request_context", "_preprocess_alias",
    )}
    original_owner = dz.file_delivery.set_owner
    original_pending = dz.file_delivery.pending_markers
    original_cfg = dz._engine_cfg
    original_call = dz._engine_call
    original_queue = dz._queue_engine_shadow
    original_tail = tool_ledger.tail
    cfg = {"ENGINE_MODE": "on", "ENGINE_ON_MODELS": "", "ENGINE_ON_PREFIXES": ""}
    calls = []
    queued = []

    async def fake_ask(session_key, message, model=None):
        correlation.set_current(session_id=session_key, user_id="u", turn_id="turn-p7-route")
        return "OLD"

    async def fake_engine(path, payload, timeout):
        calls.append((path, payload))
        return {"ok": True, "reply": "ENGINE", "turn_id": payload.get("turn_id")}

    try:
        dz._resolve_model = lambda raw: {"id": "deepseek-flash-official", "model": "deepseek-v4.1-flash-1214",
                                         "kind": "api", "supports_tools": True}
        dz.ask_ai = fake_ask
        dz.sanitize_output = lambda x: x
        dz.set_request_context = lambda *a: None
        dz.clear_request_context = lambda: None
        dz._preprocess_alias = lambda x: x
        dz.file_delivery.set_owner = lambda *a: None
        dz.file_delivery.pending_markers = lambda: []
        dz._engine_cfg = lambda name, default: cfg.get(name, default)
        dz._engine_call = fake_engine
        dz._queue_engine_shadow = queued.append
        tool_ledger.tail = lambda limit=20: [
            {"turn_id": "turn-p7-route", "tool": "read_file", "status": "success", "args": {"path": "secret"}},
            {"turn_id": "other", "tool": "write_file", "status": "success"},
        ]
        req = FakeRequest({"user_id": "u", "message": "测试", "model": "deepseek-flash-official"})

        cfg.update(ENGINE_ON_MODELS="other-model")
        result = response_json(await dz._model_chat(req))
        ok("non_matching_model_stays_old", result["reply"] == "OLD" and not calls)

        cfg.update(ENGINE_ON_MODELS="deepseek-flash-official", ENGINE_ON_PREFIXES="prod:")
        result = response_json(await dz._model_chat(req))
        ok("non_matching_prefix_stays_old", result["reply"] == "OLD" and not calls)

        cfg.update(ENGINE_ON_PREFIXES="test_sandbox")
        result = response_json(await dz._model_chat(req))
        ok("matching_bucket_uses_engine", result["reply"] == "ENGINE" and len(calls) == 1)
        payload = calls[-1][1]
        ok("old_turn_and_tools_aligned", payload["turn_id"] == "turn-p7-route"
           and payload["old_tools"] == [{"tool": "read_file", "status": "success"}])
        ok("old_tool_args_not_copied", "args" not in str(payload["old_tools"]))

        cfg.update(ENGINE_MODE="shadow", ENGINE_ON_MODELS="other-model", ENGINE_ON_PREFIXES="nobody")
        result = response_json(await dz._model_chat(req))
        ok("shadow_not_limited_by_on_buckets", result["reply"] == "OLD" and len(queued) == 1)

        cfg.update(ENGINE_MODE="on", ENGINE_ON_MODELS="", ENGINE_ON_PREFIXES="")
        async def failed_engine(path, payload, timeout):
            return {"ok": False, "error": "boom"}
        dz._engine_call = failed_engine
        result = response_json(await dz._model_chat(req))
        ok("empty_buckets_global_on_and_fallback", result["reply"] == "OLD")
    finally:
        for name, value in originals.items():
            setattr(dz, name, value)
        dz.file_delivery.set_owner = original_owner
        dz.file_delivery.pending_markers = original_pending
        dz._engine_cfg = original_cfg
        dz._engine_call = original_call
        dz._queue_engine_shadow = original_queue
        tool_ledger.tail = original_tail


async def test_shadow_persistence():
    path = SB / "shadow.jsonl"
    old_one_turn = service._one_turn
    old_rpath = service.config.rpath

    async def fake_turn(payload, source, thread_suffix=""):
        return {"ok": True, "reply": "engine reply", "trace": [
            {"step": "tool", "tool": "read_file", "status": "success"},
        ], "turn_id": payload.get("turn_id"), "elapsed": 0.5}

    try:
        service._one_turn = fake_turn
        service.config.rpath = lambda name, default: path
        await service._shadow_job({
            "thread": "s", "session_id": "s", "turn_id": "turn-persist", "model": "m",
            "message": "real message", "old_reply": "old", "old_elapsed": 0.2,
            "old_tools": [{"tool": "list_dir", "status": "success"}],
        })
    finally:
        service._one_turn = old_one_turn
        service.config.rpath = old_rpath
    row = shadow_report.load(path)[0]
    ok("shadow_old_tools_persisted", row["old_tools"] == [{"tool": "list_dir", "status": "success"}]
       and row["turn_id"] == "turn-persist" and row["engine_ok"] is True)


def test_report_math():
    rows = [
        {"model": "m1", "session_id": "prod:a", "old_reply": "old", "old_elapsed": 1,
         "engine_reply": "new", "engine_elapsed": 2, "engine_error": None,
         "old_tools": [{"tool": "read_file", "status": "success"}],
         "trace": [{"step": "tool", "tool": "read_file", "status": "success"}]},
        {"model": "m1", "session_id": "prod:b", "old_reply": "old", "old_elapsed": 3,
         "engine_reply": "", "engine_elapsed": 4, "engine_error": "timeout",
         "old_tools": [{"tool": "read_file", "status": "success"}],
         "trace": [{"step": "tool", "tool": "list_dir", "status": "success"}]},
        {"model": "m2", "session_id": "dev:a", "old_reply": "请求超时", "engine_reply": "ok",
         "engine_error": None, "trace": []},
    ]
    report = shadow_report.build_report(rows, "fixture")
    m1 = next(b for b in report["buckets"] if b["bucket_type"] == "model" and b["bucket"] == "m1")
    ok("report_success_error_empty", m1["samples"] == 2 and m1["engine_success_rate_pct"] == 50
       and m1["engine_error_rate_pct"] == 50 and m1["engine_empty_rate_pct"] == 50)
    ok("report_latency", m1["old_elapsed_avg_s"] == 2 and m1["engine_elapsed_avg_s"] == 3)
    ok("report_tool_set_diff", m1["tool_diff_samples"] == 1 and m1["tool_comparison_samples"] == 2
       and m1["engine_only_tools"] == ["list_dir"])
    overall = report["overall"]
    ok("missing_old_tools_not_treated_as_empty", overall["tool_comparison_samples"] == 2)
    ok("error_delta_comparable", overall["old_errors"] == 1 and overall["engine_errors"] == 1
       and overall["error_rate_abs_delta_pp"] == 0)
    ok("real_session_prefix_aggregation",
       shadow_report._session_prefix({"session_id": "private_test_sandbox_123_dsh_user-a"})
       == "private_test_sandbox_123_dsh")


async def main():
    await test_route_buckets()
    await test_shadow_persistence()
    test_report_math()
    print("ALL %d P7 CHECKS PASSED" % len(PASS))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
