# -*- coding: utf-8 -*-
"""P6 four-tier memory contracts, isolated from production memory files."""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class P6MemoryTiersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hcq-p6-")
        self.root = Path(self.tmp.name)
        self.old_cwd = os.getcwd()
        self.old_project_root = os.environ.get("PROJECT_ROOT")
        os.chdir(self.root)
        os.environ["PROJECT_ROOT"] = str(self.root)
        import memory
        import memory_center
        from plugins.core_utils import conversation_log

        self.memory_module = memory
        self.mc = memory_center.MemoryCenter
        self.log = conversation_log
        self.old_memory_instance = memory.Memory._instance
        self.old_memory_file = memory.MEMORY_FILE
        self.old_db_path = memory.knowledge_db._db_path
        self.old_log_dir = conversation_log.LOG_DIR
        self.old_conversations = self.mc._conversations
        self.old_turn_seq = self.mc._turn_seq
        self.old_blocked = self.mc._restore_blocked
        memory.Memory._instance = None
        memory.MEMORY_FILE = str(self.root / "memory.json")
        memory.knowledge_db._db_path = str(self.root / "knowledge.db")
        memory.knowledge_db._init_db()
        conversation_log.LOG_DIR = self.root / "conversations"
        self.mc._conversations = {}
        self.mc._turn_seq = {}
        self.mc._restore_blocked = set()

    def tearDown(self):
        self.mc._conversations = self.old_conversations
        self.mc._turn_seq = self.old_turn_seq
        self.mc._restore_blocked = self.old_blocked
        self.memory_module.Memory._instance = self.old_memory_instance
        self.memory_module.MEMORY_FILE = self.old_memory_file
        self.memory_module.knowledge_db._db_path = self.old_db_path
        self.log.LOG_DIR = self.old_log_dir
        if self.old_project_root is None:
            os.environ.pop("PROJECT_ROOT", None)
        else:
            os.environ["PROJECT_ROOT"] = self.old_project_root
        os.chdir(self.old_cwd)
        self.tmp.cleanup()

    def test_typed_memory_and_supersedes(self):
        memory = self.memory_module.Memory()
        memory.add_memory("部署策略：使用稳定分支", kind="preference", source="test")
        old = memory.get("memories")[0]
        for field in ("id", "kind", "source", "updated_at", "supersedes"):
            self.assertIn(field, old)
        self.assertEqual("preference", old["kind"])
        self.assertEqual("test", old["source"])

        memory.add_memory("部署策略：使用候选分支", kind="preference",
                          source="test-update", supersedes=old["id"])
        records = memory.get("memories")
        self.assertEqual(2, len(records))
        self.assertEqual("superseded", records[0]["status"])
        self.assertEqual(old["id"], records[1]["supersedes"])
        hits = self.mc.recall_long_term("部署", limit=10)
        self.assertIn("部署策略：使用候选分支", hits)
        self.assertNotIn("部署策略：使用稳定分支", hits)

        memory.add_memory("部署教训：先备份再切换", kind="lesson", source="test")
        self.assertNotIn("部署教训：先备份再切换", self.mc.recall_long_term("部署", limit=10))

    def test_compression_preserves_exact_raw_and_bounds_cache(self):
        sid = "private_test_p6_compress"
        originals = []
        for i in range(8):
            user = f"第{i}轮原话标记-{i}：" + ("不可丢失的旧细节" * 12)
            assistant = f"第{i}轮完整回答：" + ("结果与原因" * 12)
            originals.extend((user, assistant))
            self.mc.append_message(sid, "user", user)
            self.mc.append_message(sid, "assistant", assistant)
        before = self.mc.count_messages_tokens(self.mc.get_context(sid))
        calls = []

        async def fake_llm(prompt):
            calls.append(prompt)
            return "[短期摘要] 已确认项目决定，未完成任务是继续验证。\n[长期事实] 用户偏好：原文必须可找回"

        def cfg(key, default=None):
            if key == "MEMORY_CONTEXT_KEEP_TOKENS":
                return 100
            return default

        with patch("config_center.get_config", side_effect=cfg):
            compressed = asyncio.run(self.mc.compress(sid, fake_llm))
        self.assertTrue(compressed)
        self.assertEqual(1, len(calls))
        active = self.mc.get_context(sid)
        active_text = "\n".join(str(m.get("content") or "") for m in active)
        self.assertIn("已确认项目决定", active_text)
        self.assertNotIn("第0轮原话标记-0", active_text)
        self.assertIn("第7轮原话标记-7", active_text)
        self.assertLess(self.mc.count_messages_tokens(active), before)

        raw = list(self.log.iter_records(session_id=sid, keyword="第0轮原话标记-0"))
        self.assertTrue(raw)
        self.assertEqual(originals[0], raw[0]["content"])
        summaries = self.memory_module.knowledge_db.search_conversation_summaries("项目决定", sid)
        self.assertTrue(summaries)
        records = self.memory_module.Memory().get("memories") or []
        # 2026-12-25 口径：取消审批，工作会话的巩固事实直接汇入统一主记忆。
        self.assertEqual(1, len(records))
        self.assertIn("原文必须可找回", records[0]["content"])
        self.assertEqual("consolidation", records[0]["source"])
        self.assertEqual("fact", records[0]["kind"])
        self.assertEqual(sid, (records[0].get("meta") or {}).get("session_id"))
        import memory_policy
        self.assertEqual([], memory_policy.list_requests(status="pending", root=self.root))
        # Compaction never deletes or rewrites the raw JSONL archive.
        self.assertEqual(16, sum(1 for _ in self.log.iter_records(session_id=sid)))

    def test_missing_raw_archive_blocks_compaction_before_model_call(self):
        sid = "private_test_p6_guard"
        for i in range(4):
            self.mc.append_message(sid, "user", f"问题{i}：" + "细节" * 50)
            self.mc.append_message(sid, "assistant", f"回答{i}：" + "结果" * 50)
        before = self.mc.get_context(sid)
        called = False

        async def fake_llm(_):
            nonlocal called
            called = True
            return "[短期摘要] 不应生成\n[长期事实] 无"

        with patch.object(self.log, "contains_messages", return_value=False):
            compressed = asyncio.run(self.mc.compress(sid, fake_llm))
        self.assertFalse(compressed)
        self.assertFalse(called)
        self.assertEqual(before, self.mc.get_context(sid))
        self.assertEqual([], self.memory_module.knowledge_db.search_conversation_summaries("不应生成"))

    def test_restart_restores_bounded_cache_and_latest_summary(self):
        sid = "private_test_p6_restart"
        for i in range(3):
            self.mc.append_message(sid, "user", f"重启前问题{i}")
            self.mc.append_message(sid, "assistant", f"重启前回答{i}")
        self.memory_module.knowledge_db.save_conversation_summary(sid, "此前已完成配置，仍待回归")
        self.mc._conversations.pop(sid)
        self.mc._turn_seq.pop(sid)
        self.mc.ensure_session(sid)
        active = self.mc.get_context(sid)
        self.assertIn("此前已完成配置", active[0]["content"])
        self.assertEqual("重启前回答2", active[-1]["content"])
        self.assertEqual(3, self.mc._turn_seq[sid])

        self.mc.reset(sid)
        self.mc.ensure_session(sid)
        self.assertEqual([], self.mc.get_context(sid))

    def test_cross_date_recall_can_return_untruncated_original(self):
        old = {
            "ts": "2020-01-02T03:04:05", "session_id": "private_test_old",
            "turn_id": "turn-old", "role": "assistant",
            "content": "唯一标记：" + "逐字保留" * 200,
        }
        self.log.LOG_DIR.mkdir(parents=True, exist_ok=True)
        (self.log.LOG_DIR / "2020-01-02.jsonl").write_text(
            json.dumps(old, ensure_ascii=False) + "\n", encoding="utf-8",
        )
        import admin
        result = asyncio.run(admin.recall_conversation("唯一标记", full=True))
        self.assertIn(old["content"], result)
        self.assertIn("无损原文", result)
        self.assertIn("2020-01-02", result)
        wrong_session = asyncio.run(admin.recall_conversation(
            "唯一标记", session_id="private_test_other", full=True,
        ))
        self.assertIn("没有找到", wrong_session)

    def test_summary_parser_accepts_real_model_heading_variants(self):
        variants = [
            "[短期摘要] 保留决定\n[长期事实] 无",
            "【短期摘要】\n保留决定\n【长期事实】\n无",
            "**短期摘要**\n保留决定\n**长期事实**\n无",
            "短期摘要：保留决定\n长期事实：无",
        ]
        for text in variants:
            short, long_fact = self.mc._parse_consolidation(text)
            self.assertEqual("保留决定", short, text)
            self.assertEqual("无", long_fact, text)

    def test_history_cue_injects_retrieval_guidance(self):
        messages = self.mc.build_initial_messages("", "", "还记得我们之前说过的原文吗")
        self.assertTrue(any("无损原文" in str(m.get("content")) for m in messages))


if __name__ == "__main__":
    unittest.main()
