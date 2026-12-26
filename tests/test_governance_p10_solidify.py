# -*- coding: utf-8 -*-
"""最终决策口径固化测试：发布门禁（非运行时持续判定）、模式、如实披露、QQ 群 NapCat 策略、预算待讨论。"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from governance import admission, e2e, evidence, qq_policy

REPO = Path("/home/wxh/robot")


def _write_cfg(root):
    cfg = {
        "current_mode": "single_user",
        "operating_modes": {
            "single_user": {"priority": "capability_ceiling", "security": "non_negotiable_baseline"},
            "multi_user": {"priority": "security_boundary", "capability": "under_security"},
        },
        "platform_commitment": {
            "level": "single_user_production_with_controlled_inner_extensions",
            "multi_tenant": False, "marketplace": False, "billing": False,
            "platform_shell": False, "external_untrusted_plugins_in_production": False,
        },
        "e2e_gate": {
            "enabled": True, "scope": "release_only", "min_passed_runs": 3,
            "required_targets": ["gateway:governance", "gateway:model_chat"],
            "require_real_process": True, "require_gateway": True, "require_model_api": True,
        },
        "legacy_adapter_policy": {
            "allowed": True,
            "scope": ["backend_plugin_package_manifest"],
            "exit_condition": "新包级 manifest 适配器准备完成后替换",
            "tolerance_boundary": "出现问题并影响项目推进时不再允许存在",
        },
    }
    (Path(root) / "config").mkdir(parents=True, exist_ok=True)
    (Path(root) / "config" / "governance.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")


class ReleaseGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        _write_cfg(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def _seed(self, release="rel-ok", n=3):
        for _ in range(n):
            e2e.record_e2e_run(release_id=release, target="gateway:governance", passed=True,
                               real_process=True, via_gateway=True, root=self.root)
            e2e.record_e2e_run(release_id=release, target="gateway:model_chat", passed=True,
                               real_process=True, via_gateway=True, model_api_called=True, root=self.root)

    def test_release_claim_has_no_runtime_freshness_or_slo_dependency(self):
        self._seed()
        p = e2e.platform_promise_status(self.root)
        self.assertTrue(p["single_user_production_claim_allowed"], p["reasons"])
        self.assertEqual("verified", p["claim_state"])
        self.assertFalse(p["platform_production_ready"])
        self.assertNotIn("runtime_trust", p)
        self.assertIn("发布门禁", p["release_evidence_policy"])
        # 不做新鲜度/滚动窗口判定：同一发布证据在任意时间点仍按发布门禁评估
        self.assertTrue(e2e.evaluate_e2e_gate(self.root, now=time.time() + 365 * 24 * 3600)["ok"])
        self.assertTrue(e2e.platform_promise_status(self.root, now=time.time() + 365 * 24 * 3600)
                        ["single_user_production_claim_allowed"])
        # SLO 样本不足只作为健康度事实，不冒充持续承诺
        self.assertEqual("insufficient_samples", __import__("governance.slo", fromlist=["x"]).evaluate_slo(self.root)["status"])

    def test_no_evidence_blocks_release_claim(self):
        p = e2e.platform_promise_status(self.root)
        self.assertFalse(p["single_user_production_claim_allowed"])
        self.assertEqual("pending_release_gate", p["claim_state"])
        self.assertTrue(any("E2E_EVIDENCE_MISSING" in r for r in p["reasons"]))

    def test_latest_release_must_have_its_own_evidence(self):
        self._seed(release="rel-a")
        self.assertTrue(e2e.evaluate_e2e_gate(self.root)["ok"])
        # 新发布只有一条证据时必须重新取得完整发布证据，不能沿用旧发布
        e2e.record_e2e_run(release_id="rel-b", target="gateway:governance", passed=True,
                           real_process=True, via_gateway=True, root=self.root)
        gate = e2e.evaluate_e2e_gate(self.root)
        self.assertFalse(gate["ok"])
        self.assertEqual("rel-b", gate["release_id"])
        self.assertFalse(e2e.platform_promise_status(self.root)["single_user_production_claim_allowed"])

    def test_missing_real_flags_or_failed_run_blocks_release(self):
        for _ in range(3):
            e2e.record_e2e_run(release_id="rel-fake", target="gateway:governance", passed=True,
                               real_process=False, via_gateway=True, root=self.root)
            e2e.record_e2e_run(release_id="rel-fake", target="gateway:model_chat", passed=True,
                               real_process=True, via_gateway=True, model_api_called=False, root=self.root)
        gate = e2e.evaluate_e2e_gate(self.root)
        self.assertFalse(gate["ok"])
        self.assertFalse(gate["targets"]["gateway:governance"]["ok"])
        self.assertFalse(gate["targets"]["gateway:model_chat"]["ok"])

    def test_failed_run_blocks_release(self):
        self._seed(release="rel-fail")
        e2e.record_e2e_run(release_id="rel-fail", target="gateway:model_chat", passed=False,
                           real_process=True, via_gateway=True, model_api_called=True, root=self.root)
        gate = e2e.evaluate_e2e_gate(self.root)
        self.assertFalse(gate["ok"])
        self.assertTrue(any("E2E_RELEASE_HAS_FAILED_RUN" in r for r in gate["reasons"]))

    def test_hard_constraint_violation_blocks_claim(self):
        _write_cfg(self.root)
        cfg = json.loads((Path(self.root) / "config" / "governance.json").read_text(encoding="utf-8"))
        cfg["platform_commitment"]["marketplace"] = True
        (Path(self.root) / "config" / "governance.json").write_text(json.dumps(cfg), encoding="utf-8")
        self._seed(release="rel-hard")
        p = e2e.platform_promise_status(self.root)
        self.assertFalse(p["single_user_production_claim_allowed"])
        self.assertEqual("blocked", p["claim_state"])
        self.assertTrue(any("HARD_CONSTRAINT_VIOLATED" in r for r in p["reasons"]))


class DisclosureAndLegacyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        _write_cfg(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_truthful_disclosure_and_legacy_no_deadline(self):
        desc = {
            "id": "plugin:demo", "kind": "plugin", "title": "demo",
            "source": "engine_plugin:plugins_v2", "trust": "trusted_internal",
            "lifecycle": {"status": "active", "kill_switch": "plugin:demo", "rollback": "snapshot"},
        }
        r = admission.evaluate_extension_admission(desc, root=self.root)
        self.assertFalse(r["admitted"])
        self.assertEqual("运行中、未获生产准入", r["production_claim"])
        rep = admission.extension_admission_report(REPO)
        self.assertEqual(17, rep["summary"]["runtime_active_unadmitted"])
        self.assertEqual("运行中、未获生产准入", rep["summary"]["disclosure"])
        st = admission.legacy_adapter_status(self.root)
        self.assertTrue(st["no_deadline"])
        self.assertTrue(st["no_review_signal"])
        self.assertTrue(st["do_not_default_to_permanent"])

    def test_repo_config_final_boundaries(self):
        cfg = json.loads((REPO / "config" / "governance.json").read_text(encoding="utf-8"))
        self.assertEqual("single_user", cfg["current_mode"])
        self.assertEqual("capability_ceiling", cfg["operating_modes"]["single_user"]["priority"])
        self.assertEqual("security_boundary", cfg["operating_modes"]["multi_user"]["priority"])
        # 真实 API 频次偏好不属于 HCQ 系统治理配置
        self.assertNotIn("real_api_policy", cfg)
        # 发布门禁而非运行时持续判定
        eg = cfg["e2e_gate"]
        self.assertEqual("release_only", eg["scope"])
        for removed in ("freshness_hours", "continuous_window_hours", "require_runtime_slo", "max_age_hours"):
            self.assertNotIn(removed, eg)
        # 端侧模式与三层归类
        self.assertEqual("multi_user", cfg["endpoint_modes"]["qq_group"]["mode"])
        self.assertEqual("multi_user", cfg["endpoint_modes"]["qq_private"]["mode"])
        self.assertEqual("single_user", cfg["endpoint_modes"]["mobile"]["mode"])
        self.assertEqual("single_user", cfg["endpoint_modes"]["pc"]["mode"])
        self.assertIn("system_governance", cfg["three_layer_classification"])
        self.assertIn("agent_behavior_reminder", cfg["three_layer_classification"])
        self.assertIn("user_personal_agreement", cfg["three_layer_classification"])
        self.assertTrue(cfg["legacy_adapter_policy"]["no_deadline"])


class QqPolicyTest(unittest.TestCase):
    def test_group_role_never_maps_to_admin(self):
        owner = qq_policy.resolve_principal("10001", group_role="owner", unique_admin_qq="99999")
        self.assertFalse(owner["is_admin"])
        self.assertEqual("normal_user", owner["permission"])
        admin = qq_policy.resolve_principal("99999", group_role="member", unique_admin_qq="99999")
        self.assertTrue(admin["is_admin"])
        self.assertEqual("admin", admin["permission"])
        self.assertEqual("qq:99999", admin["user_id"])

    def test_task_scope_is_per_group_and_user_with_ttl_cleanup(self):
        self.assertEqual("qq_group:888:user:10001", qq_policy.task_scope(888, "10001"))
        now = time.time()
        expired = qq_policy.expired_scopes({"qq_group:888:user:1": now - 25 * 3600,
                                             "qq_group:888:user:2": now - 60}, now=now)
        self.assertEqual(["qq_group:888:user:1"], expired)

    def test_group_at_trigger_variants_and_empty_at(self):
        bot = "10000"
        base = {"post_type": "message", "message_type": "group", "user_id": 12345,
                "group_id": 888, "message_id": 7, "time": 1700000000}
        ev1 = dict(base, message=[{"type": "at", "data": {"qq": bot}},
                                  {"type": "text", "data": {"text": "， 今天吃啥"}}])
        p1 = qq_policy.parse_group_trigger(ev1, bot)
        self.assertTrue(p1["triggered"])
        self.assertEqual("今天吃啥", p1["text"])
        self.assertFalse(p1["empty_after_at"])
        # 只有 @ 加空格/逗号/句号，也触发并记录；只 @ 没内容也触发
        for tail in ("", " ", "，", "。", "...", "？"):
            ev = dict(base, message=[{"type": "at", "data": {"qq": bot}},
                                     {"type": "text", "data": {"text": tail}}])
            p = qq_policy.parse_group_trigger(ev, bot)
            self.assertTrue(p["triggered"], repr(tail))
            self.assertTrue(p["empty_after_at"], repr(tail))
            rec = qq_policy.sanitize_group_record(ev, bot)
            self.assertIsNotNone(rec, repr(tail))
            self.assertEqual("", rec["text"])
        # CQ 码字符串形式
        cq = dict(base, message="[CQ:at,qq=10000] ，")
        pcq = qq_policy.parse_group_trigger(cq, bot)
        self.assertTrue(pcq["triggered"])
        self.assertTrue(pcq["empty_after_at"])
        # 没有 @ 不触发
        plain = dict(base, message=[{"type": "text", "data": {"text": "闲聊"}}])
        self.assertFalse(qq_policy.parse_group_trigger(plain, bot)["triggered"])

    def test_group_data_boundary_only_records_member_ai_chat(self):
        bot = "10000"
        event = {"post_type": "message", "message_type": "group", "user_id": 12345,
                 "group_id": 888, "group_name": "测试群", "message_id": 7, "time": 1700000000,
                 "message": [{"type": "at", "data": {"qq": bot}},
                             {"type": "text", "data": {"text": "你好"}}]}
        self.assertTrue(qq_policy.is_recordable_group_message(event, bot))
        rec = qq_policy.sanitize_group_record(event, bot)
        self.assertEqual({"surface", "group_id", "user_id", "message_id", "timestamp", "text"}, set(rec))
        self.assertNotIn("group_name", rec)
        self.assertEqual("你好", rec["text"])
        notice = {"post_type": "notice", "notice_type": "group_increase", "group_id": 888, "user_id": 1}
        self.assertFalse(qq_policy.is_recordable_group_message(notice, bot))
        with_announcement = dict(event, announcement="群公告")
        self.assertFalse(qq_policy.is_recordable_group_message(with_announcement, bot))
        self.assertIsNone(qq_policy.sanitize_group_record(with_announcement, bot))

    def test_group_delivery_is_sanitized_and_final_only(self):
        raw = ("trace: step=internal\n最终产物：已生成\n路径 /home/wxh/robot/secret/out.md\n"
               "key sk-abcdefghijklmnop\n日志: internal log line")
        out = qq_policy.sanitize_group_delivery(raw)
        self.assertIn("最终产物：已生成", out)
        self.assertNotIn("/home/", out)
        self.assertNotIn("sk-abc", out)
        self.assertNotIn("trace:", out.lower())
        self.assertNotIn("日志:", out)
        policy = qq_policy.load_policy(REPO)
        self.assertTrue(policy["group_delivery"]["final_products_only"])
        self.assertTrue(policy["group_delivery"]["redact_content"])
        self.assertIn("keys_and_secrets", policy["group_delivery"]["forbidden_content"])

    def test_group_vs_private_and_meme_db_policy(self):
        g_work = qq_policy.classify_request("group", "workflow")
        self.assertFalse(g_work["allowed"])
        self.assertEqual("private", g_work["redirect"])
        self.assertTrue(g_work["requires_friend"])
        self.assertTrue(qq_policy.classify_request("group", "chat")["allowed"])
        p_work_no_friend = qq_policy.classify_request("private", "deliverable", is_friend=False)
        self.assertFalse(p_work_no_friend["allowed"])
        self.assertEqual("FRIEND_REQUIRED_FOR_WORKFLOW", p_work_no_friend["reason"])
        self.assertTrue(qq_policy.classify_request("private", "deliverable", is_friend=True)["allowed"])
        policy = qq_policy.load_policy(REPO)
        self.assertFalse(policy["meme_database"]["is_qq_test_prerequisite"])
        self.assertTrue(policy["meme_database"]["must_not_bypass_data_boundary_or_approval"])
        self.assertEqual("normal_qq_official_no_governance_intervention",
                         policy["responsibility_split"]["private"]["friend_flow"])

    def test_container_tool_isolation_and_policy_only_status(self):
        self.assertTrue(qq_policy.tool_allowed_in_group("web_search", is_danger=False, category="search")["allowed"])
        denied = qq_policy.tool_allowed_in_group("system_status", category="system")
        self.assertFalse(denied["allowed"])
        self.assertFalse(qq_policy.tool_allowed_in_group("powershell", is_danger=True, category="windows")["allowed"])
        owner = qq_policy.tool_allowed_in_group("powershell", is_danger=True, category="windows", is_owner=True)
        self.assertTrue(owner["allowed"])
        self.assertTrue(owner["outside_container_required"])
        approved = qq_policy.tool_allowed_in_group("powershell", is_danger=True, external_approval=True)
        self.assertTrue(approved["allowed"])
        policy = qq_policy.load_policy(REPO)
        self.assertEqual("napcat", policy["route"])
        self.assertEqual("policy_only_not_deployed", policy["deployment_status"])
        self.assertTrue(policy["isolation_evidence_required_before_deployment"])
        self.assertTrue(policy["runtime_isolation"]["containerized"])
        self.assertTrue(policy["runtime_isolation"]["no_host_access"])
        for item in ("windows_host", "wsl_host", "personal_files", "android", "system_control", "keys_and_secrets"):
            self.assertIn(item, policy["runtime_isolation"]["forbidden_access"])
        self.assertEqual("security_boundary", policy["safety_priority"])

    def test_budget_not_hard_enforced_pending_discussion(self):
        controls = qq_policy.resource_controls(REPO)
        self.assertEqual("pending_research_and_user_discussion", controls["status"])
        self.assertFalse(controls["enforced"])
        for key in ("rate_limit_per_minute", "max_queue_per_group", "max_concurrent_per_group",
                    "max_concurrent_per_user", "daily_token_budget_per_user", "daily_token_budget_per_group"):
            self.assertIsNone(controls.get(key), key)
        self.assertIn("群场景限流", controls["discussion_scope"])
        self.assertIn("真实 API 资金约束", controls["discussion_scope"])

    def test_multi_user_extension_classification(self):
        rep = admission.extension_admission_report(REPO)
        self.assertEqual(17, rep["summary"]["runtime_active_unadmitted"])
        self.assertEqual(2, rep["summary"]["multi_user_allowed"])
        self.assertEqual(17, rep["summary"]["multi_user_local_only"])
        self.assertIn("package:info_retrieval", rep["multi_user"]["allowed"])
        self.assertIn("package:crawler", rep["multi_user"]["allowed"])
        self.assertNotIn("package:windows_control", rep["multi_user"]["allowed"])
        self.assertNotIn("package:qq_chat_export", rep["multi_user"]["allowed"])
        local = qq_policy.classify_extension_for_multi_user("package:windows_control")
        self.assertFalse(local["allowed_in_multi_user"])
        self.assertTrue(local["old_local_tool_blocked"])
        general = qq_policy.classify_extension_for_multi_user("package:info_retrieval")
        self.assertTrue(general["allowed_in_multi_user"])
        self.assertTrue(general["within_security_boundary_required"])
        unknown = qq_policy.classify_extension_for_multi_user("package:not_classified")
        self.assertFalse(unknown["allowed_in_multi_user"])
        policy = qq_policy.load_policy(REPO)
        mup = policy["multi_user_extension_policy"]
        self.assertTrue(mup["github_napcat_plugins_reference_only"])
        self.assertTrue(mup["no_direct_admission_from_search"])
        self.assertTrue(mup["new_plugins_required_for_multi_user"])


if __name__ == "__main__":
    unittest.main()