# -*- coding: utf-8 -*-
"""P2 历史 FORBIDDEN 归档 + 身份监控 + 复现门槛 + 拒绝项复核日期 测试。

Run: cd /home/wxh/robot && venv310/bin/python -m unittest tests.test_p2_archive_monitor -v
"""
from __future__ import annotations

import json
import shutil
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

IDENTITY_FORBIDDEN = "❌ 执行失败 (status=error, error_code=FORBIDDEN) 未识别身份，无权调用工具 read_file"
OTHER_FORBIDDEN = "❌ 执行失败 (status=error, error_code=FORBIDDEN) 权限不足，当前账号无该高危操作权限"
APIKEY_FORBIDDEN = "❌ 执行失败 (status=error, error_code=FORBIDDEN) 非可信本地来源且缺少或无效移动端 API Key，高危操作被拒绝"
READ_FAILED = "❌ 执行失败 (status=error, error_code=FILE_READ_FAILED) 请检查路径 [降级链路] read_file:enter"
NOT_FOUND = "❌ 执行失败 (status=error, error_code=FILE_NOT_FOUND) 文件不存在"
OK = "文件内容"


def _row(tool, status, result, ts):
    return {"ts": ts, "turn_id": "turn-p2", "session_id": "s1", "tool": tool,
            "status": status, "args": {}, "result": result}


def _epoch(ts):
    return time.mktime(time.strptime(ts, "%Y-%m-%dT%H:%M:%S"))


