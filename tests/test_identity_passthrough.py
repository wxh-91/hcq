# -*- coding: utf-8 -*-
"""P1 身份透传守卫的确定性测试（不调模型、不花钱）。

Run: cd /home/wxh/robot && venv310/bin/python -m unittest tests.test_identity_passthrough -v
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path("/home/wxh/robot")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import identity_guard as ig  # noqa: E402
from aup_core.contract import AUPError  # noqa: E402
from plugins.core_utils import lc_bridge, trust  # noqa: E402
from plugins.core_utils.lc_bridge import BridgeError  # noqa: E402


class NormalizeUserIdTest(unittest.TestCase):
    def test_valid_ids(self):
        for raw in ("u1", "local-admin", "u_e6152501bd094457", "a.b@c", "x" * 64):
            self.assertEqual(ig.normalize_user_id(raw), raw)

    def test_invalid_ids(self):
        for raw in ("", None, "bad uid", "../u1", "a/b", "x" * 65, "uid;rm"):
            self.assertEqual(ig.normalize_user_id(raw), "")


class ClassifyPathTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="hcq_id_cls_"))
        for rel in ("data/public_uploads", "data/users/u1", "data/users/u2"):
            (self.root / rel).mkdir(parents=True)
        self.pub = self.root / "data/public_uploads/pub.txt"
        self.u1 = self.root / "data/users/u1/note.txt"
        self.u2 = self.root / "data/users/u2/secret.txt"
        self.outside = self.root / "outside.txt"
        for p in (self.pub, self.u1, self.u2, self.outside):
            p.write_text("x", encoding="utf-8")
        self.link = self.root / "data/users/u1/leak.txt"
        os.symlink(str(self.u2), str(self.link))

    def _cls(self, path, uid):
        return ig.classify_path(self.root, "lc_file_extract", {"path": str(path)}, uid)

    def test_non_guarded_tool_returns_none(self):
        self.assertIsNone(ig.classify_path(self.root, "execute_shell", {"cmd": "ls"}, "u1"))

    def test_public_allowed_even_without_identity(self):
        c = self._cls(self.pub, "")
        self.assertEqual(c["decision"], "allow")
        self.assertEqual(c["reason"], "public")
        self.assertEqual(c["current_decision"], "allow")
        self.assertFalse(c["would_change"])

    def test_own_user_dir_would_flip_from_deny_to_allow(self):
        c = self._cls(self.u1, "u1")
        self.assertEqual(c["decision"], "allow")
        self.assertEqual(c["reason"], "user_dir")
        self.assertEqual(c["current_decision"], "deny")
        self.assertTrue(c["would_change"])

    def test_no_identity_user_dir_is_identity_required_not_flip(self):
        c = self._cls(self.u1, "")
        self.assertEqual(c["decision"], "identity_required")
        self.assertEqual(c["reason"], "no_identity")
        self.assertEqual(c["current_decision"], "deny")
        self.assertFalse(c["would_change"])

    def test_other_user_dir_denied(self):
        c = self._cls(self.u2, "u1")
        self.assertEqual(c["decision"], "deny")
        self.assertEqual(c["reason"], "other_user_dir")
        self.assertFalse(c["would_change"])

    def test_outside_root_denied(self):
        c = self._cls(self.outside, "u1")
        self.assertEqual(c["decision"], "deny")
        self.assertEqual(c["reason"], "outside_allowed_roots")

    def test_dotdot_traversal_denied(self):
        sneaky = self.root / "data/users/u1/../../outside.txt"
        c = self._cls(sneaky, "u1")
        self.assertEqual(c["decision"], "deny")
        self.assertIn(c["reason"], ("outside_allowed_roots",))

    def test_symlink_escape_denied(self):
        c = self._cls(self.link, "u1")
        self.assertEqual(c["decision"], "deny")
        self.assertEqual(c["reason"], "other_user_dir")

    def test_invalid_uid_treated_as_no_identity(self):
        c = self._cls(self.u1, "bad uid!")
        self.assertEqual(c["decision"], "identity_required")

    def test_empty_path_denied(self):
        c = ig.classify_path(self.root, "lc_file_extract", {}, "u1")
        self.assertEqual(c["decision"], "deny")
        self.assertEqual(c["reason"], "invalid_path")


class LcBridgeIdentityTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="hcq_id_bridge_"))
        for rel in ("data/public_uploads", "data/users/u1", "data/users/u2"):
            (self.root / rel).mkdir(parents=True)
        self.pub = self.root / "data/public_uploads/pub.txt"
        self.u1 = self.root / "data/users/u1/note.txt"
        self.u2 = self.root / "data/users/u2/secret.txt"
        self.pub.write_text("public-content", encoding="utf-8")
        self.u1.write_text("u1-content", encoding="utf-8")
        self.u2.write_text("u2-secret", encoding="utf-8")
        self.link = self.root / "data/users/u1/leak.txt"
        os.symlink(str(self.u2), str(self.link))

        self._orig_user_root = lc_bridge._DEFAULT_USER_PDF_ROOT
        self._orig_pub_root = lc_bridge._DEFAULT_PUBLIC_PDF_ROOT
        self._orig_env = os.environ.pop("LC_PDF_ROOT", None)
        lc_bridge._DEFAULT_USER_PDF_ROOT = str(self.root / "data/users")
        lc_bridge._DEFAULT_PUBLIC_PDF_ROOT = str(self.root / "data/public_uploads")
        trust.clear_request_context()

    def tearDown(self):
        trust.clear_request_context()
        lc_bridge._DEFAULT_USER_PDF_ROOT = self._orig_user_root
        lc_bridge._DEFAULT_PUBLIC_PDF_ROOT = self._orig_pub_root
        if self._orig_env is not None:
            os.environ["LC_PDF_ROOT"] = self._orig_env

    def _set_uid(self, uid):
        trust.set_request_context(host="127.0.0.1", api_key="", role="admin", user_id=uid)

    def test_public_file_allowed_without_identity(self):
        self.assertEqual(lc_bridge._resolve_file_path(str(self.pub)), os.path.realpath(str(self.pub)))

    def test_user_file_without_identity_raises_identity_required(self):
        with self.assertRaises(BridgeError) as cm:
            lc_bridge._resolve_file_path(str(self.u1))
        self.assertEqual(cm.exception.code, "IDENTITY_REQUIRED")

    def test_own_file_with_identity_allowed(self):
        self._set_uid("u1")
        self.assertEqual(lc_bridge._resolve_file_path(str(self.u1)), os.path.realpath(str(self.u1)))

    def test_other_user_file_denied(self):
        self._set_uid("u1")
        with self.assertRaises(BridgeError) as cm:
            lc_bridge._resolve_file_path(str(self.u2))
        self.assertEqual(cm.exception.code, "PATH_NOT_ALLOWED")

    def test_symlink_escape_denied(self):
        self._set_uid("u1")
        with self.assertRaises(BridgeError) as cm:
            lc_bridge._resolve_file_path(str(self.link))
        self.assertEqual(cm.exception.code, "PATH_NOT_ALLOWED")

    def test_traversal_denied(self):
        self._set_uid("u1")
        sneaky = self.root / "data/users/u1/../u2/secret.txt"
        with self.assertRaises(BridgeError) as cm:
            lc_bridge._resolve_file_path(str(sneaky))
        self.assertEqual(cm.exception.code, "PATH_NOT_ALLOWED")

    def test_invalid_identity_format_is_no_identity(self):
        self._set_uid("bad uid!")
        with self.assertRaises(BridgeError) as cm:
            lc_bridge._resolve_file_path(str(self.u1))
        self.assertEqual(cm.exception.code, "IDENTITY_REQUIRED")

    def test_public_extract_still_works_without_identity(self):
        res = asyncio.run(lc_bridge.lc_file_extract(str(self.pub)))
        self.assertIn("public-content", str(res))

    def test_tool_raises_aup_identity_required_without_identity(self):
        with self.assertRaises(AUPError) as cm:
            asyncio.run(lc_bridge.lc_file_extract(str(self.u1)))
        self.assertEqual(cm.exception.error_code, "IDENTITY_REQUIRED")
        self.assertIn("身份", cm.exception.suggestion)

    def test_tool_extracts_own_file_with_identity(self):
        self._set_uid("u1")
        res = asyncio.run(lc_bridge.lc_file_extract(str(self.u1)))
        self.assertIn("u1-content", str(res))


class ShadowAuditTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="hcq_id_log_"))
        self._orig_mode_env = os.environ.pop("HCQ_IDENTITY_MODE", None)

    def tearDown(self):
        if self._orig_mode_env is not None:
            os.environ["HCQ_IDENTITY_MODE"] = self._orig_mode_env
        else:
            os.environ.pop("HCQ_IDENTITY_MODE", None)

    def test_default_mode_is_shadow_and_set_mode_persists(self):
        self.assertEqual(ig.get_mode(self.root), "shadow")
        self.assertTrue(ig.set_mode("enforce", self.root))
        self.assertEqual(ig.get_mode(self.root), "enforce")
        self.assertFalse(ig.set_mode("bogus", self.root))
        self.assertEqual(ig.get_mode(self.root), "enforce")

    def test_env_override_wins(self):
        ig.set_mode("shadow", self.root)
        os.environ["HCQ_IDENTITY_MODE"] = "enforce"
        self.assertEqual(ig.get_mode(self.root), "enforce")

    def test_record_shadow_and_audit(self):
        cls = {"path": "data/users/u1/a.txt", "decision": "allow", "reason": "user_dir",
               "current_decision": "deny", "would_change": True}
        ig.record_shadow(self.root, "lc_file_extract", cls, "u1", source="chat",
                         turn_id="t1", session_id="s1")
        shadow = (self.root / "workspace/identity_shadow.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(shadow), 1)
        rec = json.loads(shadow[0])
        for key, val in (("tool", "lc_file_extract"), ("user_id", "u1"), ("mode", "shadow"),
                         ("decision", "allow"), ("current_decision", "deny"),
                         ("would_change", True), ("reason", "user_dir"), ("turn_id", "t1")):
            self.assertEqual(rec[key], val)
        self.assertTrue(rec["identity_present"])

        ig.record_audit(self.root, "enforce", "lc_file_extract", cls, "u1",
                        result_status="success", source="chat", turn_id="t1")
        audit = (self.root / "workspace/identity_audit.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(audit), 1)
        rec2 = json.loads(audit[0])
        self.assertEqual(rec2["mode"], "enforce")
        self.assertEqual(rec2["result_status"], "success")
        self.assertEqual(rec2["decision"], "allow")


class EngineIdentityTest(unittest.TestCase):
    def setUp(self):
        path = ROOT / "hcq_engine" / "identity.py"
        spec = importlib.util.spec_from_file_location("hcq_engine_identity_under_test", str(path))
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)  # type: ignore[union-attr]

    def test_set_current_payload_reset(self):
        token = self.mod.set_identity(user_id="u1", role="admin", source="chat",
                                      turn_id="t1", session_id="s1", shadow=True)
        cur = self.mod.current()
        self.assertEqual(cur["user_id"], "u1")
        pf = self.mod.payload_fields()
        self.assertEqual(pf, {"user_id": "u1", "role": "admin", "source": "chat",
                              "turn_id": "t1", "session_id": "s1", "shadow": True})
        self.mod.reset_identity(token)
        self.assertEqual(self.mod.current(), {})
        self.assertEqual(self.mod.payload_fields(), {})

    def test_empty_fields_are_omitted(self):
        token = self.mod.set_identity(user_id="u1")
        self.assertEqual(self.mod.payload_fields(), {"user_id": "u1"})
        self.mod.reset_identity(token)


if __name__ == "__main__":
    unittest.main()