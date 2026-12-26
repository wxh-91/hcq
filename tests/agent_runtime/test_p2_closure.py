# -*- coding: utf-8 -*-
"""P0/P2 long-task orchestration regression tests (deterministic, no LLM).

Run: PYTHONPATH=/home/wxh/robot venv310/bin/python tests/agent_runtime/test_p2_closure.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import pathlib
import tempfile
import time
from pathlib import Path

ROOT = Path("/home/wxh/robot")
SB = Path(tempfile.mkdtemp(prefix="hcq_p2_test_"))
os.environ["PROJECT_ROOT"] = str(SB)
os.environ["HCQ_CONVERSATION_DIR"] = str(SB / "conversations")
os.environ.setdefault("HCQ_AGENT_MAX_WORKER_STEPS", "6")
os.environ.setdefault("HCQ_AGENT_LOOP_LIMIT", "3")
os.environ.setdefault("HCQ_AGENT_MAX_REPLANS", "2")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(str(SB))

import admin
import ai
from agent_runtime import orchestrator, planner, store, worker

PASS = []


def ok(name, cond, note=""):
    if not cond:
        raise AssertionError("FAIL %s %s" % (name, note))
    PASS.append(name)
    print("[PASS]", name, note)


async def fake_plan(goal, *, fallback_model, reasons="", context_digest=""):
    return {"plan": {"task_name": "测试任务", "subtasks": [
        {"id": "s1", "title": "第一步", "goal": goal, "capability": "analysis",
         "depends_on": [], "evidence": "见到结果 A", "on_fail": "上报"},
    ]}, "model": "fake", "reasoning": "", "fallback": False}


async def fake_summarize(*, title, goal, results, final_model):
    rows = ["；".join("%s:%s:%s" % (r["id"], r["status"], r.get("error_type")) for r in results)]
    return "总结：" + " ".join(rows)


async def test_self_declared_unmet():
    events = []
    monkey = None
    async def fake_call_tools(model, messages, schemas, timeout=60):
        return "未达成：找不到目标文件，无法确认消息数。", [], ""
    orig = worker.call_tools
    worker.call_tools = fake_call_tools
    try:
        res = await worker.run_worker(task_id="task-unmet-1", sub={
            "id": "s1", "title": "核实", "goal": "找文件", "capability": "analysis",
            "evidence": "", "on_fail": "上报",
        }, prior="", user_id="u", capability="analysis", fallback_model="fake")
    finally:
        worker.call_tools = orig
    ok("self_declared_unmet_partial", res["status"] == "partial" and res["error_type"] == "evidence_missing",
       str(res["status"]) + "/" + res["error_type"])


async def test_loop_detection():
    calls = {"n": 0}
    async def fake_call_tools(model, messages, schemas, timeout=60):
        calls["n"] += 1
        return "", [{"id": "c%d" % calls["n"], "function": {"name": "read_file", "arguments": json.dumps({"filepath": "missing.txt"})}}], ""
    async def fake_exec(name, args, user_id):
        return "这里没有该文件"
    orig_ct, orig_ex = worker.call_tools, admin.execute_tool_directly
    worker.call_tools, admin.execute_tool_directly = fake_call_tools, fake_exec
    try:
        res = await worker.run_worker(task_id="task-loop-1", sub={
            "id": "s1", "title": "读文件", "goal": "读 missing.txt", "capability": "analysis",
            "evidence": "", "on_fail": "上报",
        }, prior="", user_id="u", capability="analysis", fallback_model="fake")
    finally:
        worker.call_tools, admin.execute_tool_directly = orig_ct, orig_ex
    ok("loop_detection", res["status"] == "failed" and res["error_type"] == "loop",
       "status=%s type=%s steps=%d executed=%d" % (res["status"], res["error_type"],
                                                    calls["n"], 0))
    ok("loop_limited_calls", calls["n"] <= 5, "llm_steps=%d" % calls["n"])


async def test_context_and_singleflight():
    seen = {"planner_ctx": None, "worker_ctx": None, "worker_calls": 0}

    async def plan_cap(goal, *, fallback_model, reasons="", context_digest=""):
        seen["planner_ctx"] = context_digest
        return await fake_plan(goal, fallback_model=fallback_model, reasons=reasons, context_digest=context_digest)

    async def slow_worker(*, task_id, sub, prior, user_id, capability, fallback_model, context_digest=""):
        seen["worker_calls"] += 1
        seen["worker_ctx"] = context_digest
        await asyncio.sleep(0.25)
        return {"id": sub["id"], "title": sub["title"], "status": "success",
                "output": "完成 A", "error": "", "error_type": ""}

    orig = (orchestrator.make_plan, orchestrator.run_worker, orchestrator._summarize)
    orchestrator.make_plan, orchestrator.run_worker, orchestrator._summarize = plan_cap, slow_worker, fake_summarize
    try:
        hist = [{"role": "user", "content": "那再帮我抓取一下2026年12月17日的聊天记录"},
                {"role": "assistant", "content": "已导出 0 条，文件：workspace/exports/qq_chat/旧文件.txt"}]
        t1 = asyncio.create_task(orchestrator.run_agent_task(
            goal="我修好了，现在再试一试", user_id="u1", session_id="sess-A", model="fake",
            history=hist))
        await asyncio.sleep(0.05)
        r2 = await orchestrator.run_agent_task(goal="我修好了，现在再试一试", user_id="u1",
                                               session_id="sess-A", model="fake", history=hist)
        r1 = await t1
    finally:
        (orchestrator.make_plan, orchestrator.run_worker, orchestrator._summarize) = orig
    ok("context_injected_planner", bool(seen["planner_ctx"]) and "旧文件.txt" in seen["planner_ctx"])
    ok("context_injected_worker", bool(seen["worker_ctx"]) and "旧文件.txt" in seen["worker_ctx"])
    ok("singleflight_duplicate", r2.get("status") == "duplicate" and seen["worker_calls"] == 1,
       "r2=%s worker_calls=%d" % (r2.get("status"), seen["worker_calls"]))
    ok("singleflight_first_done", r1.get("status") == "done", str(r1.get("status")))
    ok("history_digest_shape", "用户：" in orchestrator._history_digest(hist))


async def test_replan():
    replan_calls = {"n": 0}
    worker_calls = []

    async def w(*, task_id, sub, prior, user_id, capability, fallback_model, context_digest=""):
        worker_calls.append(sub["id"])
        if sub["id"] == "s1":
            return {"id": "s1", "title": "第一步", "status": "partial", "output": "未达成：无法读取",
                    "error": "模型自述未达成", "error_type": "evidence_missing"}
        return {"id": sub["id"], "title": sub["title"], "status": "success", "output": "完成 B",
                "error": "", "error_type": ""}

    async def rp(goal, *, results, failed, replan_count, fallback_model, context_digest="",
                 done_ids=None, budget=4):
        replan_calls["n"] += 1
        return {"subtasks": [{"id": "r1_s1", "title": "换路径重试", "goal": "换一条路径核实",
                              "capability": "analysis", "depends_on": [], "evidence": "见到结果 B",
                              "on_fail": "上报"}], "model": "fake", "fallback": False, "task_name": ""}

    orig = (orchestrator.make_plan, orchestrator.run_worker, orchestrator._summarize, orchestrator.replan)
    orchestrator.make_plan, orchestrator.run_worker, orchestrator._summarize, orchestrator.replan = (
        fake_plan, w, fake_summarize, rp)
    try:
        r = await orchestrator.run_agent_task(goal="测试重规划", user_id="u2", session_id="sess-B", model="fake")
    finally:
        (orchestrator.make_plan, orchestrator.run_worker, orchestrator._summarize, orchestrator.replan) = orig
    ok("replan_invoked", replan_calls["n"] == 1, "n=%d" % replan_calls["n"])
    ok("replan_subtask_ran", "r1_s1" in worker_calls, str(worker_calls))
    ok("replan_task_partial_overall", r.get("status") == "partial", str(r.get("status")))
    task = store.get_task(r["task_id"])
    subs = {s["sub_id"]: s for s in store.get_subtasks(r["task_id"])}
    ok("replan_meta_count", (task.get("meta") or {}).get("replan_count") == 1, str(task.get("meta")))
    ok("checkpoint_json_written", bool(subs["s1"].get("checkpoint_json")) and "error_type" in subs["s1"]["checkpoint_json"],
       str(subs["s1"].get("checkpoint_json"))[:80])


async def test_resume():
    task_id = "task-resume-test"
    store.create_task(task_id, session_id="sess-C", user_id="u3", model="fake", goal="恢复测试",
                      score=5, reasons="test", title="恢复任务")
    store.add_subtasks(task_id, [
        {"id": "s1", "title": "已完成步骤", "goal": "g1", "capability": "analysis",
         "depends_on": [], "evidence": "", "on_fail": "上报"},
        {"id": "s2", "title": "未完成步骤", "goal": "g2", "capability": "analysis",
         "depends_on": ["s1"], "evidence": "", "on_fail": "上报"},
    ])
    store.update_subtask(task_id, "s1", status="success", output="之前已完成的结果 123",
                         finished_at="2026-12-17 22:00:00")
    store.update_subtask(task_id, "s2", status="running", started_at="2026-12-17 22:01:00")
    store.update_task(task_id, status="interrupted", error="进程被杀")

    ran = []

    async def w(*, task_id, sub, prior, user_id, capability, fallback_model, context_digest=""):
        ran.append((sub["id"], prior))
        return {"id": sub["id"], "title": sub["title"], "status": "success", "output": "续跑完成 456",
                "error": "", "error_type": ""}

    orig = (orchestrator.run_worker, orchestrator._summarize)
    orchestrator.run_worker, orchestrator._summarize = w, fake_summarize
    try:
        r = await orchestrator.resume_agent_task(task_id)
    finally:
        orchestrator.run_worker, orchestrator._summarize = orig
    ok("resume_skips_success", [x[0] for x in ran] == ["s2"], str(ran))
    ok("resume_prior_has_checkpoint", bool(ran) and "之前已完成的结果 123" in ran[0][1])
    ok("resume_done", r.get("status") == "done" and r.get("resumed") is True, str(r.get("status")))
    subs = {s["sub_id"]: s for s in store.get_subtasks(task_id)}
    ok("resume_s2_success", subs["s2"]["status"] == "success", subs["s2"]["status"])


async def test_tool_retry_once():
    attempts = {"n": 0}

    async def w(*, task_id, sub, prior, user_id, capability, fallback_model, context_digest=""):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return {"id": sub["id"], "title": sub["title"], "status": "failed", "output": "",
                    "error": "工具超时", "error_type": "timeout"}
        return {"id": sub["id"], "title": sub["title"], "status": "success", "output": "重试成功",
                "error": "", "error_type": ""}

    orig = (orchestrator.make_plan, orchestrator.run_worker, orchestrator._summarize)
    orchestrator.make_plan, orchestrator.run_worker, orchestrator._summarize = fake_plan, w, fake_summarize
    try:
        r = await orchestrator.run_agent_task(goal="测试重试", user_id="u4", session_id="sess-D", model="fake")
    finally:
        (orchestrator.make_plan, orchestrator.run_worker, orchestrator._summarize) = orig
    ok("tool_error_retry_once", attempts["n"] == 2 and r.get("status") == "done",
       "attempts=%d status=%s" % (attempts["n"], r.get("status")))


async def test_output_guard():
    from plugins.core_utils.reply_guard import guard_reply
    g1 = guard_reply('{"path":"/a/b","param":"timeout","value":30}')
    ok("guard_rewrites_evidence", "文件 `/a/b`" in g1 and "timeout" in g1 and "30" in g1 and '{"' not in g1, g1)
    g2 = guard_reply('```json\n{"file_path": "/x/y", "param_name": "retries", "value": 3}\n```')
    ok("guard_rewrites_fence", "`/x/y`" in g2 and "retries" in g2 and '{"' not in g2, g2)
    g3 = guard_reply('{"cmd": "rm -rf /", "arguments": {"target": "/"}}')
    ok("guard_danger_fallback", "系统内部处理中" in g3 and "rm -rf" not in g3, g3)
    g4 = guard_reply("token=sk-abc123456789 已轮换")
    ok("guard_keeps_owner_secret", "sk-abc123456789" in g4, g4)
    g5 = guard_reply("正常回答：文件 /a/b 中参数 timeout 的值为 30。")
    ok("guard_normal_unchanged", g5 == "正常回答：文件 /a/b 中参数 timeout 的值为 30。", g5)
    s = ai.sanitize_output('{"path":"/a/b","param":"timeout","value":30}')
    ok("sanitize_output_rewrites", "文件 `/a/b`" in s and '{"' not in s, s)
    s2 = ai.sanitize_output('{"cmd": "rm -rf /", "arguments": {"target": "/"}}')
    ok("sanitize_output_danger", "rm -rf" not in s2 and "系统内部处理中" in s2, s2)
    _demo_key = "sk-" + "a6demo1234567890abcd"
    s3 = ai.sanitize_output(f"a6API 中转站的密钥是 {_demo_key}。")
    ok("sanitize_output_allows_owner_secret", _demo_key in s3, s3)
    ok("ai_thinking_log_restored", "[思考链][" in pathlib.Path("/home/wxh/robot/ai.py").read_text(encoding="utf-8"))


async def test_thinking_visible():
    async def fake_ct(model, messages, schemas, timeout=60):
        return "完成了。", [], "我先确认一下文件路径，再读取。"
    orig = worker.call_tools
    worker.call_tools = fake_ct
    try:
        task_id = "task-think-test"
        store.create_task(task_id, session_id="sess-T", user_id="u", model="fake", goal="g", score=1, reasons="t", title="t")
        res = await worker.run_worker(task_id=task_id, sub={"id": "s1", "title": "t", "goal": "g", "capability": "analysis", "evidence": "", "on_fail": "上报"}, prior="", user_id="u", capability="analysis", fallback_model="fake")
        evs = [e for e in store.get_events(task_id, limit=50) if e.get("kind") == "thinking"]
        ok("thinking_event_visible", res["status"] == "success" and any("文件路径" in (e.get("detail") or "") for e in evs), str(evs[-1].get("detail"))[:60] if evs else "no event")
    finally:
        worker.call_tools = orig


async def main():
    await test_self_declared_unmet()
    await test_loop_detection()
    await test_context_and_singleflight()
    await test_replan()
    await test_resume()
    await test_tool_retry_once()
    await test_output_guard()
    await test_thinking_visible()
    print("\nALL %d CHECKS PASSED" % len(PASS))


if __name__ == "__main__":
    asyncio.run(main())