# -*- coding: utf-8 -*-
"""主记忆统一汇入策略层（memory_policy）隔离测试。

2026-12-25 口径：取消人工审批，主人 QQ/work 统一汇入同一记忆点；
汇入前处理（低价值过滤、去重、叙事转现状）；群聊他人/他人私聊继续隔离。
"""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class MemoryPolicyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hcq-mem-policy-")
        self.root = Path(self.tmp.name)
        self.old_cwd = os.getcwd()
        self.old_project_root = os.environ.get("PROJECT_ROOT")
        self.old_owner = os.environ.get("HCQ_OWNER_QQ")
        os.chdir(self.root)
        os.environ["PROJECT_ROOT"] = str(self.root)
        os.environ.pop("HCQ_OWNER_QQ", None)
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
        if self.old_owner is None:
            os.environ.pop("HCQ_OWNER_QQ", None)
        else:
            os.environ["HCQ_OWNER_QQ"] = self.old_owner
        os.chdir(self.old_cwd)
        self.tmp.cleanup()

    def test_classify_session(self):
        import memory_policy as mp
        cases = {
            "private_test_sandbox_123_qq:1556998894": "qq_owner",
            "private_qq:1556998894": "qq_owner",
            "private_1556998894": "qq_owner",
            "private_test_sandbox_123_qq:123456": "qq_other",
            "private_test_sandbox_123_123456": "qq_other",
            "private_123456": "qq_other",
            "group_999_test_sandbox_123_qq_group:999:user:123": "qq_group",
            "group_999_123": "qq_group",
            "private_test_sandbox_123_dsh": "work",
            "private_local-admin": "work",
            "private_test_user": "work",
            "": "work",
        }
        for sid, expect in cases.items():
            self.assertEqual(expect, mp.classify_session(sid), sid)

    def test_owner_and_work_both_direct_to_unified_memory(self):
        import memory_policy as mp
        owner = mp.submit_memory_write(
            session_id="private_test_sandbox_123_qq:1556998894",
            text="主人偏好：晚上再提醒", kind="preference",
            source="manual", entry="explicit", root=self.root,
        )
        self.assertEqual("applied", owner["status"])
        self.assertEqual("unified_direct", owner["mode"])
        self.assertEqual("qq_owner", owner["classification"])
        self.assertEqual("", owner["request_id"])

        work = mp.submit_memory_write(
            session_id="private_test_sandbox_123_dsh",
            text="工作事实：发布前只跑稳定分支", kind="fact",
            source="manual", entry="explicit", root=self.root,
        )
        self.assertEqual("applied", work["status"])
        self.assertEqual("unified_direct", work["mode"])
        self.assertEqual("work", work["classification"])
        self.assertEqual("", work["request_id"])
        self.assertEqual([], mp.list_requests(root=self.root))
        records = self.memory_module.Memory().get("memories") or []
        self.assertEqual(2, len(records))
        self.assertEqual({"主人偏好：晚上再提醒", "工作事实：发布前只跑稳定分支"},
                         {r["content"] for r in records})

    def test_non_owner_and_group_remain_isolated(self):
        import memory_policy as mp
        other = mp.submit_memory_write(
            session_id="private_test_sandbox_123_qq:123456", text="他人私聊内容",
            kind="fact", source="manual", entry="explicit", root=self.root,
        )
        self.assertEqual("denied", other["status"])
        self.assertEqual("NON_OWNER_MAIN_MEMORY_ISOLATED", other["error"])
        group = mp.submit_memory_write(
            session_id="group_999_test_sandbox_123_qq_group:999:user:123",
            text="群聊内容", kind="fact", source="manual", entry="explicit",
            root=self.root,
        )
        self.assertEqual("denied", group["status"])
        self.assertEqual("NON_OWNER_MAIN_MEMORY_ISOLATED", group["error"])
        self.assertEqual([], self.memory_module.Memory().get("memories") or [])
        self.assertEqual([], mp.list_requests(root=self.root))

    def test_narrative_to_state_dedupe_and_recall(self):
        import memory_policy as mp
        res = mp.submit_memory_write(
            session_id="private_test_sandbox_123_dsh",
            text="我以前总是熬夜，现在每天十一点前睡", kind="fact",
            source="manual", entry="explicit", root=self.root,
        )
        self.assertEqual("applied", res["status"])
        self.assertEqual("state", res["processed"]["kind"])
        self.assertIn("现状：现在每天十一点前睡", res["processed"]["state_text"])
        records = self.memory_module.Memory().get("memories") or []
        self.assertEqual(1, len(records))
        self.assertEqual("state", records[0]["kind"])
        self.assertEqual("现状：现在每天十一点前睡", records[0]["state_text"])
        self.assertIn("十一点前睡", res["message"])
        states = self.mc.get_current_states()
        self.assertEqual(["现状：现在每天十一点前睡"], states)
        # 关键词命中 state
        hits = self.mc.recall_long_term("十一点前睡", limit=10)
        self.assertTrue(any("十一点前睡" in h for h in hits))
        # 标点差异/等价重复只合并，不制造第二条
        dup = mp.submit_memory_write(
            session_id="private_test_sandbox_123_dsh",
            text="我以前总是熬夜，现在每天十一点前睡。", kind="fact",
            source="manual", entry="explicit", root=self.root,
        )
        self.assertEqual("applied", dup["status"])
        self.assertIn("已", dup["message"])
        self.assertEqual(1, len(self.memory_module.Memory().get("memories") or []))

    def test_low_value_filtered_before_store(self):
        import memory_policy as mp
        res = mp.submit_memory_write(
            session_id="private_test_sandbox_123_dsh", text="嗯嗯",
            kind="fact", source="consolidation", entry="consolidation",
            root=self.root,
        )
        self.assertEqual("skipped", res["status"])
        self.assertEqual("low_value", res["processed"]["reason"])
        self.assertEqual([], self.memory_module.Memory().get("memories") or [])
        self.assertEqual([], mp.list_requests(root=self.root))

    def test_compression_direct_write_for_work_and_isolate_other(self):
        import memory_policy as mp

        async def fake_llm(prompt):
            return "[短期摘要] 已确认项目决定。\n[长期事实] 用户偏好：压缩事实需分类"

        def cfg(key, default=None):
            if key == "MEMORY_CONTEXT_KEEP_TOKENS":
                return 100
            return default

        def fill(sid, marker):
            for i in range(8):
                self.mc.append_message(sid, "user", f"{marker}用户{i}：" + "细节" * 12)
                self.mc.append_message(sid, "assistant", f"{marker}回答{i}：" + "结果" * 12)

        # 工作会话：压缩后长期事实直接汇入统一记忆，无审批单
        work_sid = "private_test_compress_work"
        fill(work_sid, "工作")
        with patch("config_center.get_config", side_effect=cfg):
            self.assertTrue(asyncio.run(self.mc.compress(work_sid, fake_llm)))
        records = self.memory_module.Memory().get("memories") or []
        self.assertEqual(1, len(records))
        self.assertIn("压缩事实需分类", records[0]["content"])
        self.assertEqual("consolidation", records[0]["source"])
        self.assertEqual([], mp.list_requests(root=self.root))

        # 非主人 QQ 私聊：压缩摘要成功，但拒绝写入主人主记忆
        other_sid = "private_test_sandbox_123_qq:123456"
        fill(other_sid, "他人")
        with patch("config_center.get_config", side_effect=cfg):
            self.assertTrue(asyncio.run(self.mc.compress(other_sid, fake_llm)))
        self.assertEqual(1, len(self.memory_module.Memory().get("memories") or []))
        self.assertEqual([], mp.list_requests(root=self.root))

    def test_ask_ai_remember_branch_unified_no_approval(self):
        import ai
        import memory_policy as mp

        def fake_service(name):
            return lambda *a, **k: None

        owner_uid = "test_sandbox_123_qq:1556998894"
        other_uid = "test_sandbox_123_qq:123456"
        work_uid = "test_sandbox_123_dsh"
        with patch("ai.get_service", side_effect=fake_service), \
             patch("ai._l1_auth_shortcut", return_value=None):
            owner_reply = asyncio.run(ai.ask_ai(owner_uid, "记住：主人日常偏好"))
            self.assertIn("已记住", owner_reply)
            work_reply = asyncio.run(ai.ask_ai(work_uid, "记住：工作会话直接汇入"))
            self.assertIn("已记住", work_reply)
            self.assertNotIn("审批", work_reply)
            records = self.memory_module.Memory().get("memories") or []
            self.assertEqual(2, len(records))
            self.assertEqual({"主人日常偏好", "工作会话直接汇入"},
                             {r["content"] for r in records})
            other_reply = asyncio.run(ai.ask_ai(other_uid, "记住：他人私聊不得进主人主记忆"))
            self.assertIn("不写入主人主记忆", other_reply)
            self.assertEqual(2, len(self.memory_module.Memory().get("memories") or []))
            self.assertEqual([], mp.list_requests(root=self.root))

    def test_policy_summary_reports_no_approval(self):
        import memory_policy as mp
        summary = mp.policy_summary(root=self.root)
        self.assertFalse(summary["approval_required"])
        self.assertEqual("unified_direct", summary["mode"])
        self.assertEqual("direct_allow", summary["rules"]["work"])
        self.assertEqual("direct_allow", summary["rules"]["qq_owner"])
        self.assertEqual("deny_isolated", summary["rules"]["qq_other"])
        self.assertEqual("deny_isolated", summary["rules"]["qq_group"])
        self.assertEqual(0, summary["pending_count"])


    def test_low_value_raw_is_archived_and_traceable(self):
        import memory_policy as mp
        from memory_raw_archive import archive_summary, list_records
        res = mp.submit_memory_write(
            session_id="private_test_sandbox_123_dsh", text="嗯嗯",
            kind="fact", source="consolidation", entry="consolidation",
            root=self.root,
        )
        self.assertEqual("skipped", res["status"])
        self.assertTrue(str(res.get("raw_archive_id") or "").startswith("raw_"))
        self.assertEqual([], self.memory_module.Memory().get("memories") or [])
        rows = list_records(root=self.root, status="skipped", limit=10)
        self.assertEqual(1, len(rows))
        row = rows[0]
        self.assertEqual("嗯嗯", row["raw_text"])
        self.assertEqual("low_value", row["reason"])
        self.assertEqual("low_value_filter", row["operation"])
        self.assertEqual("consolidation", row["entry"])
        self.assertEqual("", row["memory_id"])
        self.assertEqual("", row["target_memory_id"])
        summary = archive_summary(root=self.root)
        self.assertTrue(summary["enabled"])
        self.assertTrue(summary["lossless"])
        self.assertEqual(1, summary["total"])

    def test_dedupe_merge_retains_all_raw_originals_and_links(self):
        import memory_policy as mp
        from memory_raw_archive import list_records, trace_memory
        first_text = "项目部署流程：发布前先备份数据库并跑完整回归测试，确认无误后再切换稳定版本"
        exact_variant = "  " + first_text + "  "
        punctuation_variant = first_text + "。"
        semantic_variant = "项目部署流程：发布前先备份数据库并跑完整回归测试，确认正确后再切换稳定版本"
        first = mp.submit_memory_write(
            session_id="private_test_sandbox_123_dsh", text=first_text,
            kind="fact", source="manual", entry="explicit", root=self.root,
        )
        self.assertEqual("applied", first["status"])
        self.assertEqual("created", first["operation"])
        memory_id = first["memory_id"]
        self.assertTrue(memory_id.startswith("m_"))
        second = mp.submit_memory_write(
            session_id="private_test_sandbox_123_dsh", text=exact_variant,
            kind="fact", source="manual", entry="explicit", root=self.root,
        )
        self.assertEqual("applied", second["status"])
        self.assertEqual("updated_exact", second["operation"])
        self.assertEqual(memory_id, second["memory_id"])
        third = mp.submit_memory_write(
            session_id="private_test_sandbox_123_dsh", text=punctuation_variant,
            kind="fact", source="manual", entry="explicit", root=self.root,
        )
        self.assertEqual("applied", third["status"])
        self.assertEqual("merged_similar", third["operation"])
        self.assertEqual(memory_id, third["memory_id"])
        fourth = mp.submit_memory_write(
            session_id="private_test_sandbox_123_dsh", text=semantic_variant,
            kind="fact", source="manual", entry="explicit", root=self.root,
        )
        self.assertEqual("applied", fourth["status"])
        self.assertEqual("merged_similar", fourth["operation"])
        self.assertEqual(memory_id, fourth["memory_id"])
        records = self.memory_module.Memory().get("memories") or []
        self.assertEqual(1, len(records))
        self.assertEqual(first_text, records[0]["content"])
        archive_ids = records[0]["meta"].get("raw_archive_ids") or []
        self.assertEqual({first["raw_archive_id"], second["raw_archive_id"],
                          third["raw_archive_id"], fourth["raw_archive_id"]},
                         set(archive_ids))
        trace = trace_memory(memory_id, root=self.root)
        self.assertEqual(4, trace["count"])
        self.assertEqual({first_text, exact_variant, punctuation_variant, semantic_variant},
                         {r["raw_text"] for r in trace["records"]})
        by_id = {r["archive_id"]: r for r in trace["records"]}
        self.assertEqual("applied", by_id[first["raw_archive_id"]]["status"])
        self.assertEqual(memory_id, by_id[first["raw_archive_id"]]["memory_id"])
        for archive_id, op in ((second["raw_archive_id"], "updated_exact"),
                               (third["raw_archive_id"], "merged_similar"),
                               (fourth["raw_archive_id"], "merged_similar")):
            row = by_id[archive_id]
            self.assertEqual("merged", row["status"])
            self.assertEqual(op, row["operation"])
            self.assertEqual(memory_id, row["target_memory_id"])
            self.assertEqual("exact_or_semantic_dedupe", row["reason"])

    def test_narrative_raw_detail_survives_state_projection(self):
        import memory_policy as mp
        from memory_raw_archive import list_records
        raw = "我以前总是熬夜到凌晨两点，现在每天十一点前睡，睡前不再刷手机。"
        res = mp.submit_memory_write(
            session_id="private_test_sandbox_123_qq:1556998894", text=raw,
            kind="fact", source="manual", entry="explicit", root=self.root,
        )
        self.assertEqual("applied", res["status"])
        self.assertEqual("state", res["processed"]["kind"])
        self.assertEqual("narrative_to_state_created", res["operation"])
        records = self.memory_module.Memory().get("memories") or []
        self.assertEqual(1, len(records))
        rec = records[0]
        self.assertEqual("state", rec["kind"])
        self.assertIn("十一点前睡", rec["state_text"])
        self.assertIn("凌晨两点", rec["content"])
        rows = list_records(root=self.root, memory_id=res["memory_id"], limit=10)
        self.assertEqual(1, len(rows))
        row = rows[0]
        self.assertEqual(raw, row["raw_text"])
        self.assertEqual(rec["content"], row["stored_content"])
        self.assertEqual(rec["state_text"], row["state_text"])
        self.assertEqual(rec["fingerprint"], row["fingerprint"])
        self.assertEqual("narrative_to_state", row["reason"])
        self.assertEqual(res["raw_archive_id"], row["archive_id"])

    def test_non_owner_and_group_are_not_archived_in_main_raw_store(self):
        import memory_policy as mp
        from memory_raw_archive import archive_summary
        mp.submit_memory_write(
            session_id="private_test_sandbox_123_qq:123456", text="他人私聊：不要进主人原始归档",
            kind="fact", source="manual", entry="explicit", root=self.root,
        )
        mp.submit_memory_write(
            session_id="group_999_test_sandbox_123_qq_group:999:user:123",
            text="群聊他人：不要进主人原始归档",
            kind="fact", source="manual", entry="explicit", root=self.root,
        )
        self.assertEqual([], self.memory_module.Memory().get("memories") or [])
        self.assertEqual(0, archive_summary(root=self.root)["total"])

    def test_raw_archive_failure_blocks_main_memory_write(self):
        import memory_policy as mp
        with patch("memory_policy.archive_submission", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                mp.submit_memory_write(
                    session_id="private_test_sandbox_123_dsh",
                    text="归档失败时不允许静默写入主记忆",
                    kind="fact", source="manual", entry="explicit", root=self.root,
                )
        self.assertEqual([], self.memory_module.Memory().get("memories") or [])


if __name__ == "__main__":
    unittest.main()
