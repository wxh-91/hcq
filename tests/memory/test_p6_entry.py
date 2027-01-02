# -*- coding: utf-8 -*-
"""Full AI entry proof for the P6 recall tool contract (offline replay)."""
import json
import os
import unittest
from unittest.mock import patch

from tests.eval.run_eval import _setup_sandbox, _ledger_new, _ledger_size, run_case


class P6RecallEntryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._env = {k: os.environ.get(k) for k in ("PROJECT_ROOT", "HCQ_CONVERSATION_DIR", "HCQ_RECORD_LLM")}
        self._cwd = os.getcwd()

    async def asyncTearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        os.chdir(self._cwd)

    async def test_model_can_call_cross_date_full_recall(self):
        sandbox = _setup_sandbox()
        original = "唯一原话标记：" + "完整细节" * 100
        log_dir = sandbox / "conversations"
        log_dir.mkdir(parents=True, exist_ok=True)
        record = {"ts": "2020-01-02T03:04:05", "session_id": "private_test_old",
                  "turn_id": "turn-old", "role": "assistant", "content": original}
        (log_dir / "2020-01-02.jsonl").write_text(
            json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8",
        )
        case = {
            "case_id": "p6-recall-full-entry", "kind": "tool",
            "model": "deepseek-flash-official",
            "prompt": "还记得之前那段唯一原话标记吗？请逐字找回原文。",
            "llm_responses": [
                {"model": "deepseek-flash", "content": "", "tool_calls": [{
                    "name": "recall_conversation",
                    "arguments": {"keyword": "唯一原话标记", "date": "2020-01-02",
                                  "session_id": "private_test_old", "limit": 1, "full": True},
                }]},
                {"model": "deepseek-flash", "content": "已逐字找回原文。"},
            ],
            "expect": {"tool_called": ["recall_conversation"],
                       "must_contain": ["已逐字找回原文。"],
                       "must_not_contain": ["Traceback", "执行失败"]},
        }
        offset = _ledger_size(sandbox)
        import memory
        from memory_center import MemoryCenter
        from plugins.core_utils import conversation_log, tool_ledger
        # run_eval normally imports modules after its one sandbox is prepared.
        # When combined with other tests, explicitly rebind their module-level
        # paths and singleton state to this test's sandbox.
        with patch.object(conversation_log, "LOG_DIR", log_dir), \
             patch.object(tool_ledger, "LEDGER_PATH", str(sandbox / "workspace" / "tool_ledger.jsonl")), \
             patch.object(memory, "MEMORY_FILE", str(sandbox / "memory.json")), \
             patch.object(memory.Memory, "_instance", None), \
             patch.object(memory.knowledge_db, "_db_path", str(sandbox / "knowledge.db")), \
             patch.object(MemoryCenter, "_conversations", {}), \
             patch.object(MemoryCenter, "_turn_seq", {}), \
             patch.object(MemoryCenter, "_restore_blocked", set()):
            memory.knowledge_db._init_db()
            result = await run_case(case, sandbox)
            receipts = _ledger_new(sandbox, offset)
        self.assertTrue(result["ok"], result)
        self.assertEqual(["recall_conversation"], result["tools"], result)
        self.assertEqual(1, len(receipts), receipts)
        self.assertEqual("success", receipts[0].get("status"), receipts)
        self.assertIn(original, receipts[0].get("result", ""), receipts)


if __name__ == "__main__":
    unittest.main()
