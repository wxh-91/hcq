# -*- coding: utf-8 -*-
"""最新决策口径测试：E2E 硬门禁、扩展准入硬条件、legacy adapter 容忍边界。"""
import json
import tempfile
import time
import unittest
from pathlib import Path

from governance import admission, e2e


def _write_cfg(root, **overrides):
    cfg = {
        "platform_commitment": {
            "level": "single_user_production_with_controlled_inner_extensions",
            "multi_tenant": False, "marketplace": False, "billing": False,
            "platform_shell": False, "external_untrusted_plugins_in_production": False,
        },
        "e2e_gate": {
            "enabled": True, "min_passed_runs": 3, "max_age_hours": 24,
            "required_targets": ["gateway:governance", "gateway:model_chat"],
            "require_real_process": True, "require_gateway": True, "require_model_api": True,
        },
        "legacy_adapter_policy": {
            "allowed": True,
            "scope": ["backend_plugin_package_manifest"],
            "exit_condition": "新包级 manifest 适配器准备完成后替换",
            "tolerance_boundary": "出现问题并影响项目推进时不再允许存在",
        },
        "slo": {
            "window": 50, "min_samples": 5, "tool_success_rate_min": 0.9,
            "p95_latency_ms_max": 1000, "gate_deny_rate_max": 0.5,
            "alert_cooldown_seconds": 300,
        },
    }
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    (Path(root) / "config").mkdir(parents=True, exist_ok=True)
    (Path(root) / "config" / "governance.json").write_text(
        json.dumps(cfg, ensure_ascii=False), encoding="utf-8")


