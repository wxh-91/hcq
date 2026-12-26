# -*- coding: utf-8 -*-
"""P8 自我改进闭环的确定性测试（不调真实模型、不花钱）。

Run: cd /home/wxh/robot && venv310/bin/python -m unittest tests.test_p8_improvement -v
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path("/home/wxh/robot")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import improvement_center as ic  # noqa: E402


def _ledger_row(tool, status, result, args=None, turn_id="turn-a", ts="2026-12-17T22:37:00"):
    return {"ts": ts, "turn_id": turn_id, "session_id": "s1", "tool": tool, "status": status,
            "args": args or {}, "result": result}


class P8ImprovementTest(unittest.TestCase):
    def setUp(self):
        self.sb = Path(tempfile.mkdtemp(prefix="hcq_p8_test_"))
        (self.sb / "workspace").mkdir(parents=True)
        (self.sb / "tool_center").mkdir(parents=True)
        rows = [
            _ledger_row("read_file", "error",
                        "❌ 执行失败 (status=error, error_code=FILE_READ_FAILED) 请检查路径是否存在且权限足够 [降级链路] read_file:enter",
                        {"filepath": "data"}, "turn-a"),
            _ledger_row("read_file", "error",
                        "❌ 执行失败 (status=error, error_code=FILE_READ_FAILED) 请检查路径是否存在且权限足够 [降级链路] read_file:enter",
                        {"filepath": "data/public_uploads"}, "turn-b"),
            _ledger_row("lc_file_extract", "error",
                        "❌ 执行失败 (status=error, error_code=FILE_NOT_FOUND) path 需为 data/users/<当前用户ID>/ 或 data/public_uploads/ 下 [降级链路] lc_file_extract:enter -> lc_file_extract:validate:rejected",
                        {"path": "data/public_uploads/messages.json", "max_chars": "2000"}, "turn-a"),
            _ledger_row("read_file", "success", "文件内容", {"filepath": "README.md"}, "turn-c"),
        ]
        with open(self.sb / "workspace" / "tool_ledger.jsonl", "w", encoding="utf-8") as f:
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
        adb = self.sb / "workspace" / "agent_runtime"
        adb.mkdir(parents=True)
        conn = sqlite3.connect(adb / "agent.db")
        conn.execute("CREATE TABLE tasks(task_id TEXT, status TEXT)")
        conn.execute("CREATE TABLE subtasks(task_id TEXT, status TEXT, error_type TEXT)")
        conn.execute("INSERT INTO tasks VALUES('t1','done'),('t2','partial')")
        conn.execute("INSERT INTO subtasks VALUES('t1','success',''),('t2','failed','unknown')")
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.sb, ignore_errors=True)

    def test_extract_error_code_and_stage(self):
        self.assertEqual("FILE_READ_FAILED", ic.extract_error_code(
            "❌ 执行失败 (status=error, error_code=FILE_READ_FAILED) 请检查"))
        self.assertEqual("FILE_NOT_FOUND", ic.extract_error_code(
            '{"error_code": "FILE_NOT_FOUND"}'))
        self.assertEqual("validate:rejected", ic.extract_stage(
            "x [降级链路] lc_file_extract:enter -> lc_file_extract:validate:rejected"))
        self.assertEqual("enter", ic.extract_stage("[降级链路] read_file:enter"))

    def test_sanitize_args_masks_sensitive(self):
        out = ic.sanitize_args({"filepath": "a", "token": "sk-123", "api_key": "x"})
        self.assertEqual("***", out["token"])
        self.assertEqual("***", out["api_key"])
        self.assertEqual("a", out["filepath"])

    def test_clusters_and_baseline(self):
        failures = ic.collect_failures(self.sb)
        self.assertEqual(3, len(failures))
        clusters = ic.cluster_failures(failures)
        self.assertEqual(2, len(clusters))
        top = clusters[0]
        self.assertEqual(("read_file", "FILE_READ_FAILED", 2), (top["tool"], top["error_code"], top["count"]))
        self.assertTrue(top["cluster_id"].startswith("clu-"))
        self.assertIn("list_dir", top["hint"])
        self.assertEqual(2, top["turn_count"])
        other = clusters[1]
        self.assertEqual(("lc_file_extract", "FILE_NOT_FOUND", 1), (other["tool"], other["error_code"], other["count"]))
        self.assertEqual({"validate:rejected": 1}, other["stage_counts"])

        baseline = ic.build_baseline(self.sb)
        self.assertEqual(4, baseline["ledger_total"])
        self.assertEqual(3, baseline["failures"])
        self.assertTrue(baseline["tasks"]["available"])
        self.assertEqual({"done": 1, "partial": 1}, baseline["tasks"]["tasks"])
        md = ic.render_baseline_markdown(baseline)
        self.assertIn("read_file", md)
        self.assertIn("FAILED", md.upper())

    def test_tool_description_and_prompt_request(self):
        self.assertIn("读取指定文件内容", ic.tool_description("read_file", self.sb))
        cluster = ic.cluster_failures(ic.collect_failures(self.sb))[0]
        messages = ic.build_diagnosis_request(cluster, self.sb)
        self.assertEqual(2, len(messages))
        user = messages[1]["content"]
        self.assertIn("read_file", user)
        self.assertIn("FILE_READ_FAILED", user)
        self.assertIn("读取指定文件内容", user)
        self.assertIn("patch_type", user)
        self.assertLess(len(user), 6000)

    def test_parse_candidate_variants(self):
        good = {
            "diagnosis": "read_file 被传了目录", "patch_type": "prompt_note",
            "target": "agent_runtime/worker.py", "change": "读目录改用 list_dir",
            "expected_effect": "减少 FILE_READ_FAILED", "risk": "低",
        }
        self.assertIsNotNone(ic.parse_candidate(json.dumps(good, ensure_ascii=False)))
        fenced = "```json\n" + json.dumps(good, ensure_ascii=False) + "\n```"
        cand = ic.parse_candidate(fenced)
        self.assertEqual("prompt_note", cand["patch_type"])
        self.assertTrue(cand["auto_applicable"])
        self.assertFalse(cand["needs_code_change"])
        self.assertEqual("pending_approval", cand["status"])
        self.assertIsNone(ic.parse_candidate("这不是 JSON"))
        self.assertIsNone(ic.parse_candidate('{"diagnosis": "x"}'))
        weird = dict(good, patch_type="rm_everything")
        cand = ic.parse_candidate(json.dumps(weird, ensure_ascii=False))
        self.assertEqual("code_suggestion", cand["patch_type"])
        self.assertTrue(cand["needs_code_change"])
        self.assertFalse(cand["auto_applicable"])
        code = dict(good, needs_code_change=True)
        self.assertFalse(ic.parse_candidate(json.dumps(code, ensure_ascii=False))["auto_applicable"])

    def test_run_cycle_with_fake_model_and_validation(self):
        good = {
            "diagnosis": "read_file 被传了目录路径", "patch_type": "prompt_note",
            "target": "agent_runtime/worker.py", "change": "明确 read_file 只读文件，列目录用 list_dir",
            "expected_effect": "降低 read_file 失败数", "risk": "提示词变长",
        }
        calls = []

        def fake_call(model, request):
            calls.append((model, request))
            return {"ok": True, "content": json.dumps(good, ensure_ascii=False),
                    "usage": {"prompt_tokens": 1200, "completion_tokens": 180, "total_tokens": 1380},
                    "model": model}

        def fake_validate():
            return {"ok": True, "eval": {"total": 34, "passed": 34, "pass_rate": 1.0,
                                         "leak_count": 0, "elapsed_s": 7.5}, "checks": []}

        cycle = ic.run_cycle(self.sb, model="test-model", call_fn=fake_call, validate_fn=fake_validate)
        self.assertTrue(cycle["ok"], cycle)
        self.assertEqual(1, len(calls))
        self.assertEqual("test-model", cycle["model"])
        self.assertEqual("pending_approval", cycle["status"])
        self.assertEqual(2, cycle["cluster"]["count"])
        out_dir = Path(cycle["report_dir"])
        for name in ("cluster.json", "request.json", "response.json", "candidate.json", "validation.json", "report.md"):
            self.assertTrue((out_dir / name).exists(), name)
        report = (out_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("pending_approval", report)
        self.assertIn("34/34", report)
        index = ic.load_jsonl(ic.improvements_dir(self.sb) / "index.jsonl")
        self.assertEqual(1, len(index))
        self.assertEqual(1380, index[0]["usage"]["total_tokens"])

    def test_run_cycle_validation_failed_and_model_error(self):
        good = {"diagnosis": "d", "patch_type": "eval_case", "target": "tests/eval",
                "change": "c", "expected_effect": "e", "risk": "r"}
        cycle = ic.run_cycle(
            self.sb, call_fn=lambda m, r: {"ok": True, "content": json.dumps(good, ensure_ascii=False), "usage": {}},
            validate_fn=lambda: {"ok": False, "eval": {"passed": 33, "total": 34, "pass_rate": 0.97}, "checks": []})
        self.assertEqual("validation_failed", cycle["status"])
        bad = ic.run_cycle(self.sb, call_fn=lambda m, r: {"ok": False, "error": "HTTP 503"})
        self.assertFalse(bad["ok"])
        bad_json = ic.run_cycle(
            self.sb, call_fn=lambda m, r: {"ok": True, "content": "纯文本不是JSON", "usage": {}})
        self.assertFalse(bad_json["ok"])

    def test_compose_description(self):
        self.assertEqual("旧说明；注意：不能传目录",
                         ic._compose_description("旧说明", "在说明中补充：不能传目录"))
        self.assertEqual("旧说明。注意：只读文件",
                         ic._compose_description("旧说明。", "在说明中明确：只读文件"))
        self.assertEqual("旧说明", ic._compose_description("旧说明", ""))

    def test_apply_and_rollback_tool_description(self):
        good = {"diagnosis": "read_file 被传了目录路径", "patch_type": "tool_description",
                "target": "read_file 的工具说明",
                "change": "在说明中明确：filepath 必须是具体文件，不能是目录；列目录用 list_dir",
                "expected_effect": "减少 FILE_READ_FAILED", "risk": "说明变长"}
        cycle = ic.run_cycle(
            self.sb, call_fn=lambda m, r: {"ok": True, "content": json.dumps(good, ensure_ascii=False), "usage": {}},
            validate_fn=lambda: {"ok": True, "eval": {"passed": 34, "total": 34}, "checks": []})
        self.assertTrue(cycle["ok"], cycle)
        cid = cycle["cycle_id"]
        res = ic.apply_cycle(self.sb, cid, new_description="新说明：读文件，不读目录。",
                             reload=False, validate_fn=lambda: {"ok": True})
        self.assertTrue(res["ok"], res)
        row = ic._tool_row("read_file", self.sb)
        self.assertEqual("新说明：读文件，不读目录。", row["description"])
        self.assertEqual("新说明：读文件，不读目录。",
                         json.loads(row["schema_json"])["function"]["description"])
        out_dir = Path(cycle["report_dir"])
        cand = json.loads((out_dir / "candidate.json").read_text(encoding="utf-8"))
        self.assertEqual("applied", cand["status"])
        ov = ic._load_description_overrides(self.sb)
        self.assertIn("read_file", ov)
        self.assertEqual("新说明：读文件，不读目录。", ov["read_file"]["description"])
        self.assertTrue((self.sb / "tool_center" / "description_overrides.json").exists())
        self.assertNotIn("alpha_tool", ic._load_description_overrides(ROOT))
        self.assertTrue((out_dir / "backup_tool.json").exists())
        self.assertTrue((out_dir / "applied.json").exists())
        index = ic.load_jsonl(ic.improvements_dir(self.sb) / "index.jsonl")
        self.assertEqual("applied", index[0]["status"])
        self.assertIn("实施结果", (out_dir / "report.md").read_text(encoding="utf-8"))
        # 重复应用被拒绝
        again = ic.apply_cycle(self.sb, cid, new_description="再来一次", reload=False,
                               validate_fn=lambda: {"ok": True})
        self.assertFalse(again["ok"])
        # 回滚恢复旧说明
        rb = ic.rollback_cycle(self.sb, cid, reload=False)
        self.assertTrue(rb["ok"], rb)
        row = ic._tool_row("read_file", self.sb)
        self.assertEqual("读取指定文件内容（路径需在项目根目录下）", row["description"])
        self.assertEqual("读取指定文件内容（路径需在项目根目录下）",
                         json.loads(row["schema_json"])["function"]["description"])
        cand = json.loads((out_dir / "candidate.json").read_text(encoding="utf-8"))
        self.assertEqual("rolled_back", cand["status"])
        self.assertNotIn("read_file", ic._load_description_overrides(self.sb))

    def test_apply_rejects_unvalidated_or_non_tool_description(self):
        good = {"diagnosis": "d", "patch_type": "prompt_note", "target": "t", "change": "c",
                "expected_effect": "e", "risk": "r"}
        cycle = ic.run_cycle(
            self.sb, call_fn=lambda m, r: {"ok": True, "content": json.dumps(good, ensure_ascii=False), "usage": {}},
            validate_fn=lambda: {"ok": True, "eval": {}, "checks": []})
        res = ic.apply_cycle(self.sb, cycle["cycle_id"], reload=False, validate_fn=lambda: {"ok": True})
        self.assertFalse(res["ok"])
        failed = ic.run_cycle(
            self.sb, call_fn=lambda m, r: {"ok": True, "content": json.dumps(dict(good, patch_type="tool_description"), ensure_ascii=False), "usage": {}},
            validate_fn=lambda: {"ok": False, "eval": {}, "checks": []})
        res2 = ic.apply_cycle(self.sb, failed["cycle_id"], reload=False, validate_fn=lambda: {"ok": True})
        self.assertFalse(res2["ok"])
        self.assertIn("未通过离线验证", res2["error"])
        missing = ic.apply_cycle(self.sb, "imp-not-exist", reload=False, validate_fn=lambda: {"ok": True})
        self.assertFalse(missing["ok"])

    def test_reject_cycle_records_decision(self):
        good = {"diagnosis": "d", "patch_type": "prompt_note", "target": "t", "change": "c",
                "expected_effect": "e", "risk": "r"}
        cycle = ic.run_cycle(
            self.sb, call_fn=lambda m, r: {"ok": True, "content": json.dumps(good, ensure_ascii=False), "usage": {}},
            validate_fn=lambda: {"ok": True, "eval": {}, "checks": []})
        res = ic.reject_cycle(self.sb, cycle["cycle_id"], reason="历史数据，不复现")
        self.assertTrue(res["ok"], res)
        cand = json.loads((Path(cycle["report_dir"]) / "candidate.json").read_text(encoding="utf-8"))
        self.assertEqual("rejected", cand["status"])
        self.assertIn("历史数据", cand["reject_reason"])
        index = ic.load_jsonl(ic.improvements_dir(self.sb) / "index.jsonl")
        self.assertEqual("rejected", index[0]["status"])
        again = ic.reject_cycle(self.sb, cycle["cycle_id"], reason="x")
        self.assertFalse(again["ok"])

    def test_apply_auto_rollback_when_revalidation_fails(self):
        good = {"diagnosis": "d", "patch_type": "tool_description", "target": "read_file",
                "change": "在说明中补充：不能传目录", "expected_effect": "e", "risk": "r"}
        cycle = ic.run_cycle(
            self.sb, call_fn=lambda m, r: {"ok": True, "content": json.dumps(good, ensure_ascii=False), "usage": {}},
            validate_fn=lambda: {"ok": True, "eval": {}, "checks": []})
        res = ic.apply_cycle(self.sb, cycle["cycle_id"], reload=False,
                             validate_fn=lambda: {"ok": False, "eval": {"passed": 33}, "checks": []})
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("rolled_back"))
        row = ic._tool_row("read_file", self.sb)
        self.assertEqual("读取指定文件内容（路径需在项目根目录下）", row["description"])


if __name__ == "__main__":
    unittest.main()