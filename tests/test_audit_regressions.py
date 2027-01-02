# -*- coding: utf-8 -*-
"""Regression tests for defects confirmed by the 2027-01-01 full-repo audit."""
import os
import tempfile
import time
import unittest
from pathlib import Path


def _contract_desc(**over):
    desc = {
        "api_version": "1.0", "kind": "tool", "id": "tool:demo", "version": "1.0.0",
        "title": "demo", "owner": "hcq-core", "source": "unit_test", "trust": "trusted_internal",
        "declaration_source": "explicit",
        "effect": {"impact": "destructive", "reversible": False, "idempotent": False,
                   "verification": "receipt", "compensation": "not_guaranteed"},
        "authorization": {"roles": ["admin"], "identity_required": False, "approval": "action"},
        "execution": {"timeout_seconds": 10, "isolation": "process"},
        "failure": {"error_semantics": ["TOOL_ERROR"], "retry": "none", "recovery": "manual_takeover"},
        "cost": {"class": "low", "budget_units": 1},
        "data": {"classification": "internal", "egress": "none", "secret_in_output": False},
        "compatibility": {"contract": ">=1.0,<2.0", "host": ">=1.0,<2.0"},
        "lifecycle": {"status": "active", "kill_switch": "tool:demo"},
    }
    desc.update(over)
    return desc