class E2EGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        _write_cfg(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_passed(self, release="rel-e2e-1", n=3):
        from governance import evidence
        for i in range(5):
            evidence.record_outcome(tool_name="probe", status="success", elapsed_ms=10, root=self.root)
        for i in range(n):
            e2e.record_e2e_run(release_id=release, target="gateway:governance", passed=True,
                               checks=["GET /api/governance/overview 200"], real_process=True,
                               via_gateway=True, actor="test", root=self.root)
            e2e.record_e2e_run(release_id=release, target="gateway:model_chat", passed=True,
                               checks=["POST /v1/chat/completions 200"],
                               real_process=True, via_gateway=True, model_api_called=True,
                               provider="test-provider", model="test-model", actor="test",
                               root=self.root)

    def test_no_evidence_blocks_promise_and_never_claims_platform_ready(self):
        gate = e2e.evaluate_e2e_gate(self.root)
        self.assertFalse(gate["ok"])
        self.assertTrue(any("E2E_EVIDENCE_MISSING" in r for r in gate["reasons"]))
        promise = e2e.platform_promise_status(self.root)
        self.assertFalse(promise["single_user_production_claim_allowed"])
        self.assertFalse(promise["platform_production_ready"])
        self.assertEqual("single_user_production_pending_e2e_evidence", promise["claim"])

    def test_three_real_gateway_runs_satisfy_e2e_precondition(self):
        self._seed_passed()
        gate = e2e.evaluate_e2e_gate(self.root)
        self.assertTrue(gate["ok"], gate["reasons"])
        self.assertEqual(6, gate["passed_runs"])
        self.assertEqual(0, gate["failed_runs"])
        promise = e2e.platform_promise_status(self.root)
        self.assertTrue(promise["single_user_production_claim_allowed"])
        self.assertFalse(promise["platform_production_ready"])
        self.assertTrue(promise["hard_constraints_ok"])

    def test_missing_real_flags_fail_closed(self):
        for i in range(3):
            e2e.record_e2e_run(release_id="rel-fake", target="gateway:governance", passed=True,
                               real_process=False, via_gateway=True, root=self.root)
            e2e.record_e2e_run(release_id="rel-fake", target="gateway:model_chat", passed=True,
                               real_process=True, via_gateway=True, model_api_called=False,
                               root=self.root)
        gate = e2e.evaluate_e2e_gate(self.root)
        self.assertFalse(gate["ok"])
        self.assertFalse(gate["targets"]["gateway:governance"]["ok"])
        self.assertFalse(gate["targets"]["gateway:model_chat"]["ok"])

    def test_failed_run_blocks_release_and_no_runtime_freshness_timer(self):
        from governance import evidence
        evidence.record_outcome(tool_name="probe", status="success", elapsed_ms=10, root=self.root)
        self._seed_passed(release="rel-ok")
        gate_old = e2e.evaluate_e2e_gate(self.root, now=time.time() + 30 * 24 * 3600)
        self.assertTrue(gate_old["ok"], gate_old["reasons"])  # 发布证据不做新鲜度过期判定
        self._seed_passed(release="rel-fail")
        e2e.record_e2e_run(release_id="rel-fail", target="gateway:model_chat", passed=False,
                           real_process=True, via_gateway=True, model_api_called=True, root=self.root)
        gate = e2e.evaluate_e2e_gate(self.root)
        self.assertFalse(gate["ok"])
        self.assertTrue(any("E2E_RELEASE_HAS_FAILED_RUN" in r for r in gate["reasons"]))

    def test_hard_constraint_violation_blocks_claim(self):
        _write_cfg(self.root, platform_commitment={"marketplace": True})
        self._seed_passed(release="rel-hard")
        promise = e2e.platform_promise_status(self.root)
        self.assertFalse(promise["single_user_production_claim_allowed"])
        self.assertTrue(any("HARD_CONSTRAINT_VIOLATED" in r for r in promise["reasons"]))

    def test_insufficient_sample_still_not_claimable(self):
        # 只有 1 次真实运行，样本不足，不能宣称已治理/已改善。
        e2e.record_e2e_run(release_id="rel-one", target="gateway:governance", passed=True,
                           real_process=True, via_gateway=True, root=self.root)
        e2e.record_e2e_run(release_id="rel-one", target="gateway:model_chat", passed=True,
                           real_process=True, via_gateway=True, model_api_called=True, root=self.root)
        gate = e2e.evaluate_e2e_gate(self.root)
        self.assertFalse(gate["ok"])
        self.assertTrue(any("INSUFFICIENT" in r for r in gate["reasons"]))
        promise = e2e.platform_promise_status(self.root)
        self.assertFalse(promise["single_user_production_claim_allowed"])


class ExtensionAdmissionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        _write_cfg(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def _desc(self, **kw):
        d = {
            "id": "plugin:demo", "kind": "plugin", "title": "demo",
            "source": "engine_plugin:plugins_v2", "trust": "trusted_internal",
            "lifecycle": {"status": "active", "kill_switch": "plugin:demo",
                          "grayscale": "canary allowlist", "rollback": "restore_previous_snapshot"},
        }
        d.update(kw)
        return d

    def test_complete_extension_still_requires_capability_e2e_evidence(self):
        d = self._desc()
        r = admission.evaluate_extension_admission(d, root=self.root)
        self.assertFalse(r["admitted"])
        self.assertEqual(["MISSING_E2E_VERIFIED"], r["reasons"])
        e2e.record_e2e_run(release_id="rel-ext", target="plugin:demo", passed=True,
                           checks=["real call ok"], real_process=True, via_gateway=True,
                           root=self.root)
        r2 = admission.evaluate_extension_admission(d, root=self.root)
        self.assertTrue(r2["admitted"], r2)

    def test_missing_grayscale_rollback_or_kill_switch_blocks_admission(self):
        e2e.record_e2e_run(release_id="rel-ext2", target="plugin:demo", passed=True,
                           real_process=True, via_gateway=True, root=self.root)
        for field in ("grayscale", "rollback", "kill_switch"):
            life = {"status": "active", "kill_switch": "plugin:demo",
                    "grayscale": "canary", "rollback": "snapshot"}
            life[field] = ""
            r = admission.evaluate_extension_admission(self._desc(lifecycle=life), root=self.root)
            self.assertFalse(r["admitted"], field)
            expected = "MISSING_EMERGENCY_STOP" if field == "kill_switch" else "MISSING_%s" % field.upper()
            self.assertIn(expected, r["reasons"], (field, r["reasons"]))
        r = admission.evaluate_extension_admission(self._desc(trust="external_unreviewed"), root=self.root)
        self.assertFalse(r["admitted"])
        self.assertIn("MISSING_TRUSTED", r["reasons"])

    def test_legacy_adapter_allowed_then_blocked_by_progress_incident(self):
        st = admission.legacy_adapter_status(self.root)
        self.assertTrue(st["allowed"])
        self.assertIn("exit_condition", st)
        self.assertIn("tolerance_boundary", st)
        admission.record_legacy_incident(summary="适配器异常拖慢迁移", affects_progress=True,
                                         actor="test", root=self.root)
        st2 = admission.legacy_adapter_status(self.root)
        self.assertFalse(st2["allowed"])
        self.assertEqual(1, st2["blocking_incidents"])


if __name__ == "__main__":
    unittest.main()