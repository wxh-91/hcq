# -*- coding: utf-8 -*-
"""P10 运行时：长任务控制、SLO、审计证据联动测试。"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path("/home/wxh/robot")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import evidence, slo  # noqa: E402


class SloTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="hcq_gov_slo_"))
        (self.root / "config").mkdir()
        (self.root / "config" / "governance.json").write_text(json.dumps({
            "slo": {"window": 50, "min_samples": 5, "tool_success_rate_min": 0.9,
                    "p95_latency_ms_max": 1000, "gate_deny_rate_max": 0.5,
                    "alert_cooldown_seconds": 300}}), encoding="utf-8")

    def test_insufficient_samples_is_not_health_claim(self):
        r = slo.evaluate_slo(self.root)
        self.assertEqual(r["status"], "insufficient_samples")
        self.assertFalse(r["sample_sufficient"])

    def test_breach_emits_alert_once_and_recovers(self):
        for i in range(5):
            evidence.record_outcome(tool_name="demo", status="success" if i < 3 else "error",
                                    elapsed_ms=10 + i, root=self.root)
            evidence.append_event(kind="gate_decision", action="tool_execute", decision="allow",
                                  capability="tool:demo", root=self.root)
        r = slo.evaluate_slo(self.root)
        self.assertEqual(r["status"], "breach")
        self.assertTrue(r["alert_emitted"])
        self.assertEqual(len(evidence.tail(20, root=self.root, kind="alert")), 1)
        r2 = slo.evaluate_slo(self.root)
        self.assertEqual(r2["status"], "breach")
        self.assertFalse(r2.get("alert_emitted", False))
        self.assertEqual(len(evidence.tail(20, root=self.root, kind="alert")), 1)
        for _ in range(20):
            evidence.record_outcome(tool_name="demo", status="success", elapsed_ms=10, root=self.root)
        r3 = slo.evaluate_slo(self.root)
        self.assertEqual(r3["status"], "ok", r3)
        self.assertEqual(r3["breaches"], [])


class LongTaskControlTest(unittest.TestCase):
    def setUp(self):
        from agent_runtime import store
        self.store = store
        self.tmp = Path(tempfile.mkdtemp(prefix="hcq_gov_task_"))
        self._old = (store.DB_DIR, store.DB_PATH)
        store.DB_DIR = str(self.tmp / "agent_runtime")
        store.DB_PATH = str(self.tmp / "agent_runtime" / "agent.db")
        store.init()

    def tearDown(self):
        self.store.DB_DIR, self.store.DB_PATH = self._old
        try:
            self.store.init()
        except Exception:
            pass

    def _new_task(self, status="running"):
        tid = "task-test-%d" % int(time.time() * 1000000)
        self.store.create_task(tid, session_id="s-" + tid, user_id="u1", model="m", goal="g", title="t")
        self.store.update_task(tid, status=status)
        self.store.add_subtasks(tid, [{"id": "s1", "title": "步骤1", "goal": "g", "capability": "analysis",
                                       "depends_on": [], "evidence": "", "on_fail": ""}])
        return tid

    def test_store_control_state(self):
        tid = self._new_task()
        c = self.store.request_control(tid, "pause", requested_by="u1", reason="check")
        self.assertEqual(c["desired"], "pause")
        self.assertEqual(c["effective"], "running")
        c = self.store.set_control_effective(tid, "paused")
        self.assertEqual(c["effective"], "paused")
        st = self.store.state(tid)
        self.assertEqual(st["control"]["desired"], "pause")
        c = self.store.reset_control_for_resume(tid)
        self.assertEqual(c["desired"], "run")
        self.assertEqual(c["effective"], "running")
        with self.assertRaises(ValueError):
            self.store.request_control(tid, "explode")

    def test_boundary_pause_resume_cancel_takeover(self):
        from agent_runtime import control

        async def scenario():
            tid = self._new_task()
            self.store.request_control(tid, "pause", requested_by="u1", reason="pause")
            waiter = asyncio.create_task(control.control_boundary(tid))
            await asyncio.sleep(0.05)
            self.assertFalse(waiter.done())
            self.assertEqual(self.store.get_task(tid)["status"], "paused")
            self.assertEqual(self.store.get_control(tid)["effective"], "paused")
            self.store.request_control(tid, "run", requested_by="u1", reason="resume")
            await asyncio.wait_for(waiter, timeout=2)
            self.assertEqual(self.store.get_task(tid)["status"], "running")
            self.assertEqual(self.store.get_control(tid)["effective"], "running")

            tid2 = self._new_task()
            self.store.request_control(tid2, "cancel", requested_by="u1", reason="stop")
            with self.assertRaises(control.TaskCancelled):
                await control.control_boundary(tid2)
            self.assertEqual(self.store.get_task(tid2)["status"], "cancelled")
            self.assertEqual(self.store.get_control(tid2)["effective"], "cancelled")

            tid3 = self._new_task()
            self.store.request_control(tid3, "takeover", requested_by="u1", reason="human")
            with self.assertRaises(control.TaskTakeover):
                await control.control_boundary(tid3)
            self.assertEqual(self.store.get_task(tid3)["status"], "awaiting_human")
            self.assertEqual(self.store.get_control(tid3)["effective"], "awaiting_human")

        asyncio.run(scenario())

    def test_inactive_control_and_resume_requires_takeover_release(self):
        from agent_runtime import control, orchestrator

        async def scenario():
            tid = self._new_task(status="running")
            r = await control.request_task_control(tid, "cancel", requested_by="u1", reason="cancel")
            self.assertTrue(r["ok"])
            self.assertTrue(r["applied"])
            self.assertEqual(self.store.get_task(tid)["status"], "cancelled")

            tid2 = self._new_task(status="awaiting_human")
            self.store.request_control(tid2, "takeover", requested_by="u1", reason="human")
            self.store.set_control_effective(tid2, "awaiting_human", desired="takeover")
            self.store.update_subtask(tid2, "s1", status="success", output="done")
            res = await orchestrator.resume_agent_task(tid2)
            self.assertFalse(res["ok"])
            self.assertEqual(res.get("error"), "TAKEOVER_ACTIVE")
            old_sum = orchestrator._summarize

            async def fake_sum(**kwargs):
                return "恢复完成"
            orchestrator._summarize = fake_sum
            try:
                res2 = await orchestrator.resume_agent_task(tid2, release_takeover=True,
                                                            requested_by="local-admin")
            finally:
                orchestrator._summarize = old_sum
            self.assertTrue(res2.get("ok"), res2)
            self.assertEqual(res2.get("status"), "done")
            self.assertEqual(self.store.get_task(tid2)["status"], "done")
            self.assertEqual(self.store.get_control(tid2)["effective"], "running")

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main(verbosity=2)