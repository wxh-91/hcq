# -*- coding: utf-8 -*-
"""Tests for the new memory_hub center (2026-12-26)."""
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from memory_hub import MemoryHub
from memory_hub.migrate import migrate_legacy


class MemoryHubTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hcq-memory-hub-")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_archive_and_trace(self):
        hub = MemoryHub(root=self.root)
        res = hub.record("主人偏好：晚上再提醒", kind="preference", source="test",
                         session_id="private_test", tags=["time"])
        self.assertEqual("applied", res["status"])
        mem = hub.get(res["memory_id"])
        self.assertIsNotNone(mem)
        self.assertEqual("preference", mem["kind"])
        self.assertIn("晚上", mem["content"])
        trace = hub.trace(res["memory_id"])
        self.assertEqual(1, len(trace["raw"]))
        self.assertEqual("主人偏好：晚上再提醒", trace["raw"][0]["raw_text"])
        self.assertEqual("applied", trace["raw"][0]["status"])

    def test_dedupe_keeps_all_raw_originals(self):
        hub = MemoryHub(root=self.root)
        a = hub.record("主人喜欢喝乌龙茶", kind="preference", source="test")
        b = hub.record("主人喜欢喝乌龙茶。", kind="preference", source="test")
        self.assertEqual("merged", b["status"])
        self.assertEqual(a["memory_id"], b["memory_id"])
        trace = hub.trace(a["memory_id"])
        self.assertEqual(2, len(trace["raw"]))
        self.assertEqual({"主人喜欢喝乌龙茶", "主人喜欢喝乌龙茶。"},
                         {r["raw_text"] for r in trace["raw"]})

    def test_supersede_and_soft_forget(self):
        hub = MemoryHub(root=self.root)
        a = hub.record("我现在住在A城", kind="state", state_text="现状：住在A城", source="test")
        b = hub.record("我现在住在B城", kind="state", state_text="现状：住在B城", source="test",
                       supersedes=a["memory_id"])
        self.assertEqual("applied", b["status"])
        old = hub.get(a["memory_id"])
        self.assertEqual("superseded", old["status"])
        self.assertEqual(["现状：住在B城"], hub.get_states())
        res = hub.forget(memory_id=b["memory_id"])
        self.assertEqual("ok", res["status"])
        self.assertEqual("forgotten", hub.get(b["memory_id"])["status"])
        trace = hub.trace(b["memory_id"])
        self.assertEqual(1, len(trace["raw"]))
        self.assertEqual("forgotten", trace["memory"]["status"])

    def test_policy_mirror_writes_new_hub(self):
        import memory
        import memory_policy as mp
        old_file = memory.MEMORY_FILE
        old_instance = memory.Memory._instance
        memory.MEMORY_FILE = str(self.root / "memory.json")
        memory.Memory._instance = None
        try:
            res = mp.submit_memory_write(
                session_id="private_test_dsh", text="工作事实：镜像写入新记忆中心测试",
                kind="fact", source="manual", entry="explicit", root=self.root,
            )
        finally:
            memory.MEMORY_FILE = old_file
            memory.Memory._instance = old_instance
        self.assertEqual("applied", res["status"])
        self.assertIsNotNone(res.get("memory_hub"))
        self.assertEqual("applied", res["memory_hub"]["status"])
        hub = MemoryHub(root=self.root)
        self.assertEqual(1, hub.stats()["total"])
        trace = hub.trace(res["memory_hub"]["memory_id"])
        self.assertEqual(1, len(trace["raw"]))

    def test_migrate_legacy_is_read_only_and_idempotent(self):
        legacy = {
            "admin_list": ["123"],
            "group_chat_enabled": False,
            "memories": [
                {"id": "m_old1", "content": "旧偏好：早起", "kind": "preference", "state_text": "现状：早起",
                 "created_at": "2026-12-01T10:00:00", "updated_at": "2026-12-01T10:00:00"},
                "旧字符串记忆：周末做饭",
            ],
        }
        mf = self.root / "memory.json"
        mf.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        ef = self.root / "episodic.log"
        ef.write_text('{"ts":"2026-12-01T10:00:00","role":"user","content":"你好"}\n', encoding="utf-8")
        kf = self.root / "knowledge.db"
        con = sqlite3.connect(kf)
        con.execute("CREATE TABLE skill_base (id INTEGER PRIMARY KEY, title TEXT, category TEXT, keywords TEXT, content TEXT, applicable_condition TEXT, tool_name TEXT, verified INT, created_at TEXT, updated_at TEXT)")
        con.execute("INSERT INTO skill_base VALUES (1,'旧技能','test','a,b','做事的步骤','条件','tool',1,'2026-10-01','2026-10-01')")
        con.commit(); con.close()
        before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in [mf, ef, kf]}
        rep1 = migrate_legacy(self.root)
        self.assertEqual(3, rep1["imported_memories"])
        self.assertEqual(3, rep1["snapshots"])
        rep2 = migrate_legacy(self.root)
        self.assertEqual(0, rep2["imported_memories"])
        after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in [mf, ef, kf]}
        self.assertEqual(before, after)
        hub = MemoryHub(root=self.root)
        stats = hub.stats()
        self.assertEqual(3, stats["total"])
        self.assertEqual(5, stats["legacy_imports"])
        hits = hub.recall("早起")
        self.assertTrue(any("早起" in h["content"] for h in hits))
        states = hub.get_states()
        self.assertTrue(any("早起" in s for s in states))


if __name__ == "__main__":
    unittest.main()