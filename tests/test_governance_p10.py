# -*- coding: utf-8 -*-
"""P10 受控可扩展治理底座测试（确定性、不调模型、不花钱）。

Run: cd /home/wxh/robot && venv310/bin/python -m unittest tests.test_governance_p10 -v
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path("/home/wxh/robot")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from governance import catalog, contract, evidence, identity, integration, runtime_state, skills  # noqa: E402
from governance.identity import Principal  # noqa: E402


def _valid_desc(**over):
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


class ContractGateTest(unittest.TestCase):
    def test_missing_contract_denied(self):
        d = contract.evaluate_gate(None, runtime={"tool_name": "x"})
        self.assertEqual(d["action"], "deny")
        self.assertEqual(d["code"], "CONTRACT_MISSING")

    def test_complete_high_risk_allowed(self):
        d = contract.evaluate_gate(_valid_desc(), runtime={"tool_name": "demo", "is_danger": True,
                                                           "need_confirm": True, "roles": ["admin"]},
                                   principal={"authenticated": True, "role": "admin", "user_id": "u"})
        self.assertEqual(d["action"], "allow", d)
        self.assertEqual(d["risk_tier"], "high")

    def test_high_risk_incomplete_denied(self):
        bad = _valid_desc()
        bad["failure"] = {"error_semantics": [], "retry": "none"}
        d = contract.evaluate_gate(bad, runtime={"tool_name": "demo", "is_danger": True})
        self.assertEqual(d["action"], "deny")
        self.assertEqual(d["code"], "CONTRACT_INCOMPLETE")

    def test_low_risk_incomplete_warns_only_and_mismatch_denied(self):
        low = _valid_desc(id="tool:peek", effect={"impact": "read", "reversible": True, "idempotent": True,
                                                  "verification": "receipt", "compensation": "none"},
                          authorization={"roles": ["admin", "member"], "identity_required": False,
                                         "approval": "automatic"})
        low["cost"] = {"class": "wat", "budget_units": 1}
        d = contract.evaluate_gate(low, runtime={"tool_name": "peek", "is_danger": False,
                                                 "need_confirm": False, "roles": ["admin"]})
        self.assertEqual(d["action"], "deny")
        self.assertEqual(d["code"], "CONTRACT_MISMATCH")
        low["authorization"]["roles"] = ["admin"]
        d2 = contract.evaluate_gate(low, runtime={"tool_name": "peek", "is_danger": False,
                                                  "need_confirm": False, "roles": ["admin"]})
        self.assertEqual(d2["action"], "allow_with_warning")
        self.assertEqual(d2["code"], "CONTRACT_WARN")

    def test_declared_behavior_mismatch_quarantined(self):
        read_desc = _valid_desc(effect={"impact": "read", "reversible": True, "idempotent": True,
                                        "verification": "receipt", "compensation": "none"},
                                authorization={"roles": ["admin"], "identity_required": False,
                                               "approval": "automatic"})
        d = contract.evaluate_gate(read_desc, runtime={"tool_name": "demo", "is_danger": True,
                                                       "need_confirm": False, "roles": ["admin"]})
        self.assertEqual(d["action"], "deny")
        self.assertEqual(d["code"], "CONTRACT_MISMATCH")

    def test_incompatible_host_denied(self):
        bad = _valid_desc(compatibility={"contract": ">=1.0,<2.0", "host": ">=2.0,<3.0"})
        d = contract.evaluate_gate(bad, runtime={"tool_name": "demo", "is_danger": True})
        self.assertEqual(d["action"], "deny")
        self.assertEqual(d["code"], "CONTRACT_INCOMPATIBLE")

    def test_unauthenticated_egress_denied(self):
        ext = _valid_desc(id="tool:send",
                          effect={"impact": "external", "reversible": False, "idempotent": False,
                                  "verification": "receipt", "compensation": "not_guaranteed"},
                          data={"classification": "internal", "egress": "external", "secret_in_output": False},
                          authorization={"roles": ["admin"], "identity_required": True, "approval": "action"})
        d = contract.evaluate_gate(ext, runtime={"tool_name": "send", "is_danger": True},
                                   principal={"authenticated": False, "role": "", "user_id": ""})
        self.assertEqual(d["action"], "deny")
        self.assertEqual(d["code"], "IDENTITY_REQUIRED")
        d2 = contract.evaluate_gate(ext, runtime={"tool_name": "send", "is_danger": True},
                                    principal={"authenticated": True, "role": "member", "user_id": "m"})
        self.assertEqual(d2["action"], "deny")
        self.assertEqual(d2["code"], "FORBIDDEN")

    def test_emergency_bypass_requires_scope_expiry_approver(self):
        bad = _valid_desc(lifecycle={"status": "disabled", "kill_switch": "tool:demo"})
        bypass = {"approver": "local-admin", "reason": "应急", "scope": "demo-only",
                  "expires_at": time.time() + 60}
        d = contract.evaluate_gate(bad, runtime={"tool_name": "demo", "is_danger": True,
                                                 "need_confirm": False, "roles": ["admin"]}, bypass=bypass)
        self.assertEqual(d["action"], "allow_with_warning")
        self.assertEqual(d["code"], "EMERGENCY_BYPASS")
        expired = dict(bypass, expires_at=time.time() - 1)
        d2 = contract.evaluate_gate(bad, runtime={"tool_name": "demo", "is_danger": True,
                                                  "need_confirm": False, "roles": ["admin"]}, bypass=expired)
        self.assertEqual(d2["action"], "deny")

    def test_version_range(self):
        self.assertTrue(contract.version_in_range("1.0", ">=1.0,<2.0"))
        self.assertTrue(contract.version_in_range("1.5.2", ">=1.0,<2.0"))
        self.assertFalse(contract.version_in_range("2.0.0", ">=1.0,<2.0"))
        self.assertFalse(contract.version_in_range("", ">=1.0,<2.0"))
        self.assertFalse(contract.version_in_range("1.0", "bad-spec"))


class CatalogTest(unittest.TestCase):
    def test_catalog_covers_all_tracks_and_active_tools_pass(self):
        cat = catalog.build_catalog(ROOT)
        s = cat.summary()
        self.assertEqual(s["errors"], [])
        for kind in ("tool", "plugin", "package", "skill"):
            self.assertIn(kind, s["kinds"])
        self.assertGreaterEqual(s["sources"].get("tool_registry", 0), 80)
        for d in cat.items.values():
            if d.get("kind") != "tool" or (d.get("lifecycle") or {}).get("status") != "active":
                continue
            dec = contract.evaluate_gate(d, runtime=d["metadata"]["runtime"],
                                         principal={"authenticated": True, "role": "admin", "user_id": "u"},
                                         extra_issues=cat.gate_issues(d["id"]))
            self.assertNotEqual(dec["action"], "deny", "%s -> %s" % (d["id"], dec))
        dsh = [x for x in cat.items.values() if x.get("source") == "dsh_gateway"]
        for d in dsh:
            self.assertEqual(d["trust"], "external_unreviewed")
            self.assertEqual(d["lifecycle"]["status"], "review_required")
        matrix = cat.compat_matrix()
        self.assertEqual(len(matrix), len(cat.items))
        self.assertTrue(all(r["compatible"] for r in matrix))


class IdentityTest(unittest.TestCase):
    def setUp(self):
        self.headers = {"x-hcq-internal": "tok-123", "x-user-id": "owner-1",
                        "x-user-role": "admin", "x-auth-source": "gateway"}

    def test_loopback_is_explicit_trusted_owner(self):
        p = identity.resolve_http_principal({}, "127.0.0.1", token_value="tok-123")
        self.assertTrue(p.is_admin())
        self.assertEqual(p.source, "loopback")

    def test_remote_without_token_unauthenticated(self):
        p = identity.resolve_http_principal({"x-user-id": "admin", "x-user-role": "admin"},
                                            "192.168.1.50", token_value="tok-123")
        self.assertFalse(p.authenticated)
        self.assertEqual(p.source, "unauthenticated")

    def test_valid_internal_token_trusts_identity_headers(self):
        p = identity.resolve_http_principal(self.headers, "192.168.1.50", token_value="tok-123")
        self.assertTrue(p.is_admin())
        self.assertEqual(p.user_id, "owner-1")
        self.assertEqual(p.source, "gateway")

    def test_invalid_token_on_loopback_not_trusted(self):
        h = dict(self.headers, **{"x-hcq-internal": "wrong"})
        p = identity.resolve_http_principal(h, "127.0.0.1", token_value="tok-123")
        self.assertFalse(p.authenticated)
        self.assertEqual(p.source, "invalid_internal_token")

    def test_valid_token_missing_user_rejected(self):
        h = {"x-hcq-internal": "tok-123", "x-user-role": "admin"}
        p = identity.resolve_http_principal(h, "192.168.1.50", token_value="tok-123")
        self.assertFalse(p.authenticated)
        self.assertEqual(p.source, "invalid_internal_identity")

    def test_member_is_not_admin(self):
        h = dict(self.headers, **{"x-user-role": "member"})
        p = identity.resolve_http_principal(h, "192.168.1.50", token_value="tok-123")
        self.assertTrue(p.authenticated)
        self.assertFalse(p.is_admin())


class EvidenceStateTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="hcq_gov_ev_"))

    def test_append_verify_and_redact(self):
        evidence.append_event(kind="gate_decision", action="tool_execute", actor="u1",
                              capability="tool:demo", decision="deny",
                              meta={"password": "p@ss", "note": "token=sk-abcdefghijk",
                                    "nested": {"api_key": "raw"}}, root=self.root)
        evidence.append_event(kind="outcome", action="tool_execute", actor="u1",
                              capability="tool:demo", decision="success",
                              meta={"status": "success", "elapsed_ms": 12.5}, root=self.root)
        v = evidence.verify_chain(self.root)
        self.assertTrue(v["ok"], v)
        self.assertEqual(v["count"], 2)
        rows = evidence.tail(10, root=self.root)
        raw = json.dumps(rows[0], ensure_ascii=False)
        self.assertNotIn("p@ss", raw)
        self.assertNotIn("sk-abcdefghijk", raw)
        self.assertEqual(rows[0]["meta"]["password"], "***")
        self.assertEqual(rows[0]["meta"]["nested"]["api_key"], "***")
        p = evidence.evidence_path(self.root)
        lines = p.read_text(encoding="utf-8").splitlines()
        rec = json.loads(lines[0])
        rec["reason"] = "tampered"
        lines[0] = json.dumps(rec, ensure_ascii=False)
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertFalse(evidence.verify_chain(self.root)["ok"])

    def test_disable_and_bypass(self):
        res = runtime_state.set_disabled("tools", "execute_shell", True, actor="local-admin",
                                         reason="test", root=self.root)
        self.assertTrue(res["ok"])
        self.assertTrue(runtime_state.is_tool_disabled("execute_shell", root=self.root))
        self.assertFalse(runtime_state.is_tool_disabled("read_file", root=self.root))
        runtime_state.set_disabled("packages", "package:clock", True, actor="local-admin", root=self.root)
        self.assertTrue(runtime_state.is_tool_disabled("x", "package:clock", root=self.root))
        runtime_state.grant_bypass("tool:execute_shell", approver="local-admin", reason="维修",
                                   scope="tool:execute_shell", ttl_seconds=5, root=self.root)
        self.assertTrue(runtime_state.active_bypass("tool:execute_shell", "execute_shell", root=self.root))
        runtime_state.revoke_bypass("tool:execute_shell", actor="local-admin", root=self.root)
        self.assertFalse(runtime_state.active_bypass("tool:execute_shell", "execute_shell", root=self.root))
        self.assertEqual(evidence.verify_chain(self.root)["count"], 4)


class IntegrationGateTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="hcq_gov_gate_"))

    def test_tool_gate_writes_evidence_and_honors_disable(self):
        info = {"name": "demo_tool", "description": "demo", "category": "system_ops",
                "is_danger": False, "need_confirm": False, "is_active": True,
                "roles": ["admin", "member"], "module_path": "plugins.core_utils.demo",
                "contract_json": json.dumps({"impact": "read", "reversible": True, "idempotent": True})}
        dec = integration.check_tool_gate("demo_tool", info, args={"path": "/x"},
                                          sender_id="1556998894", root=self.root)
        self.assertEqual(dec["action"], "allow", dec)
        rows = evidence.tail(10, root=self.root, kind="gate_decision")
        self.assertEqual(rows[-1]["decision"], "allow")
        self.assertEqual(rows[-1]["meta"]["arg_keys"], ["path"])
        runtime_state.set_disabled("tools", "demo_tool", True, actor="local-admin", root=self.root)
        dec2 = integration.check_tool_gate("demo_tool", info, args={}, sender_id="1556998894", root=self.root)
        self.assertEqual(dec2["action"], "deny")
        self.assertEqual(dec2["code"], "CAPABILITY_DISABLED")

    def test_engine_native_gate(self):
        dec = integration.check_engine_tool_gate("read_file", {"user_id": "u1", "role": "member"},
                                                 {"path": "x"}, root=self.root)
        self.assertEqual(dec["action"], "allow")
        dec2 = integration.check_engine_tool_gate("shell", {"user_id": "u1", "role": "member"},
                                                  {"cmd": "ls"}, root=self.root)
        self.assertEqual(dec2["action"], "deny")
        self.assertEqual(dec2["code"], "FORBIDDEN")
        dec3 = integration.check_engine_tool_gate("shell", {"user_id": "local-admin", "role": "admin"},
                                                  {"cmd": "ls"}, root=self.root)
        self.assertEqual(dec3["action"], "allow", dec3)


class SkillLayerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="hcq_gov_skill_"))
        (self.root / "skills").mkdir()

    def test_builtin_skills_valid_and_advisory(self):
        rows = skills.list_skills(ROOT)
        self.assertGreaterEqual(len(rows), 3)
        for r in rows:
            self.assertTrue(r["valid"], r)
            self.assertEqual(r["manifest"]["mode"], "advisory")
            self.assertEqual(r["manifest"]["status"], "active")

    def test_validation_rejects_privilege_escalation_and_unapproved_binding(self):
        base = {
            "api_version": "1.0", "id": "bad-skill", "version": "1.0.0", "title": "x",
            "summary": "x", "mode": "advisory", "status": "active", "owner": "u",
            "scope": {"capabilities": ["tool:read_file"]}, "principles": ["p"], "steps": ["s"],
            "acceptance": ["a"], "failure_branches": ["f"],
            "compatibility": {"skill_api": ">=1.0,<2.0"},
        }
        self.assertEqual([], skills.validate_skill(base))
        with_perm = dict(base, permissions=["*"])
        self.assertIn("SKILL_FORBIDDEN_FIELD", [i["code"] for i in skills.validate_skill(with_perm)])
        with_tools = copy.deepcopy(base)
        with_tools["scope"]["tools"] = ["execute_shell"]
        self.assertIn("SKILL_FORBIDDEN_FIELD", [i["code"] for i in skills.validate_skill(with_tools)])
        binding = copy.deepcopy(base)
        binding["mode"] = "binding"
        self.assertIn("SKILL_BINDING_NOT_APPROVED", [i["code"] for i in skills.validate_skill(binding)])
        wide = copy.deepcopy(base)
        wide.update(mode="binding", approved_by="local-admin", approved_at="2026-12-20",
                    approval_ref="manual-1")
        wide["scope"] = {"capabilities": ["*"]}
        self.assertIn("SKILL_BINDING_SCOPE_TOO_WIDE", [i["code"] for i in skills.validate_skill(wide)])

    def test_candidate_only_then_admin_approval_creates_formal_skill(self):
        sub = skills.submit_candidate(
            title="网页截图排错", summary="候选", scope={"capabilities": ["tool:read_file"],
                                                      "keywords": ["网页截图", "排错"]},
            principles=["p"], steps=["检查输出文件", "核对尺寸"], acceptance=["文件非空"],
            failure_branches=["返回错误"], source_trace="trace-1", actor="experience_bank",
            root=self.root)
        self.assertTrue(sub["ok"], sub)
        cid = sub["candidate_id"]
        self.assertEqual(skills.select_skills(root=self.root, goal="网页截图排错"), [])
        self.assertEqual(skills.list_candidates(self.root)[0]["status"], "candidate")
        member = Principal(user_id="m1", role="member", authenticated=True, source="gateway")
        denied = skills.approve_candidate(cid, principal=member, approval_ref="x", root=self.root)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error"], "FORBIDDEN")
        admin = Principal(user_id="local-admin", role="admin", authenticated=True, source="loopback")
        approved = skills.approve_candidate(cid, principal=admin, approval_ref="owner-approval-1",
                                            target_mode="advisory", skill_id="web-shot-triage", root=self.root)
        self.assertTrue(approved["ok"], approved)
        self.assertTrue((self.root / "skills" / "web-shot-triage" / "skill.json").exists())
        self.assertEqual([x["id"] for x in skills.active_skills(self.root)], ["web-shot-triage"])
        picked = skills.select_skills(root=self.root, goal="网页截图排错")
        self.assertEqual([x["id"] for x in picked], ["web-shot-triage"])
        again = skills.approve_candidate(cid, principal=admin, approval_ref="again", root=self.root)
        self.assertFalse(again["ok"])
        sub2 = skills.submit_candidate(
            title="截图强约束", summary="候选2", scope={"capabilities": ["tool:read_file"]},
            principles=["p"], steps=["s"], acceptance=["a"], failure_branches=["f"], root=self.root)
        binding = skills.approve_candidate(sub2["candidate_id"], principal=admin,
                                           approval_ref="owner-approval-2", target_mode="binding",
                                           skill_id="web-shot-binding", root=self.root)
        self.assertTrue(binding["ok"], binding)
        m = json.loads((self.root / "skills" / "web-shot-binding" / "skill.json").read_text(encoding="utf-8"))
        self.assertEqual(m["mode"], "binding")
        self.assertEqual(m["approved_by"], "local-admin")
        self.assertEqual(m["scope"]["capabilities"], ["tool:read_file"])
        before = len(skills.list_skills(self.root))
        auto = skills.submit_candidate_from_sop("执行步骤", [{"tool": "read_file", "note": "读文件"}],
                                                sop_id=1, root=self.root)
        self.assertTrue(auto["ok"], auto)
        self.assertEqual(len(skills.list_skills(self.root)), before)
        self.assertEqual(len(skills.list_candidates(self.root)), 3)
        chain = evidence.verify_chain(self.root)
        self.assertTrue(chain["ok"], chain)


if __name__ == "__main__":
    unittest.main(verbosity=2)