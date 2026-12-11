import asyncio
from agent_runtime import orchestrator, store

async def fake_plan(goal, *, fallback_model, reasons=""):
    return {"plan": {"task_name": "自检编排", "subtasks": [
        {"id": "s1", "title": "第一步", "goal": "A", "capability": "auto", "depends_on": []},
        {"id": "s2", "title": "第二步", "goal": "B", "capability": "auto", "depends_on": ["s1"]},
    ]}, "model": "fake", "reasoning": "", "fallback": False}

async def fake_worker(**kw):
    await asyncio.sleep(0.05)
    sid = kw["sub"]["id"]
    return {"id": sid, "title": kw["sub"]["title"], "status": "success",
            "output": "done-" + sid, "error": "", "worker_id": "w"}

async def fake_sum(**kw):
    return "总结:" + ",".join(r["id"] + ":" + r["status"] for r in kw["results"])

orchestrator.make_plan = fake_plan
orchestrator.run_worker = fake_worker
orchestrator._summarize = fake_sum

async def main():
    r = await orchestrator.run_agent_task(
        goal="自检一个需要两步的任务，先做第一步再第二步，输出报告",
        user_id="u", session_id="s", model="deepseek-v4.1-flash-1017",
        score=5, reasons="test")
    print("RESULT", r["status"], r["reply"], r["task_id"])
    print("STATE", [(s["sub_id"], s["status"], s["output"]) for s in store.get_subtasks(r["task_id"])])
    print("EVENTS", [(e["kind"], e["summary"]) for e in store.get_events(r["task_id"], 20)])

asyncio.run(main())
