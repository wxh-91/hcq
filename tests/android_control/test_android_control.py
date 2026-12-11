# -*- coding: utf-8 -*-
"""android_control 只读层测试：mock bridge + 视觉旁路桩。

运行：
  cd /home/wxh/robot && ANDROID_CONTROL_NO_REGISTER=1 \
  venv310/bin/python -m unittest tests/android_control/test_android_control.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
import mock_bridge  # noqa: E402

os.environ.setdefault("ANDROID_CONTROL_NO_REGISTER", "1")
os.environ.setdefault("ANDROID_BRIDGE_URL", "http://127.0.0.1:18099")

from plugins.android_control import (  # noqa: E402
    android_bridge_health,
    android_devices,
    android_observe,
    android_probe,
    android_root_feasibility,
    android_vision,
)
from plugins.android_control import observe as observe_mod  # noqa: E402
from plugins.android_control.packages import (  # noqa: E402
    android_pkg_disable,
    android_pkg_enable,
    android_pkg_evidence,
    android_pkg_inventory,
    android_pkg_plan,
    android_pkg_verify,
)
from plugins.android_control import policy  # noqa: E402
from aup_core import AUPError  # noqa: E402


class AndroidControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        mock_bridge.STATE["disabled"].clear()
        mock_bridge.STATE["uninstalled"].clear()
        self.tmpdir = tempfile.mkdtemp(prefix="android_pending_")
        os.environ["ANDROID_PENDING_PATH"] = os.path.join(self.tmpdir, "pending.json")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), mock_bridge.Handler)
        cls.port = cls.server.server_port
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        os.environ["ANDROID_BRIDGE_URL"] = "http://127.0.0.1:%s" % cls.port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    async def test_health_and_devices(self):
        health = await android_bridge_health()
        self.assertEqual(health.status, "ok")
        self.assertIn('"devices": 1', health.data)

        devices = await android_devices()
        self.assertEqual(devices.status, "ok")
        self.assertIn("mock-001", devices.data)

    async def test_probe(self):
        res = await android_probe(serial="mock-001")
        self.assertEqual(res.status, "ok")
        self.assertIn('"bootloader": "locked"', res.data)

    async def test_root_feasibility(self):
        res = await android_root_feasibility(serial="mock-001", goal="去除广告和系统组件")
        self.assertEqual(res.status, "ok")
        self.assertIn('"bootloader_locked": true', res.data)
        self.assertIn("official_unlock", res.data)
        self.assertIn("shizuku_no_unlock", res.data)
        self.assertIn('"suggested_ladder": "L2"', res.data)

    async def test_pkg_inventory_candidates(self):
        res = await android_pkg_inventory(view="candidates", limit=20)
        data = json.loads(res.data)
        self.assertTrue(data["ok"])
        self.assertGreaterEqual(data["counts"].get("protected", 0), 1)
        names = [x["package"] for x in data["items"]]
        self.assertIn("com.miui.msa", names)

    async def test_pkg_evidence_candidate(self):
        res = await android_pkg_evidence(serial="mock-001", package="com.miui.msa")
        data = json.loads(res.data)
        self.assertTrue(data["ok"])
        self.assertEqual(data["classification"]["category"], "candidate")
        self.assertTrue(data["classification"]["disable_allowed"])

    async def test_pkg_plan_disable_verify_enable(self):
        plan = json.loads((await android_pkg_plan(
            serial="mock-001", package="com.miui.msa", reason="广告")).data)
        self.assertTrue(plan["ok"])
        token = plan["plan"]["confirmation_id"]

        disabled = json.loads((await android_pkg_disable(
            serial="mock-001", package="com.miui.msa", confirmation_id=token)).data)
        self.assertTrue(disabled["ok"])
        self.assertTrue(disabled["state"]["disabled"])

        after = json.loads((await android_pkg_verify(
            serial="mock-001", package="com.miui.msa")).data)
        self.assertTrue(after["state"]["disabled"])

        restored = json.loads((await android_pkg_enable(
            serial="mock-001", package="com.miui.msa")).data)
        self.assertTrue(restored["ok"])
        self.assertTrue(restored["state"]["enabled"])

    async def test_pkg_plan_issues_mandate(self):
        plan = json.loads((await android_pkg_plan(
            serial="mock-001", package="com.miui.msa", reason="广告")).data)
        self.assertTrue(plan["ok"])
        mandate = plan["mandate"]
        self.assertEqual(mandate["strength"], "explicit")
        self.assertEqual(mandate["policy_version"], policy.POLICY_VERSION)
        self.assertTrue(mandate["evidence_hash"])
        self.assertEqual(mandate["scope"]["package"], "com.miui.msa")

    async def test_pkg_policy_change_revokes_token(self):
        plan = json.loads((await android_pkg_plan(
            serial="mock-001", package="com.miui.msa")).data)
        token = plan["plan"]["confirmation_id"]
        with patch.object(policy, "POLICY_VERSION", "policy-changed"):
            with self.assertRaises(AUPError) as ctx:
                await android_pkg_disable(serial="mock-001", package="com.miui.msa",
                                          confirmation_id=token)
        self.assertEqual(ctx.exception.error_code, "ANDROID_PKG_ERROR")

    async def test_pkg_protected_is_blocked(self):
        plan = json.loads((await android_pkg_plan(
            serial="mock-001", package="com.android.systemui")).data)
        self.assertFalse(plan["ok"])
        self.assertTrue(plan["blocked"])

    async def test_pkg_unknown_is_blocked_by_default(self):
        plan = json.loads((await android_pkg_plan(
            serial="mock-001", package="com.vendor.browser")).data)
        self.assertFalse(plan["ok"])
        self.assertTrue(plan["blocked"])

    async def test_pkg_bad_confirmation_rejected(self):
        plan = json.loads((await android_pkg_plan(
            serial="mock-001", package="com.miui.msa")).data)
        with self.assertRaises(AUPError) as ctx:
            await android_pkg_disable(serial="mock-001", package="com.miui.msa",
                                      confirmation_id="pkg-not-real")
        self.assertEqual(ctx.exception.error_code, "ANDROID_PKG_ERROR")

    async def test_pkg_uninstall_and_restore(self):
        plan = json.loads((await android_pkg_plan(
            serial="mock-001", package="com.miui.msa",
            action="uninstall", mode="uninstall-user")).data)
        self.assertTrue(plan["ok"])
        token = plan["plan"]["confirmation_id"]
        removed = json.loads((await android_pkg_disable(
            serial="mock-001", package="com.miui.msa",
            confirmation_id=token, mode="uninstall-user")).data)
        self.assertTrue(removed["ok"])
        self.assertFalse(removed["state"]["installed"])

        restored = json.loads((await android_pkg_enable(
            serial="mock-001", package="com.miui.msa", mode="restore")).data)
        self.assertTrue(restored["ok"])
        self.assertTrue(restored["state"]["installed"])

    async def test_observe_text_only(self):
        res = await android_observe(serial="mock-001", use_vision="never")
        self.assertEqual(res.status, "ok")
        self.assertIn("[ANDROID]", res.data)
        self.assertIn("foreground=com.android.settings/.Settings", res.data)
        self.assertNotIn("[VISION]", res.data)

    async def test_observe_auto_uses_vision(self):
        async def fake_analyze(image_path, goal=None, prompt=None, timeout_seconds=None):
            return {"ok": True, "parsed": {
                "screen_summary": "fake settings",
                "app": "Settings",
                "screen_state": "list",
                "key_texts": ["USB debugging: ON"],
                "actionable": [{"label": "Developer options", "kind": "item", "bounds": None}],
                "blocking": ["无"],
                "goal_status": "success",
                "confidence": 0.9,
            }}

        with patch.object(observe_mod.vision, "analyze_screenshot", fake_analyze):
            res = await android_observe(serial="mock-001", goal="USB 调试已打开")

        self.assertEqual(res.status, "ok")
        self.assertIn("[VISION] fake settings", res.data)
        self.assertIn("goal=success", res.data)

    async def test_vision_missing_file(self):
        with self.assertRaises(AUPError) as ctx:
            await android_vision(image_path="/no/such/screenshot.png")
        self.assertEqual(ctx.exception.error_code, "SCREENSHOT_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
