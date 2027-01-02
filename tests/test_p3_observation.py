# -*- coding: utf-8 -*-
"""P3 验证口径测试：观察指标 / 观察窗口 / 最小样本量 / 回滚阈值 / 流量漂移 / 到期报告。

Run: cd /home/wxh/robot && venv310/bin/python -m unittest tests.test_p3_observation -v
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path("/home/wxh/robot")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import improvement_center as ic  # noqa: E402

FAIL_RESULT = "❌ 执行失败 (status=error, error_code=FILE_READ_FAILED) 请检查路径 [降级链路] read_file:enter"
OK_RESULT = "文件内容"


def _row(tool, status, result, ts):
    return {"ts": ts, "turn_id": "turn-x", "session_id": "s1", "tool": tool,
            "status": status, "args": {"filepath": "a.txt"}, "result": result}


class P3ObservationTest(unittest.TestCase):
    def setUp(self):
        self.sb = Path(tempfile.mkdtemp(prefix="hcq_p3_test_"))
        (self.sb / "workspace").mkdir(parents=True)
        (self.sb / "tool_center").mkdir(parents=True)
        # 实施前基线：read_file 4 次调用（2 失败 = 50%），list_dir 4 次成功；read_file 占比 50%
        rows = []
        ts = "2026-12-01T10:00:00"
        rows += [_row("read_file", "error", FAIL_RESULT, ts),
                 _row("read_file", "error", FAIL_RESULT, ts),
                 _row("read_file", "success", OK_RESULT, ts),
                 _row("read_file", "success", OK_RESULT, ts)]
        rows += [_row("list_dir", "success", OK_RESULT, ts) for _ in range(4)]
        self.ledger = self.sb / "workspace" / "tool_ledger.jsonl"
        with open(self.ledger, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

        db = sqlite3.connect(self.sb / "tool_center" / "tool_center.db")
        db.execute("CREATE TABLE tools(name TEXT, description TEXT, schema_json TEXT, params_desc_json TEXT, updated_at TEXT)")
        db.execute("INSERT INTO tools VALUES('read_file','读取指定文件内容（路径需在项目根目录下）', ?, '{}', '2026-10-25 14:53:10')",
                   (json.dumps({"type": "function", "function": {
                       "name": "read_file", "description": "读取指定文件内容（路径需在项目根目录下）",
                       "parameters": {"type": "object", "properties": {}}}}, ensure_ascii=False),))
        db.commit()
        db.close()

    def tearDown(self):
        shutil.rmtree(self.sb, ignore_errors=True)

    def _make_cycle(self):
        good = {"diagnosis": "read_file 被传了目录路径", "patch_type": "tool_description",
                "target": "read_file 的工具说明",
                "change": "在说明中明确：filepath 必须是具体文件，不能是目录；列目录用 list_dir",
                "expected_effect": "减少 FILE_READ_FAILED", "risk": "说明变长"}
        cycle = ic.run_cycle(
            self.sb,
            call_fn=lambda m, r: {"ok": True, "content": json.dumps(good, ensure_ascii=False), "usage": {}},
            validate_fn=lambda: {"ok": True, "eval": {"passed": 34, "total": 34}, "checks": []})
        self.assertTrue(cycle["ok"], cycle)
        return cycle

    def _apply(self, cycle, **kw):
        res = ic.apply_cycle(self.sb, cycle["cycle_id"], new_description="新说明：读文件，不读目录。",
                             reload=False, validate_fn=lambda: {"ok": True}, **kw)
        self.assertTrue(res["ok"], res)
        return res

    def _append_after(self, calls, fails, other_calls=0, ts=None):
        if ts is None:
            # 观察期样本必须落在 applied_at 之后；用相对当前时间生成，避免测试写死旧日期后随日期推移失效。
            ts = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")
        with open(self.ledger, "a", encoding="utf-8") as f:
            for i in range(calls):
                status = "error" if i < fails else "success"
                f.write(json.dumps(_row("read_file", status,
                                        FAIL_RESULT if status == "error" else OK_RESULT, ts),
                                   ensure_ascii=False) + "\n")
            for _ in range(other_calls):
                f.write(json.dumps(_row("list_dir", "success", OK_RESULT, ts),
                                   ensure_ascii=False) + "\n")

    def _future_epoch(self, applied_at, days=10):
        dt = datetime.strptime(applied_at, "%Y-%m-%dT%H:%M:%S") + timedelta(days=days)
        return time.mktime(dt.timetuple())

    def test_apply_binds_observation(self):
        cycle = self._make_cycle()
        res = self._apply(cycle)
        obs_summary = res.get("observation") or {}
        due_expected = ic._add_days(res["ts"][:10], 7)
        self.assertEqual(due_expected, obs_summary.get("due_at"))
        self.assertEqual(7, obs_summary.get("window_days"))
        self.assertEqual(20, obs_summary.get("min_tool_calls"))
        self.assertEqual(10.0, obs_summary.get("worse_pct"))

        out_dir = ic.improvements_dir(self.sb) / cycle["cycle_id"]
        obs = json.loads((out_dir / "observation.json").read_text(encoding="utf-8"))
        self.assertEqual("observing", obs["status"])
        self.assertEqual("read_file", obs["tool"])
        self.assertEqual("FILE_READ_FAILED", obs["error_code"])
        self.assertEqual("同簇失败数 / 该工具调用数", obs["metric"]["formula"])
        self.assertEqual(4, obs["baseline"]["tool_calls"])
        self.assertEqual(2, obs["baseline"]["cluster_failures"])
        self.assertAlmostEqual(0.5, obs["baseline"]["failure_rate"], places=4)
        self.assertAlmostEqual(50.0, obs["baseline"]["tool_share_pct"], places=1)
        self.assertEqual(due_expected, obs["window"]["due_at"])
        self.assertIn("--rollback", obs["rollback"]["condition"])
        report = (out_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("观察口径", report)
        self.assertIn("最小样本量", report)
        idx = ic.load_jsonl(ic.improvements_dir(self.sb) / "index.jsonl")
        self.assertEqual("observing", idx[0].get("observation_status"))

    def test_apply_custom_observation_params(self):
        cycle = self._make_cycle()
        res = self._apply(cycle, window_days=3, min_calls=5, worse_pct=20.0)
        obs = json.loads((ic.improvements_dir(self.sb) / cycle["cycle_id"] / "observation.json")
                         .read_text(encoding="utf-8"))
        self.assertEqual(3, obs["window"]["days"])
        self.assertEqual(5, obs["window"]["min_tool_calls"])
        self.assertEqual(20.0, obs["rollback"]["worse_pct"])
        self.assertEqual(ic._add_days(res["ts"][:10], 3), obs["window"]["due_at"])

    def test_not_due_does_not_evaluate(self):
        cycle = self._make_cycle()
        res = self._apply(cycle)
        applied = json.loads((ic.improvements_dir(self.sb) / cycle["cycle_id"] / "observation.json")
                             .read_text(encoding="utf-8"))["applied_at"]
        early = self._future_epoch(applied, days=1)
        out = ic.evaluate_due_observations(self.sb, now=early)
        self.assertEqual([], out)
        obs = json.loads((ic.improvements_dir(self.sb) / cycle["cycle_id"] / "observation.json")
                         .read_text(encoding="utf-8"))
        self.assertEqual("observing", obs["status"])
        self.assertFalse((ic.improvements_dir(self.sb) / cycle["cycle_id"] / "observation_report.md").exists())

    def test_insufficient_sample(self):
        cycle = self._make_cycle()
        res = self._apply(cycle)
        applied = res["ts"]
        self._append_after(calls=5, fails=0)
        out = ic.evaluate_due_observations(self.sb, now=self._future_epoch(applied))
        self.assertEqual(1, len(out))
        self.assertEqual("insufficient_sample", out[0]["verdict"])
        self.assertEqual("", out[0]["rollback_hint"])
        report = out[0]["report"]
        self.assertIn("样本不足", report)
        self.assertIn("暂不判定", report)

    def test_improved_and_no_traffic_drift(self):
        cycle = self._make_cycle()
        res = self._apply(cycle)
        applied = res["ts"]
        # 实施后 read_file 20 次 2 失败（10% < 50%）；list_dir 20 次，read_file 占比仍 50%
        self._append_after(calls=20, fails=2, other_calls=20)
        out = ic.evaluate_due_observations(self.sb, now=self._future_epoch(applied))
        self.assertEqual(1, len(out))
        r = out[0]["observation"]["result"]
        self.assertEqual("improved", r["verdict"])
        self.assertFalse(r["traffic_drift"])
        self.assertIn("说明生效", r["attribution"])
        self.assertEqual("", r["rollback_hint"])
        obs = json.loads((ic.improvements_dir(self.sb) / cycle["cycle_id"] / "observation.json")
                         .read_text(encoding="utf-8"))
        self.assertEqual("evaluated", obs["status"])
        self.assertTrue((ic.improvements_dir(self.sb) / cycle["cycle_id"] / "observation_report.md").exists())
        idx = ic.load_jsonl(ic.improvements_dir(self.sb) / "index.jsonl")
        self.assertEqual("improved", idx[0].get("observation_verdict"))
        # 已评估过的不重复评估
        out2 = ic.evaluate_due_observations(self.sb, now=self._future_epoch(applied, days=20))
        self.assertEqual([], out2)

    def test_worse_recommends_rollback(self):
        cycle = self._make_cycle()
        res = self._apply(cycle)
        applied = res["ts"]
        self._append_after(calls=20, fails=15, other_calls=20)  # 75% > 50%*1.1=55%
        out = ic.evaluate_due_observations(self.sb, now=self._future_epoch(applied))
        r = out[0]["observation"]["result"]
        self.assertEqual("worse_recommend_rollback", r["verdict"])
        self.assertIn("--rollback", r["rollback_hint"])
        self.assertIn(cycle["cycle_id"], r["rollback_hint"])
        self.assertIn("变差", r["verdict_text"])
        self.assertIn("建议回滚命令", out[0]["report"])

    def test_traffic_drift_flagged(self):
        cycle = self._make_cycle()
        res = self._apply(cycle)
        applied = res["ts"]
        # read_file 20 次 0 失败，但 list_dir 80 次 -> read_file 占比 20% vs 基线 50%，漂移 -30pp
        self._append_after(calls=20, fails=0, other_calls=80)
        out = ic.evaluate_due_observations(self.sb, now=self._future_epoch(applied))
        r = out[0]["observation"]["result"]
        self.assertEqual("improved", r["verdict"])
        self.assertTrue(r["traffic_drift"])
        self.assertIn("流量结构漂移", r["attribution"])
        self.assertIn("不能全部归因于说明生效", r["attribution"])
        self.assertAlmostEqual(-30.0, r["traffic_share_delta_pp"], places=1)

    def test_rollback_cancels_observing(self):
        cycle = self._make_cycle()
        self._apply(cycle)
        rb = ic.rollback_cycle(self.sb, cycle["cycle_id"], reload=False)
        self.assertTrue(rb["ok"], rb)
        obs = json.loads((ic.improvements_dir(self.sb) / cycle["cycle_id"] / "observation.json")
                         .read_text(encoding="utf-8"))
        self.assertEqual("cancelled", obs["status"])
        idx = ic.load_jsonl(ic.improvements_dir(self.sb) / "index.jsonl")
        self.assertEqual("cancelled", idx[0].get("observation_status"))

    def test_list_observations_backfills_missing_observation(self):
        cycle = self._make_cycle()
        self._apply(cycle)
        out_dir = ic.improvements_dir(self.sb) / cycle["cycle_id"]
        (out_dir / "observation.json").unlink()
        rows = ic.list_observations(self.sb)
        self.assertEqual(1, len(rows))
        self.assertEqual("observing", rows[0]["status"])
        self.assertTrue((out_dir / "observation.json").exists())

    def test_baseline_includes_observations(self):
        cycle = self._make_cycle()
        self._apply(cycle)
        baseline = ic.build_baseline(self.sb)
        self.assertEqual(1, len(baseline.get("observations") or []))
        md = ic.render_baseline_markdown(baseline)
        self.assertIn("观察项", md)
        self.assertIn(cycle["cycle_id"], md)

    def test_snapshot_before_and_after_boundaries(self):
        ledger = [
            _row("read_file", "error", FAIL_RESULT, "2026-12-01T10:00:00"),
            _row("read_file", "success", OK_RESULT, "2026-12-02T10:00:00"),
            _row("list_dir", "success", OK_RESULT, "2026-12-02T10:00:00"),
        ]
        before = ic.observation_snapshot(ledger, "read_file", "FILE_READ_FAILED",
                                         before_ts="2026-12-02T00:00:00")
        self.assertEqual((1, 1), (before["tool_calls"], before["cluster_failures"]))
        after = ic.observation_snapshot(ledger, "read_file", "FILE_READ_FAILED",
                                        since_ts="2026-12-02T00:00:00")
        self.assertEqual((1, 0), (after["tool_calls"], after["cluster_failures"]))
        self.assertEqual(0, after["cluster_failures"])


if __name__ == "__main__":
    unittest.main()