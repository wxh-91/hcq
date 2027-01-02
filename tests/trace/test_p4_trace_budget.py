#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Deterministic P4 trace/tree/token-budget checks; no network or real LLM."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path("/home/wxh/robot")
SB = Path(tempfile.mkdtemp(prefix="hcq_p4_test_"))
_ENV_KEYS = ("PROJECT_ROOT", "HCQ_TRACE_DIR", "HCQ_AGENT_TOKEN_BUDGET")
_OLD_ENV = {k: os.environ.get(k) for k in _ENV_KEYS}
os.environ["PROJECT_ROOT"] = str(SB)
os.environ["HCQ_TRACE_DIR"] = str(SB / "workspace" / "traces")
os.environ["HCQ_AGENT_TOKEN_BUDGET"] = "10"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 只在导入时注入沙盒环境（让 store/trace 在导入期捕获 SB 根路径），
# 导入完立即恢复，避免 pytest 收集期污染其他测试模块。
try:
    from plugins.core_utils import correlation, trace
    from agent_runtime import config, orchestrator, store
    from tools import trace_report
    # 其他测试可能更早导入 trace；显式把落盘根目录钉到本用例沙盒 SB。
    trace._ROOT = str(SB)
finally:
    for _k, _v in _OLD_ENV.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v

PASS = []


def ok(name: str, condition: bool, note: str = "") -> None:
    if not condition:
        raise AssertionError("FAIL %s %s" % (name, note))
    PASS.append(name)
    print("[PASS]", name, note)


def make_tree(turn_id: str) -> None:
    correlation.set_current(session_id="s-" + turn_id, user_id="u", turn_id=turn_id)
    with trace.token_budget(100):
        with trace.span("turn", "ask_ai"):
            with trace.span("agent_task", "run_agent_task", task_id="task-" + turn_id):
                with trace.span("llm_call", "chat_completion", model="fake") as sp:
                    sp.attrs.update(tokens_in=7, tokens_out=5, channel="fake")
                with trace.span("tool_call", "read_file", tool="read_file", status="success"):
                    pass
            ok("budget_accumulates_" + turn_id, trace.token_usage()["total"] == 12)


def test_trees() -> None:
    # trace 模块在收集期已捕获 SB 作为根目录，其他测试执行时产生的 span
    # 也可能落到同一目录；先清空本用例的 trace 文件再只统计这三棵树。
    trace_dir = SB / "workspace" / "traces"
    if trace_dir.exists():
        for path in trace_dir.glob("*.jsonl"):
            path.unlink()
    for i in range(3):
        make_tree("turn-p4-%d" % i)
    spans = trace_report._traces(SB, "")
    ok("three_trace_ids", len({s["trace_id"] for s in spans}) == 3)
    for i in range(3):
        turn_id = "turn-p4-%d" % i
        tree = trace_report.call_tree(spans, turn_id)
        ok("complete_tree_" + turn_id,
           all(x in tree for x in ("turn/ask_ai", "agent_task/run_agent_task",
                                   "llm_call/chat_completion", "tool_call/read_file", "tokens=7+5")))
    by_name = {s["kind"] + "/" + s["name"]: s for s in spans if s["trace_id"] == "turn-p4-0"}
    ok("parent_links", by_name["agent_task/run_agent_task"]["parent_id"] == by_name["turn/ask_ai"]["span_id"]
       and by_name["llm_call/chat_completion"]["parent_id"] == by_name["agent_task/run_agent_task"]["span_id"])
    report = trace_report.build_report(SB, "")
    ok("token_report", report["tokens"]["tokens_total"] == 36, str(report["tokens"]))


async def test_budget_gate() -> None:
    async def fake_plan(goal, *, fallback_model, reasons="", context_digest=""):
        return {"plan": {"task_name": "预算测试", "subtasks": [
            {"id": "s1", "title": "第一步", "goal": "先执行", "capability": "analysis",
             "depends_on": [], "evidence": "", "on_fail": "上报"},
            {"id": "s2", "title": "第二步", "goal": "不应启动", "capability": "analysis",
             "depends_on": [], "evidence": "", "on_fail": "上报"},
        ]}, "model": "fake", "fallback": False}

    calls = []
    summary_calls = []

    async def fake_worker(*, task_id, sub, **kwargs):
        calls.append(sub["id"])
        with trace.span("llm_call", "chat_completion", model="fake") as sp:
            sp.attrs.update(tokens_in=7, tokens_out=6)
        return {"id": sub["id"], "title": sub["title"], "status": "success",
                "output": "已完成", "error": "", "error_type": ""}

    async def forbidden_summary(**kwargs):
        summary_calls.append(1)
        return "不应调用"

    old_plan, old_worker = orchestrator._call_make_plan, orchestrator.run_worker
    old_summary = orchestrator._summarize_impl
    old_workers, old_budget = config.MAX_CONCURRENT_WORKERS, config.TOKEN_BUDGET
    orchestrator._call_make_plan = fake_plan
    orchestrator.run_worker = fake_worker
    orchestrator._summarize_impl = forbidden_summary
    config.MAX_CONCURRENT_WORKERS = 1
    config.TOKEN_BUDGET = 10
    try:
        correlation.set_current(session_id="budget-session", user_id="u", turn_id="turn-budget")
        result = await orchestrator.run_agent_task(
            goal="验证 token 预算", user_id="u", session_id="budget-session", model="fake",
        )
    finally:
        orchestrator._call_make_plan = old_plan
        orchestrator.run_worker = old_worker
        orchestrator._summarize_impl = old_summary
        config.MAX_CONCURRENT_WORKERS = old_workers
        config.TOKEN_BUDGET = old_budget
    subs = {s["sub_id"]: s for s in store.get_subtasks(result["task_id"])}
    task = store.get_task(result["task_id"])
    ok("only_first_worker_started", calls == ["s1"], str(calls))
    ok("second_skipped_budget", subs["s2"]["status"] == "skipped"
       and subs["s2"]["error_type"] == "budget_exhausted")
    ok("summary_not_called_after_budget", not summary_calls)
    ok("summary_explains_budget", "token 预算耗尽" in result["reply"])
    ok("task_token_meta", task["meta"]["token_usage"]["total"] == 13,
       str(task["meta"].get("token_usage")))
    tree = trace_report.call_tree(trace_report._traces(SB, ""), "turn-budget")
    ok("budget_tree_has_plan_and_summary", "plan/make_plan" in tree and "summarize/agent_summary" in tree)


async def main() -> int:
    test_trees()
    await test_budget_gate()
    print("ALL %d P4 CHECKS PASSED" % len(PASS))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