class P2ArchiveMonitorTest(unittest.TestCase):
    def setUp(self):
        self.sb = Path(tempfile.mkdtemp(prefix="hcq_p2_test_"))
        (self.sb / "workspace").mkdir(parents=True)
        rows = [
            _row("read_file", "error", IDENTITY_FORBIDDEN, "2026-12-03T22:56:10"),
            _row("read_file", "error", IDENTITY_FORBIDDEN, "2026-12-03T22:56:12"),
            _row("write_file", "error", APIKEY_FORBIDDEN, "2026-12-03T22:29:25"),
            _row("read_file", "error", READ_FAILED, "2026-12-17T10:00:00"),
            _row("read_file", "error", READ_FAILED, "2026-12-17T10:01:00"),
            _row("lc_file_extract", "error", NOT_FOUND, "2026-12-17T10:02:00"),
            _row("read_file", "success", OK, "2026-12-17T10:03:00"),
        ]
        self.ledger = self.sb / "workspace" / "tool_ledger.jsonl"
        with open(self.ledger, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    def tearDown(self):
        shutil.rmtree(self.sb, ignore_errors=True)

    def test_collect_tags_identity_unknown(self):
        failures = ic.collect_failures(self.sb)
        self.assertEqual(6, len(failures))
        tagged = [f for f in failures if f.get("archive_tag") == "identity_unknown"]
        self.assertEqual(3, len(tagged))
        self.assertEqual({"read_file", "write_file"}, {f["tool"] for f in tagged})
        active = [f for f in failures if not f.get("archive_tag")]
        self.assertEqual(3, len(active))

    def test_active_clusters_exclude_archived(self):
        failures = ic.collect_failures(self.sb)
        clusters = ic.cluster_failures(failures, now=_epoch("2026-12-19T12:00:00"))
        keys = {(c["tool"], c["error_code"]): c for c in clusters}
        self.assertEqual({("read_file", "FILE_READ_FAILED"), ("lc_file_extract", "FILE_NOT_FOUND")}, set(keys))
        self.assertEqual(2, keys[("read_file", "FILE_READ_FAILED")]["count"])
        self.assertAlmostEqual(66.7, keys[("read_file", "FILE_READ_FAILED")]["share_pct"], places=1)
        self.assertFalse(keys[("read_file", "FILE_READ_FAILED")].get("reopened"))

    def test_archived_clusters_single_listed(self):
        failures = ic.collect_failures(self.sb)
        arch = ic.archived_clusters(failures, now=_epoch("2026-12-19T12:00:00"))
        keys = {(c["tool"], c["error_code"]): c for c in arch}
        self.assertEqual({("read_file", "FORBIDDEN"), ("write_file", "FORBIDDEN")}, set(keys))
        self.assertEqual(2, keys[("read_file", "FORBIDDEN")]["count"])
        self.assertEqual("archived", keys[("read_file", "FORBIDDEN")]["status"])
        self.assertEqual(0, keys[("read_file", "FORBIDDEN")]["recent_7d_count"])
        self.assertIn("2026-12-03", keys[("read_file", "FORBIDDEN")]["dates"])

    def test_reopen_gate_requires_three_recent(self):
        # 近 7 天（2026-12-13 ~ 2026-12-19）加 2 条身份缺失：不到 3 条，仍归档
        with open(self.ledger, "a", encoding="utf-8") as f:
            for ts in ("2026-12-15T10:00:00", "2026-12-18T10:00:00"):
                f.write(json.dumps(_row("read_file", "error", IDENTITY_FORBIDDEN, ts), ensure_ascii=False) + "\n")
        failures = ic.collect_failures(self.sb)
        now = _epoch("2026-12-19T12:00:00")
        clusters = ic.cluster_failures(failures, now=now)
        self.assertNotIn(("read_file", "FORBIDDEN"), {(c["tool"], c["error_code"]) for c in clusters})
        arch = {(c["tool"], c["error_code"]): c for c in ic.archived_clusters(failures, now=now)}
        self.assertEqual(2, arch[("read_file", "FORBIDDEN")]["recent_7d_count"])
        self.assertEqual("archived", arch[("read_file", "FORBIDDEN")]["status"])

        # 加第 3 条近期（2026-12-13 边界）→ 达到门槛，重新开簇
        with open(self.ledger, "a", encoding="utf-8") as f:
            f.write(json.dumps(_row("read_file", "error", IDENTITY_FORBIDDEN, "2026-12-13T00:00:00"),
                               ensure_ascii=False) + "\n")
        failures = ic.collect_failures(self.sb)
        clusters = ic.cluster_failures(failures, now=now)
        reopened = {(c["tool"], c["error_code"]): c for c in clusters}
        self.assertIn(("read_file", "FORBIDDEN"), reopened)
        self.assertTrue(reopened[("read_file", "FORBIDDEN")]["reopened"])
        self.assertEqual(3, reopened[("read_file", "FORBIDDEN")]["recent_7d_count"])
        self.assertEqual("identity_unknown", reopened[("read_file", "FORBIDDEN")]["archive_tag"])
        arch = {(c["tool"], c["error_code"]): c for c in ic.archived_clusters(failures, now=now)}
        self.assertEqual("reopened", arch[("read_file", "FORBIDDEN")]["status"])

    def test_old_identity_failures_do_not_reopen(self):
        # 2026-12-03 的历史批次距 2026-12-19 已超过 7 天
        failures = ic.collect_failures(self.sb)
        clusters = ic.cluster_failures(failures, now=_epoch("2026-12-19T12:00:00"))
        self.assertNotIn(("read_file", "FORBIDDEN"), {(c["tool"], c["error_code"]) for c in clusters})

    def test_identity_monitor_by_day(self):
        with open(self.ledger, "a", encoding="utf-8") as f:
            f.write(json.dumps(_row("read_file", "error", OTHER_FORBIDDEN, "2026-12-17T10:04:00"),
                               ensure_ascii=False) + "\n")
            f.write(json.dumps(_row("read_file", "error", IDENTITY_FORBIDDEN, "2026-12-17T10:05:00"),
                               ensure_ascii=False) + "\n")
        # 12-17 共 6 次调用：FORBIDDEN 2（其中身份缺失 1），身份缺失率 16.67%
        mon = ic.identity_monitor(self.sb, days=30, now=_epoch("2026-12-19T12:00:00"))
        rows = {r["date"]: r for r in mon["rows"]}
        self.assertEqual(30, len(mon["rows"]))
        self.assertEqual(6, rows["2026-12-17"]["total_calls"])
        self.assertEqual(2, rows["2026-12-17"]["forbidden_count"])
        self.assertEqual(1, rows["2026-12-17"]["identity_missing_count"])
        self.assertAlmostEqual(16.67, rows["2026-12-17"]["identity_missing_rate_pct"], places=2)
        self.assertEqual(3, rows["2026-12-03"]["identity_missing_count"])
        self.assertEqual(3, rows["2026-12-03"]["forbidden_count"])
        self.assertAlmostEqual(100.0, rows["2026-12-03"]["identity_missing_rate_pct"], places=2)
        # 只有 12-17 那 1 条身份缺失在近 7 天内，未达到复现门槛
        self.assertEqual(1, mon["recent_7d"]["identity_missing_count"])
        self.assertFalse(mon["recent_7d"]["should_reopen"])
        md = ic.render_identity_monitor_markdown(mon)
        self.assertIn("身份缺失率", md)
        self.assertIn("2026-12-03", md)
        self.assertIn("保持归档", md)

    def test_identity_monitor_reopen_when_recent_three(self):
        with open(self.ledger, "a", encoding="utf-8") as f:
            for ts in ("2026-12-15T10:00:00", "2026-12-17T10:00:00", "2026-12-18T10:00:00"):
                f.write(json.dumps(_row("read_file", "error", IDENTITY_FORBIDDEN, ts), ensure_ascii=False) + "\n")
        mon = ic.identity_monitor(self.sb, days=30, now=_epoch("2026-12-19T12:00:00"))
        self.assertEqual(3, mon["recent_7d"]["identity_missing_count"])
        self.assertTrue(mon["recent_7d"]["should_reopen"])

    def test_baseline_report_has_archive_and_monitor_sections(self):
        baseline = ic.build_baseline(self.sb)
        self.assertEqual(2, len(baseline["archived_clusters"]))
        self.assertTrue(baseline["identity_monitor"]["rows"])
        md = ic.render_baseline_markdown(baseline)
        self.assertIn("已归档失败簇", md)
        self.assertIn("identity_unknown", md)
        self.assertIn("身份监控", md)
        self.assertIn("身份缺失率", md)

    def test_reject_records_review_after(self):
        good = {"diagnosis": "d", "patch_type": "prompt_note", "target": "t", "change": "c",
                "expected_effect": "e", "risk": "r"}
        cycle = ic.run_cycle(
            self.sb,
            call_fn=lambda m, r: {"ok": True, "content": json.dumps(good, ensure_ascii=False), "usage": {}},
            validate_fn=lambda: {"ok": True, "eval": {}, "checks": []})
        res = ic.reject_cycle(self.sb, cycle["cycle_id"], reason="历史数据，不复现", review_after_days=10)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res.get("review_after"))
        cand = json.loads((Path(cycle["report_dir"]) / "candidate.json").read_text(encoding="utf-8"))
        self.assertEqual("rejected", cand["status"])
        self.assertEqual("历史数据，不复现", cand["reject_reason"])
        self.assertEqual(ic._add_days(cand["rejected_at"][:10], 10), cand["review_after"])
        report = (Path(cycle["report_dir"]) / "report.md").read_text(encoding="utf-8")
        self.assertIn("拒绝理由", report)
        self.assertIn("复核日期", report)
        rows = ic.list_rejections(self.sb)
        self.assertEqual(1, len(rows))
        self.assertEqual("历史数据，不复现", rows[0]["reject_reason"])
        self.assertEqual(cand["review_after"], rows[0]["review_after"])
        self.assertFalse(rows[0]["review_due"])

    def test_backfill_review_after_for_legacy_rejected(self):
        cid = "imp-legacy-reject"
        rejected_at = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S")
        expected_due = (datetime.strptime(rejected_at[:10], "%Y-%m-%d") + timedelta(days=14)).strftime("%Y-%m-%d")
        out_dir = ic.improvements_dir(self.sb) / cid
        out_dir.mkdir(parents=True)
        (out_dir / "candidate.json").write_text(json.dumps({
            "status": "rejected", "rejected_at": rejected_at, "reject_reason": "历史记录",
        }, ensure_ascii=False), encoding="utf-8")
        (out_dir / "cluster.json").write_text(json.dumps({"tool": "read_file", "error_code": "FORBIDDEN"}),
                                              encoding="utf-8")
        with open(ic.improvements_dir(self.sb) / "index.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"cycle_id": cid, "status": "rejected"}, ensure_ascii=False) + "\n")
        rows = ic.list_rejections(self.sb)
        self.assertEqual(1, len(rows))
        self.assertEqual(expected_due, rows[0]["review_after"])
        self.assertFalse(rows[0]["review_due"])
        cand = json.loads((out_dir / "candidate.json").read_text(encoding="utf-8"))
        self.assertEqual(expected_due, cand["review_after"])


if __name__ == "__main__":
    unittest.main()