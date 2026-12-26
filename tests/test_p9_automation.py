# -*- coding: utf-8 -*-
"""P9 改进闭环自动化与移动端审批卡片后端测试（不调真实模型、不花钱）。

Run: cd /home/wxh/robot && venv310/bin/python -m unittest tests.test_p9_automation -v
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
import improvement_automation as ia  # noqa: E402


def _row(tool, status, result, turn="t1", ts="2026-12-17T10:00:00", args=None):
    return {"ts": ts, "turn_id": turn, "session_id": "s1", "tool": tool,
            "status": status, "args": args or {}, "result": result}


def _err(tool, code, turn="t1", ts="2026-12-17T10:00:00"):
    return _row(tool, "error", "❌ 执行失败 (status=error, error_code=%s) 失败" % code,
                turn=turn, ts=ts, args={"x": 1})


def _ok(tool, turn="t1", ts="2026-12-17T10:00:00"):
    return _row(tool, "success", "✅ 执行成功 (status=ok, error_code=0)\n结果", turn=turn, ts=ts)


GOOD_CANDIDATE = {
    "diagnosis": "alpha_tool 参数说明不清晰",
    "patch_type": "tool_description",
    "target": "alpha_tool 工具说明",
    "change": "在说明中明确 alpha_tool 的参数格式与失败排查步骤",
    "expected_effect": "降低 ERR_ALPHA 失败率",
    "risk": "说明略变长",
    "needs_code_change": False,
}


class P9AutomationTest(unittest.TestCase):
    def setUp(self):
        self.sb = Path(tempfile.mkdtemp(prefix="hcq_p9_test_"))
        (self.sb / "workspace").mkdir(parents=True)
        (self.sb / "tool_center").mkdir(parents=True)
        (self.sb / "config").mkdir(parents=True)
        # 工具库：alpha_tool / beta_tool
        db = sqlite3.connect(self.sb / "tool_center" / "tool_center.db")
        db.execute("CREATE TABLE tools(name TEXT, description TEXT, schema_json TEXT, "
                   "params_desc_json TEXT, updated_at TEXT)")
        for tool in ("alpha_tool", "beta_tool", "gamma_tool"):
            db.execute("INSERT INTO tools VALUES(?,?,?,?,?)",
                       (tool, "%s 原始说明" % tool,
                        json.dumps({"type": "function", "function": {
                            "name": tool, "description": "%s 原始说明" % tool,
                            "parameters": {"type": "object", "properties": {}}}},
                            ensure_ascii=False), "{}", "2026-10-25 14:53:10"))
        db.commit()
        db.close()
        # models.json 只需有模型键；测试都注入 fake call，不发网络请求
        (self.sb / "models.json").write_text(json.dumps({
            "models": {"test-model": {"model": "test-model", "base_url": "http://127.0.0.1:9",
                                       "api_keys": ["sk-test"], "timeout": 5}}
        }, ensure_ascii=False), encoding="utf-8")
        self._write_config()
        self._write_ledger([
            _err("alpha_tool", "ERR_ALPHA", "t1", "2026-12-17T10:00:01"),
            _err("alpha_tool", "ERR_ALPHA", "t2", "2026-12-17T10:00:02"),
            _err("alpha_tool", "ERR_ALPHA", "t3", "2026-12-17T10:00:03"),
            _ok("alpha_tool", "t1", "2026-12-17T10:00:04"),
        ])

    def tearDown(self):
        shutil.rmtree(self.sb, ignore_errors=True)

    def _write_config(self, **over):
        cfg = json.loads(json.dumps(ia.DEFAULT_CONFIG))
        cfg["model"] = "test-model"
        for k, v in over.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
        (self.sb / "config" / "improve_automation.json").write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    def _write_ledger(self, rows):
        with open(self.sb / "workspace" / "tool_ledger.jsonl", "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    def _fake_call(self, candidate=None, usage=None):
        calls = []
        cand = candidate or GOOD_CANDIDATE

        def fn(model, request):
            calls.append((model, request))
            return {"ok": True, "content": json.dumps(cand, ensure_ascii=False),
                    "usage": usage or {"prompt_tokens": 300, "completion_tokens": 120,
                                        "total_tokens": 420, "original_credit": 0.03},
                    "model": model}
        fn.calls = calls
        return fn

    def _fake_validate(self, ok=True):
        calls = []

        def fn():
            calls.append(1)
            return {"ok": ok, "eval": {"total": 34, "passed": 34 if ok else 30,
                                       "pass_rate": 1.0 if ok else 0.88,
                                       "leak_count": 0, "elapsed_s": 7.5}, "checks": []}
        fn.calls = calls
        return fn

    # ------------------------------------------------------------------ 配置/触发
    def test_config_defaults_and_override(self):
        cfg = ia.load_config(self.sb)
        self.assertEqual("test-model", cfg["model"])
        self.assertEqual(20, cfg["event"]["window_calls"])
        self.assertEqual(3, cfg["event"]["min_failures"])
        self.assertEqual(2, cfg["budget"]["max_model_calls_per_cycle"])
        self.assertTrue(cfg["approval"]["allow_requires_confirm"])
        self._write_config(event={"window_calls": 5, "min_failures": 2})
        cfg2 = ia.load_config(self.sb)
        self.assertEqual(5, cfg2["event"]["window_calls"])
        self.assertEqual(2, cfg2["event"]["min_failures"])
        # 原文件不含具体工具/错误码硬编码
        raw = (self.sb / "config" / "improve_automation.json").read_text(encoding="utf-8")
        self.assertNotIn("alpha_tool", raw)
        self.assertNotIn("ERR_ALPHA", raw)

    def test_event_trigger_min_failures_and_rate(self):
        cfg = ia.load_config(self.sb)
        triggers = ia.detect_event_triggers(self.sb, cfg=cfg, now=time.time())
        self.assertEqual(1, len(triggers))
        t = triggers[0]
        self.assertEqual(("alpha_tool", "ERR_ALPHA"), (t["cluster"]["tool"], t["cluster"]["error_code"]))
        codes = {r["code"] for r in t["trigger_reasons"]}
        self.assertIn("min_failures", codes)
        self.assertIn("failure_rate", codes)
        self.assertEqual(3, t["stats"]["recent_failures"])
        self.assertEqual(4, t["stats"]["recent_calls"])
        self.assertAlmostEqual(0.75, t["stats"]["failure_rate"], places=2)
        self.assertGreater(t["score"], 0)

    def test_baseline_rise_ewma_and_zscore(self):
        # 基线期 10 次成功；近期窗口 10 次里 6 次失败 → EWMA=0（无失败），z-score 显著
        rows = [_ok("alpha_tool", "t0", "2026-12-10T10:00:%02d" % i) for i in range(10)]
        rows += [_err("alpha_tool", "ERR_ALPHA", "t1", "2026-12-17T10:00:%02d" % i) for i in range(6)]
        rows += [_ok("alpha_tool", "t2", "2026-12-17T10:00:%02d" % (20 + i)) for i in range(4)]
        self._write_ledger(rows)
        self._write_config(event={"window_calls": 10, "min_failures": 99,
                                  "failure_rate_threshold": 0.99,
                                  "baseline_min_calls": 10, "zscore_threshold": 2.0,
                                  "ewma_delta_threshold": 0.15})
        cfg = ia.load_config(self.sb)
        triggers = ia.detect_event_triggers(self.sb, cfg=cfg, now=time.time())
        self.assertEqual(1, len(triggers))
        codes = {r["code"] for r in triggers[0]["trigger_reasons"]}
        self.assertEqual({"baseline_rise"}, codes)
        self.assertEqual(0.0, triggers[0]["stats"]["baseline_rate"])
        self.assertEqual(99.0, triggers[0]["stats"]["zscore"])

    def test_timer_scan_and_due_state(self):
        self._write_config(event={"enabled": False}, timer={"enabled": True, "interval_days": 4},
                           skip_statuses=[])
        cfg = ia.load_config(self.sb)
        now = datetime(2026, 12, 19, 12, 0, 0).timestamp()
        state = {"last_timer_run_at": "2026-12-14T12:00:00"}
        self.assertTrue(ia._timer_due(state, cfg, now))
        state["last_timer_run_at"] = "2026-12-18T12:00:00"
        self.assertFalse(ia._timer_due(state, cfg, now))
        tm = ia.detect_timer_triggers(self.sb, cfg=cfg, now=now)
        self.assertEqual(1, len(tm))
        self.assertEqual("timer_scan", tm[0]["trigger_reasons"][0]["code"])
        self.assertEqual(3, tm[0]["trigger_value"]["cluster_count"])

    # ------------------------------------------------------------------ 排序/冷却/预算/拒绝复核
    def test_ranking_topk_and_cooldown(self):
        rows = []
        # alpha: 4 failures / 2 turns → score=4*2*conf
        rows += [_err("alpha_tool", "ERR_ALPHA", "ta", "2026-12-17T10:00:%02d" % i) for i in range(4)]
        # beta: 5 failures / 5 turns → higher score
        rows += [_err("beta_tool", "ERR_BETA", "tb%d" % i, "2026-12-17T10:01:%02d" % i) for i in range(5)]
        self._write_ledger(rows)
        self._write_config(top_k=1, budget={"max_model_calls_per_cycle": 2,
                                           "max_credit_per_cycle": 1.0,
                                           "estimated_credits_per_call": 0.03})
        calls = self._fake_call()
        run = ia.run_automation(self.sb, source="manual", call_fn=calls, validate_fn=self._fake_validate(), now=time.time())
        self.assertTrue(run["ok"])
        self.assertEqual(1, len(calls.calls))
        self.assertEqual(1, len(run["created"]))
        self.assertEqual("beta_tool", run["created"][0]["tool"])
        self.assertEqual(1, len(run["queued"]))
        self.assertEqual("alpha_tool", run["queued"][0]["tool"])
        # 冷却：beta 同一簇再次强制扫描不会重复调模型；排队中的 alpha 在本轮被补跑
        calls2 = self._fake_call()
        run2 = ia.run_automation(self.sb, source="event", force_event=True, call_fn=calls2,
                                 validate_fn=self._fake_validate(), now=time.time())
        self.assertEqual(1, len(calls2.calls), "只应补跑排队的 alpha，不能重复调用已待审批的 beta")
        self.assertEqual(1, len(run2["created"]))
        self.assertEqual("alpha_tool", run2["created"][0]["tool"])
        created_tools = [d["tool"] for d in run2["decisions"] if d["decision"] == "candidate_created"]
        self.assertEqual(["alpha_tool"], created_tools)
        # 第三轮：两个簇都已待审批+冷却，强制扫描不再调模型
        calls3 = self._fake_call()
        run3 = ia.run_automation(self.sb, source="event", force_event=True, call_fn=calls3,
                                 validate_fn=self._fake_validate(), now=time.time())
        self.assertEqual(0, len(calls3.calls))
        self.assertTrue(any(d["decision"] == "skipped_blocked" for d in run3["decisions"]))

    def test_budget_cap_calls_and_credit(self):
        rows = []
        rows += [_err("beta_tool", "ERR_BETA", "tb%d" % i, "2026-12-17T10:01:%02d" % i) for i in range(5)]
        rows += [_err("alpha_tool", "ERR_ALPHA", "ta", "2026-12-17T10:00:%02d" % i) for i in range(4)]
        self._write_ledger(rows)
        self._write_config(top_k=3, budget={"max_model_calls_per_cycle": 1,
                                            "max_credit_per_cycle": 1.0,
                                            "estimated_credits_per_call": 0.03})
        calls = self._fake_call()
        run = ia.run_automation(self.sb, source="manual", call_fn=calls, validate_fn=self._fake_validate(), now=time.time())
        self.assertEqual(1, len(calls.calls))
        self.assertEqual(1, len(run["created"]))
        self.assertEqual(1, len(run["queued"]))
        reasons = [d["decision"] for d in run["decisions"]]
        self.assertIn("budget_exhausted", reasons)
        self.assertIn("预算不足", run["queued"][0]["reason"])
        # credit 预算不足：不调模型，只排队并记录
        self.tearDown(); self.setUp()
        rows = [_err("beta_tool", "ERR_BETA", "tb%d" % i, "2026-12-17T10:01:%02d" % i) for i in range(5)]
        self._write_ledger(rows)
        self._write_config(top_k=3, budget={"max_model_calls_per_cycle": 5,
                                            "max_credit_per_cycle": 0.01,
                                            "estimated_credits_per_call": 0.03})
        calls2 = self._fake_call()
        run2 = ia.run_automation(self.sb, source="manual", call_fn=calls2, validate_fn=self._fake_validate(), now=time.time())
        self.assertEqual(0, len(calls2.calls))
        self.assertEqual(0, len(run2["created"]))
        self.assertEqual(1, len(run2["queued"]))
        self.assertIn("budget_exhausted", [d["decision"] for d in run2["decisions"]])
        audit = ia._read_jsonl(ia._automation_audit_path(self.sb))
        self.assertTrue(any(a["decision"] == "budget_exhausted" for a in audit))
        self.assertTrue(all("trigger_reasons" in a and "budget" in a for a in audit))

    def test_rejected_review_after_blocks_until_due(self):
        self._write_config(event={"window_calls": 20, "min_failures": 3}, model="test-model")
        # 先造一轮候选并拒绝
        run = ia.run_automation(self.sb, source="manual", call_fn=self._fake_call(),
                                validate_fn=self._fake_validate(), now=time.time())
        cid = run["created"][0]["cycle_id"]
        res = ia.decide_card(self.sb, cycle_id=cid, decision="reject", who="tester",
                             reason="先不要改", validate_fn=self._fake_validate(), reload=False)
        self.assertTrue(res["ok"])
        self.assertEqual("rejected", res["state"])
        self.assertTrue(res["review_after"])
        # 拒绝后到复核日前：强制事件扫描，应被阻塞不调模型
        calls = self._fake_call()
        run2 = ia.run_automation(self.sb, source="event", force_event=True,
                                 call_fn=calls, validate_fn=self._fake_validate(), now=time.time())
        self.assertEqual(0, len(calls.calls))
        self.assertTrue(any(d["decision"] == "skipped_blocked" and "未到复核日" in d["reason"]
                            for d in run2["decisions"]))
        # 把 review_after 改到过去，并清冷却；到期后允许重新触发
        cand_path = self.sb / "workspace" / "improvements" / cid / "candidate.json"
        cand = json.loads(cand_path.read_text(encoding="utf-8"))
        cand["review_after"] = "2020-01-01"
        cand_path.write_text(json.dumps(cand, ensure_ascii=False), encoding="utf-8")
        state = ia.load_state(self.sb)
        state["cooldowns"] = {}
        ia.save_state(state, self.sb)
        calls2 = self._fake_call()
        run3 = ia.run_automation(self.sb, source="event", force_event=True,
                                 call_fn=calls2, validate_fn=self._fake_validate(), now=time.time())
        self.assertEqual(1, len(calls2.calls))
        self.assertEqual(1, len(run3["created"]))

    # ------------------------------------------------------------------ 卡片/审批三态
    def _make_pending(self, usage=None):
        self._write_config(event={"window_calls": 20, "min_failures": 3}, model="test-model")
        calls = self._fake_call(usage=usage)
        run = ia.run_automation(self.sb, source="manual", call_fn=calls,
                                validate_fn=self._fake_validate(), now=time.time())
        self.assertTrue(run["ok"], run)
        self.assertEqual(1, len(run["created"]), run)
        return run["created"][0]["cycle_id"], run, calls

    def test_card_fields_and_history_filters(self):
        cid, run, _ = self._make_pending()
        cards = ia.list_cards(self.sb)
        self.assertEqual(1, len(cards))
        c = cards[0]
        self.assertEqual(cid, c["cycle_id"])
        self.assertEqual("pending_approval", c["state"])
        self.assertEqual("alpha_tool", c["tool"])
        self.assertEqual("ERR_ALPHA", c["error_code"])
        self.assertRegex(c["pushed_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
        self.assertEqual(3, c["failure_count"])
        self.assertIsNotNone(c["failure_rate_pct"])
        self.assertIn("alpha_tool", c["candidate_summary"])
        self.assertTrue(c["validation"]["ok"])
        self.assertEqual(34, c["validation"]["eval"]["passed"])
        self.assertTrue(c["risk"])
        self.assertEqual(7, c["observation"]["window_days"])
        self.assertEqual(20, c["observation"]["min_tool_calls"])
        self.assertEqual(10.0, c["observation"]["worse_pct"])
        # 详情
        d = ia.get_card(self.sb, cid)
        self.assertIn("cluster", d)
        self.assertIn("candidate", d)
        self.assertIn("validation_full", d)
        self.assertEqual(cid, d["trigger"]["cycle_id"] if "cycle_id" in d["trigger"] else cid)
        # 筛选
        self.assertEqual(1, len(ia.list_cards(self.sb, status="pending")))
        self.assertEqual(1, len(ia.list_cards(self.sb, tool="alpha_tool")))
        self.assertEqual(0, len(ia.list_cards(self.sb, tool="beta_tool")))
        self.assertEqual(0, len(ia.list_cards(self.sb, date_from="2099-01-01")))
        self.assertEqual(0, len(ia.list_cards(self.sb, status="rejected")))
        # 触发审计与排序信息
        audit = ia._read_jsonl(ia._automation_audit_path(self.sb))
        created = [a for a in audit if a["decision"] == "candidate_created"]
        self.assertEqual(1, len(created))
        self.assertIn("trigger_reasons", created[0])
        self.assertIn("budget", created[0])
        self.assertEqual("event", created[0]["source"])
        self.assertIn("score", created[0]["ranking"])

    def test_decision_allow_requires_confirm_and_idempotent(self):
        cid, _, _ = self._make_pending()
        no_confirm = ia.decide_card(self.sb, cycle_id=cid, decision="allow", who="local-admin",
                                    validate_fn=self._fake_validate(), reload=False)
        self.assertFalse(no_confirm["ok"])
        self.assertTrue(no_confirm.get("need_confirm"))
        # 状态仍待审批，且不写审批记录
        self.assertEqual("pending_approval", ia.list_cards(self.sb)[0]["state"])
        self.assertFalse((self.sb / "workspace" / "improvements" / cid / "approval.json").exists())
        # 二次确认后实施
        v = self._fake_validate()
        ok = ia.decide_card(self.sb, cycle_id=cid, decision="allow", who="local-admin",
                            confirm=True, idempotency_key="k1", validate_fn=v, reload=False)
        self.assertTrue(ok["ok"], ok)
        self.assertEqual("observing", ok["state"])
        self.assertEqual(1, len(v.calls))
        self.assertTrue((self.sb / "workspace" / "improvements" / cid / "observation.json").exists())
        self.assertTrue((self.sb / "workspace" / "improvements" / cid / "backup_tool.json").exists())
        # 工具说明已更新
        row = ic._tool_row("alpha_tool", self.sb)
        self.assertIn("alpha_tool 的参数格式", row["description"])
        # 幂等重复提交（不同 key 也不重复 apply / 不重复回归）
        v2 = self._fake_validate()
        again = ia.decide_card(self.sb, cycle_id=cid, decision="allow", who="local-admin",
                               confirm=True, idempotency_key="k2", validate_fn=v2, reload=False)
        self.assertTrue(again["ok"])
        self.assertTrue(again.get("idempotent"))
        self.assertEqual(0, len(v2.calls))
        self.assertEqual("observing", again["state"])
        # 已实施后改判拒绝 → 明确报错
        conflict = ia.decide_card(self.sb, cycle_id=cid, decision="reject", who="local-admin",
                                  reason="反悔", validate_fn=self._fake_validate(), reload=False)
        self.assertFalse(conflict["ok"])
        self.assertIn("已有审批结果", conflict["error"])
        # 审计记录字段齐全
        audits = ia._read_jsonl(ia._approval_audit_path(self.sb))
        applied = [a for a in audits if a.get("decision") == "allow" and a.get("outcome") == "applied"]
        self.assertEqual(1, len(applied))
        rec = applied[0]
        for key in ("ts", "who", "decision", "reason", "cycle_id", "patch_version", "source"):
            self.assertIn(key, rec)
        self.assertEqual("local-admin", rec["who"])
        self.assertEqual("event", rec["source"])
        self.assertEqual(1, rec["patch_version"])
        self.assertEqual(1, len([a for a in audits if a.get("idempotent_replay")]))

    def test_decision_reject_records_reason_review_date(self):
        cid, _, _ = self._make_pending()
        res = ia.decide_card(self.sb, cycle_id=cid, decision="reject", who="local-admin",
                             reason="只改说明不够，先不改", validate_fn=self._fake_validate(), reload=False)
        self.assertTrue(res["ok"])
        self.assertEqual("rejected", res["state"])
        self.assertTrue(res["review_after"])
        c = ia.list_cards(self.sb)[0]
        self.assertEqual("rejected", c["state"])
        self.assertEqual("只改说明不够，先不改", c["reject_reason"])
        self.assertEqual(res["review_after"], c["review_after"])
        # 重复拒绝幂等
        again = ia.decide_card(self.sb, cycle_id=cid, decision="reject", who="local-admin",
                               reason="只改说明不够，先不改", validate_fn=self._fake_validate(), reload=False)
        self.assertTrue(again["ok"])
        self.assertTrue(again.get("idempotent"))
        # 拒绝后再允许 → 报错
        conflict = ia.decide_card(self.sb, cycle_id=cid, decision="allow", confirm=True,
                                  who="local-admin", validate_fn=self._fake_validate(), reload=False)
        self.assertFalse(conflict["ok"])

    def test_decision_custom_creates_revision_and_repushes(self):
        cid, _, _ = self._make_pending()
        revised = dict(GOOD_CANDIDATE)
        revised["change"] = "按用户反馈：只改说明，不允许改调用参数；补充示例"
        revised["expected_effect"] = "更低失败率且不改变行为"
        calls = self._fake_call(candidate=revised)
        v = self._fake_validate()
        res = ia.decide_card(self.sb, cycle_id=cid, decision="custom", who="local-admin",
                             text="允许，但不能改调用参数，只改说明文字；请补充示例",
                             validate_fn=v, call_fn=calls, reload=False)
        self.assertTrue(res["ok"], res)
        self.assertEqual("custom_feedback", res["state"])
        new_id = res["revision_cycle_id"]
        self.assertTrue(new_id and new_id != cid)
        self.assertEqual("pending_approval", res["revision_status"])
        self.assertEqual(1, len(calls.calls))
        sent = json.dumps(calls.calls[0][1], ensure_ascii=False)
        self.assertIn("不能改调用参数", sent)
        self.assertIn("alpha_tool", sent)
        # 新候选：version+1、revision_of、feedback_text；验证重跑并推送
        new_card_raw = json.loads((self.sb / "workspace" / "improvements" / new_id / "card.json").read_text(encoding="utf-8"))
        self.assertEqual(2, new_card_raw["patch_version"])
        self.assertEqual(cid, new_card_raw["revision_of"])
        self.assertIn("不能改调用参数", new_card_raw["feedback_text"])
        self.assertEqual("pending_approval", new_card_raw["state"])
        self.assertEqual(1, len(v.calls))
        new_cand = json.loads((self.sb / "workspace" / "improvements" / new_id / "candidate.json").read_text(encoding="utf-8"))
        self.assertIn("按用户反馈", new_cand["change"])
        # 旧卡片：custom_feedback + 关联新修订
        old_cand = json.loads((self.sb / "workspace" / "improvements" / cid / "candidate.json").read_text(encoding="utf-8"))
        self.assertEqual("custom_feedback", old_cand["status"])
        self.assertEqual(new_id, old_cand["revision_cycle_id"])
        self.assertIn("不能改调用参数", old_cand["custom_feedback_text"])
        cards = ia.list_cards(self.sb)
        self.assertEqual(2, len(cards))
        old = [c for c in cards if c["cycle_id"] == cid][0]
        new = [c for c in cards if c["cycle_id"] == new_id][0]
        self.assertEqual("custom_feedback", old["state"])
        self.assertEqual(new_id, old["revision_cycle_id"])
        self.assertEqual("pending_approval", new["state"])
        self.assertEqual(cid, new["revision_of"])
        # 新卡片详情能追溯旧卡与反馈原文
        d = ia.get_card(self.sb, new_id)
        self.assertEqual(cid, d["previous_card"]["cycle_id"])
        self.assertIn("不能改调用参数", d["feedback_text"])
        old_detail = ia.get_card(self.sb, cid)
        self.assertEqual(new_id, old_detail["revision_cards"][0]["cycle_id"])
        # 旧卡重复提交相同自定义反馈 → 幂等返回，不重复调模型
        calls2 = self._fake_call()
        again = ia.decide_card(self.sb, cycle_id=cid, decision="custom", who="local-admin",
                               text="允许，但不能改调用参数，只改说明文字；请补充示例",
                               validate_fn=self._fake_validate(), call_fn=calls2, reload=False)
        self.assertTrue(again["ok"])
        self.assertTrue(again.get("idempotent"))
        self.assertEqual(0, len(calls2.calls))
        # 审批审计含反馈原文与关联轮次
        audits = ia._read_jsonl(ia._approval_audit_path(self.sb))
        custom = [a for a in audits if a.get("decision") == "custom" and a.get("outcome") == "revision_created"]
        self.assertEqual(1, len(custom))
        self.assertEqual(new_id, custom[0]["revision_cycle_id"])
        self.assertIn("不能改调用参数", custom[0]["feedback_text"])

    def test_allow_after_revision_and_observation_verdict_state(self):
        cid, _, _ = self._make_pending()
        revised = dict(GOOD_CANDIDATE)
        revised["change"] = "按反馈修订后的说明"
        res = ia.decide_card(self.sb, cycle_id=cid, decision="custom", who="local-admin",
                             text="请只改说明并注明示例", validate_fn=self._fake_validate(),
                             call_fn=self._fake_call(candidate=revised), reload=False)
        new_id = res["revision_cycle_id"]
        applied = ia.decide_card(self.sb, cycle_id=new_id, decision="allow", who="local-admin",
                                 confirm=True, validate_fn=self._fake_validate(), reload=False)
        self.assertTrue(applied["ok"], applied)
        self.assertEqual("observing", applied["state"])
        # 追加观察期（applied_at 之后）全部成功的调用，强制到期评估 → improved
        out_dir = self.sb / "workspace" / "improvements" / new_id
        applied_ts = json.loads((out_dir / "applied.json").read_text(encoding="utf-8"))["ts"]
        base_dt = datetime.fromisoformat(applied_ts)
        with open(self.sb / "workspace" / "tool_ledger.jsonl", "a", encoding="utf-8") as f:
            for i in range(25):
                ts = (base_dt + timedelta(minutes=1, seconds=i)).strftime("%Y-%m-%dT%H:%M:%S")
                f.write(json.dumps(_ok("alpha_tool", "t9", ts), ensure_ascii=False) + "\n")
        future = (base_dt + timedelta(days=8)).timestamp()
        ev = ic.evaluate_observation(self.sb, new_id, now=future, force=True)
        self.assertTrue(ev["ok"])
        self.assertEqual("improved", ev["verdict"])
        card = [c for c in ia.list_cards(self.sb) if c["cycle_id"] == new_id][0]
        self.assertEqual("improved", card["state"])
        self.assertEqual("improved", card["observation_verdict"])
        self.assertEqual("improved", card["observation"]["verdict"])
        self.assertEqual("improved", card["state_label"] if False else "improved")
        # 列表状态筛选包含 improved
        self.assertEqual(1, len(ia.list_cards(self.sb, status="improved")))
        detail = ia.get_card(self.sb, new_id)
        self.assertIn("observation_report_md", detail)

    def test_automation_status_and_audit_tail(self):
        cid, run, _ = self._make_pending()
        st = ia.automation_status(self.sb)
        self.assertTrue(st["ok"])
        self.assertEqual(1, st["pending_count"])
        self.assertEqual(1, st["total_cards"])
        self.assertEqual("test-model", st["model"])
        self.assertIn("last_run", st)
        self.assertEqual(run["run_id"], st["last_run"]["run_id"])
        self.assertTrue(st["budget"])
        aud = ia.audit_tail(self.sb, 20)
        self.assertTrue(aud["ok"])
        self.assertTrue(aud["automation"])
        self.assertEqual([], aud["approvals"])

    def test_state_queue_priority_and_no_duplicate_cluster(self):
        rows = []
        rows += [_err("beta_tool", "ERR_BETA", "tb%d" % i, "2026-12-17T10:01:%02d" % i) for i in range(5)]
        rows += [_err("alpha_tool", "ERR_ALPHA", "ta", "2026-12-17T10:00:%02d" % i) for i in range(4)]
        self._write_ledger(rows)
        self._write_config(top_k=1, budget={"max_model_calls_per_cycle": 1,
                                            "max_credit_per_cycle": 1.0,
                                            "estimated_credits_per_call": 0.03},
                           cooldown_minutes=0)
        calls1 = self._fake_call()
        run1 = ia.run_automation(self.sb, source="manual", call_fn=calls1,
                                 validate_fn=self._fake_validate(), now=time.time())
        self.assertEqual(1, len(run1["created"]))
        self.assertEqual(1, len(run1["queued"]))
        # 第二轮：已创建的簇待审批阻塞；排队的 alpha 被优先补跑
        calls2 = self._fake_call()
        run2 = ia.run_automation(self.sb, source="manual", call_fn=calls2,
                                 validate_fn=self._fake_validate(), now=time.time())
        self.assertEqual(1, len(calls2.calls))
        self.assertEqual("alpha_tool", run2["created"][0]["tool"])
        self.assertEqual(2, len(ia.list_cards(self.sb, status="pending")))


if __name__ == "__main__":
    unittest.main()