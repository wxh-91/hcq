# -*- coding: utf-8 -*-
import asyncio, json, tempfile, unittest
from pathlib import Path

from qq_bridge import QQBridge, chunk_text, extract_text

ROOT = Path(__file__).resolve().parent.parent

def _mk(tmp: Path, group_enabled=False):
    ob = {
        "network": {"websocketServers": [{
            "name": "hcq-local", "enable": True, "host": "127.0.0.1", "port": 3000,
            "token": "test-token",
        }]}
    }
    ob_path = tmp / "onebot11_test.json"
    ob_path.write_text(json.dumps(ob), encoding="utf-8")
    return {
        "onebot_config_path": str(ob_path),
        "bot_qq": "1000000000",
        "hcq_base_url": "http://127.0.0.1:18082",
        "hcq_model": "test-model",
        "private": {"enabled": True, "require_friend": True},
        "group": {"enabled": group_enabled},
        "log_dir": str(tmp / "logs"),
    }

class QQBridgeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.bridge = QQBridge(_mk(self.tmp_path), root=ROOT)
        self.sent = []
        async def fake_send(qq, text): self.sent.append((qq, text))
        self.bridge._send_private = fake_send

    def tearDown(self):
        self.tmp.cleanup()

    async def test_extract_text(self):
        msg = [{"type": "at", "data": {"qq": "1000000000"}}, {"type": "text", "data": {"text": " 你好 "}}]
        self.assertEqual(extract_text(msg), "你好")
        self.assertEqual(chunk_text("a" * 10, 4), ["aaaa", "aaaa", "aa"])

    async def test_private_friend_routes_to_hcq(self):
        calls = []
        async def fake_hcq(qq, text):
            calls.append((qq, text)); return {"ok": True, "reply": "你好呀"}
        self.bridge._call_hcq = fake_hcq
        ev = {"post_type": "message", "message_type": "private", "sub_type": "friend",
              "user_id": 3819432508, "message_id": 101,
              "message": [{"type": "text", "data": {"text": "在吗"}}]}
        await self.bridge.handle_private_event(ev)
        self.assertEqual(calls, [("3819432508", "在吗")])
        self.assertEqual(self.sent, [("3819432508", "你好呀")])
        lines = (self.tmp_path / "logs" / "events.jsonl").read_text(encoding="utf-8").strip().splitlines()
        rec = json.loads(lines[-1])
        self.assertTrue(rec["ok"]); self.assertEqual(rec["surface"], "private")

    async def test_private_stranger_ignored(self):
        ev = {"post_type": "message", "message_type": "private", "sub_type": "group",
              "user_id": 12345, "message_id": 102,
              "message": [{"type": "text", "data": {"text": "你好"}}]}
        await self.bridge.handle_private_event(ev)
        self.assertEqual(self.sent, [])

    async def test_private_hcq_failure_sends_fallback(self):
        async def fail_hcq(qq, text): raise RuntimeError("offline")
        self.bridge._call_hcq = fail_hcq
        ev = {"post_type": "message", "message_type": "private", "sub_type": "friend",
              "user_id": 3819432508, "message_id": 103,
              "message": [{"type": "text", "data": {"text": "你好"}}]}
        await self.bridge.handle_private_event(ev)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("不可用", self.sent[0][1])

    async def test_group_non_at_ignored(self):
        ev = {"post_type": "message", "message_type": "group", "group_id": 999,
              "user_id": 12345, "message_id": 1,
              "message": [{"type": "text", "data": {"text": "只是路过"}}]}
        await self.bridge.handle_group_event(ev)
        self.assertFalse((self.tmp_path / "logs" / "group_records.jsonl").exists())

    async def test_group_at_recorded_without_reply(self):
        ev = {"post_type": "message", "message_type": "group", "group_id": 999,
              "group_name": "H测试群", "user_id": 12345, "message_id": 2, "time": 1700000000,
              "message": [{"type": "at", "data": {"qq": "1000000000"}},
                           {"type": "text", "data": {"text": " 在吗"}}]}
        await self.bridge.handle_group_event(ev)
        p = self.tmp_path / "logs" / "group_records.jsonl"
        rec = json.loads(p.read_text(encoding="utf-8").strip())
        self.assertEqual(rec["surface"], "qq_group"); self.assertEqual(rec["text"], "在吗")
        self.assertEqual(self.sent, [])

    async def test_group_empty_at_recorded(self):
        ev = {"post_type": "message", "message_type": "group", "group_id": 999,
              "user_id": 12345, "message_id": 3, "time": 1700000001,
              "message": [{"type": "at", "data": {"qq": "1000000000"}}]}
        await self.bridge.handle_group_event(ev)
        p = self.tmp_path / "logs" / "group_records.jsonl"
        rec = json.loads(p.read_text(encoding="utf-8").strip())
        self.assertEqual(rec["text"], "")

    async def test_group_enabled_replies_and_logs_metadata(self):
        b = QQBridge(_mk(self.tmp_path, group_enabled=True), root=ROOT)
        calls, sent = [], []
        async def fake_group_hcq(gid, uid, text, history):
            calls.append((gid, uid, text, list(history)))
            return {"ok": True, "reply": "在的～"}
        async def fake_send_group(gid, uid, text):
            sent.append((gid, uid, text))
        b._call_group_hcq = fake_group_hcq
        b._send_group = fake_send_group
        ev = {"post_type": "message", "message_type": "group", "group_id": 999,
              "group_name": "H测试群", "user_id": 12345, "message_id": 4, "time": 1700000002,
              "message": [{"type": "at", "data": {"qq": "1000000000"}},
                           {"type": "text", "data": {"text": " 你好"}}]}
        await b.handle_group_event(ev)
        self.assertEqual(calls[0][2], "你好")
        self.assertEqual(sent, [("999", "12345", "在的～")])
        rec = json.loads((self.tmp_path / "logs" / "group_records.jsonl").read_text(encoding="utf-8").strip())
        self.assertNotIn("group_name", rec)
        evt = json.loads((self.tmp_path / "logs" / "events.jsonl").read_text(encoding="utf-8").strip().splitlines()[-1])
        self.assertEqual(evt["surface"], "group")
        self.assertTrue(evt["ok"])

    async def test_group_empty_at_gets_contextual_prompt(self):
        b = QQBridge(_mk(self.tmp_path, group_enabled=True), root=ROOT)
        calls, sent = [], []
        async def fake_group_hcq(gid, uid, text, history):
            calls.append(text); return {"ok": True, "reply": "怎么啦～"}
        async def fake_send_group(gid, uid, text):
            sent.append(text)
        b._call_group_hcq = fake_group_hcq
        b._send_group = fake_send_group
        ev = {"post_type": "message", "message_type": "group", "group_id": 999,
              "user_id": 12345, "message_id": 5, "time": 1700000003,
              "message": [{"type": "at", "data": {"qq": "1000000000"}}]}
        await b.handle_group_event(ev)
        self.assertIn("没有附带文字", calls[0])
        self.assertEqual(sent, ["怎么啦～"])

    async def test_group_plain_text_at_nickname_triggers(self):
        b = QQBridge(_mk(self.tmp_path, group_enabled=True), root=ROOT)
        b.bot_name = "HCQ代理"
        calls, sent = [], []
        async def fake_group_hcq(gid, uid, text, history):
            calls.append(text); return {"ok": True, "reply": "在呢～"}
        async def fake_send_group(gid, uid, text):
            sent.append(text)
        b._call_group_hcq = fake_group_hcq
        b._send_group = fake_send_group
        ev = {"post_type": "message", "message_type": "group", "group_id": 999,
              "group_name": "H测试群", "user_id": 12345, "message_id": 6, "time": 1700000004,
              "message": [{"type": "text", "data": {"text": "@HCQ代理 你好"}}]}
        await b.handle_group_event(ev)
        self.assertEqual(calls, ["你好"])
        self.assertEqual(sent, ["在呢～"])

    async def test_unique_message_channel_owner_policy(self):
        from governance import qq_policy
        policy = qq_policy.message_channel_policy(root=ROOT)
        self.assertEqual("dsh-onebot-qq@0.12.1", policy["current_owner"])
        self.assertEqual("dsh_plugin", policy["current_owner_kind"])
        self.assertEqual("dsh-onebot-qq@0.12.1", policy["future_owner"])
        self.assertTrue(policy["single_owner_required"])
        self.assertIn("dsh-qq-access@1.6.8", policy["sidecar_only"])
        # 12 只允许活人感 sidecar 能力
        self.assertTrue(qq_policy.plugin_role_allowed("dsh-qq-access", "qzone_dynamic", root=ROOT)["allowed"])
        self.assertTrue(qq_policy.plugin_role_allowed("dsh-qq-access", "group_history", root=ROOT)["allowed"])
        for forbidden in ("message_channel", "private_chat_auto_reply", "group_at_auto_reply", "second_main_memory"):
            res = qq_policy.plugin_role_allowed("dsh-qq-access", forbidden, root=ROOT)
            self.assertFalse(res["allowed"], forbidden)
            self.assertEqual("sidecar", res["role"])
        # 10 号于 2026-12-26 切为唯一消息通道 owner；未知插件失败关闭
        self.assertTrue(qq_policy.plugin_role_allowed("dsh-onebot-qq", "message_channel", root=ROOT)["allowed"])
        self.assertFalse(qq_policy.plugin_role_allowed("unknown-plugin", "qzone_dynamic", root=ROOT)["allowed"])

if __name__ == "__main__":
    unittest.main()