class AuditRegressionTest(unittest.TestCase):
    def test_planner_duplicate_ids_terminate_and_stay_unique(self):
        from agent_runtime.planner import _normalize_plan

        raw = {
            "task_name": "去重测试",
            "subtasks": [
                {"id": "s3", "title": "第一步", "goal": "执行第一步"},
                {"id": "s3_2", "title": "第二步", "goal": "执行第二步"},
                {"id": "s3", "title": "第三步", "goal": "执行第三步"},
            ],
        }
        plan = _normalize_plan(raw, "测试目标", 10)
        ids = [s["id"] for s in plan["subtasks"]]
        self.assertEqual(3, len(ids))
        self.assertEqual(3, len(set(ids)))

    def test_memory_hub_forget_rejects_empty_keyword_and_escapes_like(self):
        from memory_hub import MemoryHub

        with tempfile.TemporaryDirectory(prefix="hcq-forget-") as td:
            hub = MemoryHub(root=Path(td))
            normal = hub.record("普通记忆内容 alpha", kind="fact", source="test")
            percent = hub.record("覆盖率 50% 的记忆 beta", kind="fact", source="test")
            res = hub.forget(keyword="   ")
            self.assertEqual("invalid", res["status"])
            self.assertEqual(0, res["forgotten"])
            self.assertNotEqual("forgotten", hub.get(normal["memory_id"])["status"])
            self.assertNotEqual("forgotten", hub.get(percent["memory_id"])["status"])

            res2 = hub.forget(keyword="%")
            self.assertEqual("ok", res2["status"])
            self.assertEqual(1, res2["forgotten"])
            self.assertEqual("active", hub.get(normal["memory_id"])["status"])
            self.assertEqual("forgotten", hub.get(percent["memory_id"])["status"])

    def test_contract_gate_handles_non_dict_and_null_fields(self):
        from governance import contract

        res = contract.evaluate_gate("not-a-dict", runtime={"tool_name": "x"})
        self.assertEqual("deny", res["action"])
        self.assertEqual("CONTRACT_MISSING", res["code"])
        self.assertEqual("x", res["capability"])
        self.assertEqual("high", contract.risk_tier({"data": None}, runtime={}))
        desc = {"kind": "tool", "effect": {"impact": "read"}, "data": None,
                "authorization": None}
        issues = contract._consistency_issues(desc, {"roles": ["admin"]})
        self.assertIsInstance(issues, list)

    def test_downloader_unique_dest_stays_inside_download_dir(self):
        from plugins.core_utils import downloader
        from unittest.mock import patch

        with tempfile.TemporaryDirectory(prefix="hcq-dl-") as td:
            with patch.object(downloader, "DOWNLOAD_DIR", td):
                dest = downloader._unique_dest("../../evil")
                self.assertEqual(td, os.path.dirname(dest))
                self.assertEqual("evil.mp4", os.path.basename(dest))
                dest2 = downloader._unique_dest("..\\..\\bad\\name")
                self.assertEqual(td, os.path.dirname(dest2))
                self.assertTrue(dest2.startswith(td + os.sep))

    def test_admin_param_normalize_does_not_duplicate_key_into_two_params(self):
        from admin_param_utils import _normalize_args

        self.assertEqual({"text": "hi"}, _normalize_args({"text": "hi"}, {"content", "text"}))
        mixed = _normalize_args({"script": "echo hi"}, {"cmd", "script_content"})
        self.assertEqual(1, len(mixed))
        self.assertIn("echo hi", mixed.values())
        self.assertEqual({"cmd": "ls"}, _normalize_args({"command": "ls"}, {"cmd"}))

    def test_file_snapshot_safe_turn_id_rejects_dot_dirs(self):
        from plugins.core_utils.file_snapshot import safe_turn_id

        self.assertEqual("no-turn", safe_turn_id(".."))
        self.assertEqual("no-turn", safe_turn_id("."))
        self.assertEqual("turn-ok_1", safe_turn_id("turn-ok_1"))

    def test_reply_guard_blocks_internal_config_json_dump(self):
        from ai_output_sanitizer import sanitize_output

        raw = '{"cmd": "curl http://127.0.0.1:8083", "arguments": {"token": "abc"}}'
        out = sanitize_output(raw)
        self.assertEqual("系统内部处理中，请重试。", out)
        self.assertNotIn("127.0.0.1", out)
        self.assertNotIn('"cmd"', out)
        self.assertNotIn('"arguments"', out)

    def test_contract_bypass_scope_and_identity_and_quarantine(self):
        from governance import contract

        disabled = _contract_desc(lifecycle={"status": "disabled", "kill_switch": "tool:demo"})
        other = {"approver": "local-admin", "reason": "other", "scope": "tool:other",
                 "expires_at": time.time() + 60}
        d_other = contract.evaluate_gate(disabled, runtime={"tool_name": "demo"}, bypass=other)
        self.assertEqual("deny", d_other["action"])
        self.assertEqual("CAPABILITY_DISABLED", d_other["code"])
        good = dict(other, scope="demo-only")
        d_good = contract.evaluate_gate(disabled, runtime={"tool_name": "demo"}, bypass=good)
        self.assertEqual("allow_with_warning", d_good["action"])

        ext = _contract_desc(id="tool:send",
                             effect={"impact": "external", "reversible": False, "idempotent": False,
                                     "verification": "receipt", "compensation": "not_guaranteed"},
                             data={"classification": "internal", "egress": "external",
                                   "secret_in_output": False},
                             authorization={"roles": ["admin"], "identity_required": True,
                                            "approval": "action"})
        bypass = {"approver": "local-admin", "reason": "emergency", "scope": "tool:send",
                  "expires_at": time.time() + 60}
        d_ext = contract.evaluate_gate(ext, runtime={"tool_name": "send", "is_danger": True},
                                       principal={"authenticated": False}, bypass=bypass)
        self.assertEqual("deny", d_ext["action"])
        self.assertEqual("IDENTITY_REQUIRED", d_ext["code"])

        low = _contract_desc(id="tool:peek",
                             effect={"impact": "read", "reversible": True, "idempotent": True,
                                     "verification": "receipt", "compensation": "none"},
                             authorization={"roles": ["admin"], "identity_required": False,
                                            "approval": "automatic"},
                             lifecycle={"status": "quarantined", "kill_switch": "tool:peek"})
        d_low = contract.evaluate_gate(low, runtime={"tool_name": "peek", "is_danger": False,
                                                     "need_confirm": False, "roles": ["admin"]})
        self.assertEqual("deny", d_low["action"])
        self.assertEqual("CAPABILITY_QUARANTINED", d_low["code"])

    def test_qq_plugin_role_rejects_prefix_spoofing(self):
        from governance import qq_policy

        root = Path(__file__).resolve().parents[1]
        self.assertFalse(qq_policy.plugin_role_allowed(
            "dsh-onebot-qq-evil", "message_channel", root=root)["allowed"])
        self.assertFalse(qq_policy.plugin_role_allowed(
            "dsh-qq-access-evil", "qzone_dynamic", root=root)["allowed"])
        self.assertTrue(qq_policy.plugin_role_allowed(
            "dsh-onebot-qq", "message_channel", root=root)["allowed"])

    def test_data_utils_imports_shutil_for_legacy_auth_sync(self):
        import plugins.data_utils as data_utils

        self.assertTrue(hasattr(data_utils, "shutil"))
        self.assertTrue(callable(data_utils.shutil.copy))


if __name__ == "__main__":
    unittest.main()
