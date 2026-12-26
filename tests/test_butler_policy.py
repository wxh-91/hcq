# -*- coding: utf-8 -*-
"""P5.1 策略扩展测试：L0–L3 × audit/shadow/enforce × overrides × 灾难命令正则。

Run: cd /home/wxh/robot && venv310/bin/python -m unittest tests.test_butler_policy -v
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path("/home/wxh/robot")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugins.core_utils import security  # noqa: E402
from plugins.core_utils.butler import policy  # noqa: E402


class ButlerPolicyTest(unittest.TestCase):
    def setUp(self):
        self._orig_config_path = policy.CONFIG_PATH
        self._orig_cache = dict(policy._cfg_cache)
        self._orig_audit_log = security.AUDIT_LOG
        self.tmp = Path(tempfile.mkdtemp(prefix="hcq_policy_test_"))
        policy._cfg_cache = {"mtime": None, "data": None}

    def tearDown(self):
        policy.CONFIG_PATH = self._orig_config_path
        policy._cfg_cache = self._orig_cache
        security.AUDIT_LOG = self._orig_audit_log

    def _use_config(self, cfg):
        path = self.tmp / ("cfg_%s.json" % (len(list(self.tmp.glob("cfg_*"))) + 1))
        path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        policy.CONFIG_PATH = path
        policy._cfg_cache = {"mtime": None, "data": None}

    # ---------- 配置版本 ----------

    def test_config_and_default_have_version(self):
        cfg = json.loads((ROOT / "config" / "autonomy.json").read_text(encoding="utf-8"))
        self.assertIn("version", cfg)
        self.assertIsInstance(cfg["version"], int)
        self.assertEqual(1, policy.DEFAULT_CONFIG["version"])

    # ---------- 等级分类 ----------

    def test_classify_contract_levels(self):
        r = policy.classify("read_file", {}, contract={"impact": "read", "reversible": True})
        self.assertEqual((0, "L0 只读", True), (r.level, r.label, r.reversible))
        r = policy.classify("write_file", {}, contract={"impact": "write", "reversible": True})
        self.assertEqual((1, "L1 可逆写", True), (r.level, r.label, r.reversible))
        r = policy.classify("write_file", {}, contract={"impact": "write", "reversible": False})
        self.assertEqual((2, "L2 不可逆", False), (r.level, r.label, r.reversible))
        r = policy.classify("delete_file", {}, contract={"impact": "destructive", "reversible": False})
        self.assertEqual((2, "L2 不可逆", False), (r.level, r.label, r.reversible))
        r = policy.classify("web_fetch", {}, contract={"impact": "external", "reversible": True})
        self.assertEqual((1, "L1 外部调用", True), (r.level, r.label, r.reversible))
        r = policy.classify("send_msg", {}, contract={"impact": "external", "reversible": False})
        self.assertEqual((2, "L2 不可逆", False), (r.level, r.label, r.reversible))

    def test_classify_fallback_rules_without_contract(self):
        r = policy.classify("danger_thing", {}, is_danger=True, contract={})
        self.assertEqual((2, "L2 不可逆", False), (r.level, r.label, r.reversible))
        r = policy.classify("delete_file", {}, contract={})
        self.assertEqual(2, r.level)  # DANGER_TOOLS 兜底
        r = policy.classify("read_file", {}, contract={})
        self.assertEqual(0, r.level)
        r = policy.classify("write_report", {}, contract={})
        self.assertEqual(1, r.level)
        r = policy.classify("mystery_tool", {}, contract={})
        self.assertEqual(1, r.level)

    def test_override_cannot_downgrade_catastrophic_command(self):
        cfg = {"overrides": {"execute_shell": {"level": 0, "reversible": True}},
               "extra_catastrophic": []}
        r = policy.classify("execute_shell", {"cmd": "rm -rf /"}, config=cfg, contract={})
        self.assertEqual(3, r.level)
        self.assertIn("灾难", r.reason)
        r = policy.classify("execute_shell", {"cmd": "rm -rf ./build"}, config=cfg, contract={})
        self.assertEqual(2, r.level)
        self.assertFalse(r.reversible)

    def test_override_sets_default_level(self):
        cfg = {"overrides": {"custom_tool": {"level": 0, "reversible": True, "reason": "白名单"}},
               "extra_catastrophic": []}
        r = policy.classify("custom_tool", {}, config=cfg, contract={"impact": "write", "reversible": False})
        self.assertEqual((0, True, "白名单"), (r.level, r.reversible, r.reason))

    def test_extra_catastrophic_pattern(self):
        cfg = {"overrides": {}, "extra_catastrophic": [r"danger-zone"]}
        r = policy.classify("execute_shell", {"cmd": "echo danger-zone"}, config=cfg, contract={})
        self.assertEqual(3, r.level)

    # ---------- L0–L3 × audit / shadow / enforce ----------

    def test_mode_level_matrix(self):
        for mode in ("audit", "shadow", "enforce"):
            for level in range(0, 4):
                cfg = {
                    "version": 9,
                    "mode": mode,
                    "block_level": 3,
                    "warn_level": 2,
                    "overrides": {"probe": {"level": level, "reversible": level <= 1}},
                    "extra_catastrophic": [],
                }
                self._use_config(cfg)
                d = policy.evaluate_tool_call("probe", {}, "tester")
                self.assertEqual(level, d.level, (mode, level))
                self.assertEqual(mode == "enforce" and level >= 3, d.blocked, (mode, level))
                expected_warning = (level >= 2) and mode in ("audit", "enforce") and not d.blocked
                self.assertEqual(expected_warning, bool(d.warning), (mode, level))
                self.assertEqual(mode in ("audit", "shadow") and level >= 3, d.would_block, (mode, level))
                self.assertEqual(9, d.policy_version)
                if d.blocked:
                    self.assertIn("拦截", d.reason)

    def test_invalid_mode_falls_back_to_audit(self):
        self._use_config({"mode": "weird", "block_level": 3, "warn_level": 2,
                          "overrides": {"probe": {"level": 2, "reversible": False}}})
        d = policy.evaluate_tool_call("probe", {})
        self.assertEqual("audit", d.mode)
        self.assertFalse(d.blocked)
        self.assertTrue(d.warning)

    # ---------- decision_id / 版本 / 审计落盘 ----------

    def test_decision_id_is_unique_and_exported(self):
        self._use_config({"version": 42, "mode": "audit", "block_level": 3, "warn_level": 2,
                          "overrides": {"probe": {"level": 1, "reversible": True}}})
        d1 = policy.evaluate_tool_call("probe", {})
        d2 = policy.evaluate_tool_call("probe", {})
        for d in (d1, d2):
            self.assertRegex(d.decision_id, r"^dec-[0-9a-f]{12}$")
            data = d.as_dict()
            self.assertEqual(d.decision_id, data["decision_id"])
            self.assertEqual(42, data["policy_version"])
        self.assertNotEqual(d1.decision_id, d2.decision_id)

    def test_audit_log_carries_decision_id(self):
        self._use_config({"version": 7, "mode": "audit", "block_level": 3, "warn_level": 2,
                          "overrides": {"probe": {"level": 2, "reversible": False}}})
        decision = policy.evaluate_tool_call("probe", {"x": 1}, "tester")
        audit = self.tmp / "audit.log"
        security.AUDIT_LOG = str(audit)
        security.log_audit("probe", {"x": 1}, "tester", "ok", 0.01, "success",
                           decision=decision.as_dict())
        security.log_audit("probe", {"x": 1}, "tester", "ok", 0.01, "success")
        lines = [json.loads(x) for x in audit.read_text(encoding="utf-8").splitlines() if x.strip()]
        self.assertEqual(2, len(lines))
        with_decision, plain = lines
        self.assertEqual(decision.decision_id, with_decision["decision_id"])
        self.assertEqual(7, with_decision["policy_version"])
        self.assertEqual("audit", with_decision["policy_mode"])
        self.assertEqual(2, with_decision["policy_level"])
        self.assertFalse(with_decision["policy_blocked"])
        self.assertNotIn("decision_id", plain)
        self.assertTrue(re.search(r"dec-[0-9a-f]{12}", with_decision["decision_id"]))


if __name__ == "__main__":
    unittest.main()