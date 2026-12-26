# -*- coding: utf-8 -*-
"""DSH mnemon <-> HCQ 统一记忆桥隔离测试。"""
import json
import os
import tempfile
import unittest
from pathlib import Path


class MemoryBridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hcq-mem-bridge-")
        self.root = Path(self.tmp.name)
        self.mdir = self.root / "mnemon"
        (self.mdir / "runtime").mkdir(parents=True, exist_ok=True)
        self.cfg = self.root / "bridge.json"
        self.cfg.write_text(json.dumps({
            "enabled": True, "dsh_mnemon_dir": str(self.mdir),
            "max_state_lines": 8, "max_user_md_bytes": 4096,
        }, ensure_ascii=False), encoding="utf-8")
        self.old_cwd = os.getcwd()
        self.old_root = os.environ.get("PROJECT_ROOT")
        os.chdir(self.root)
        os.environ["PROJECT_ROOT"] = str(self.root)
        import memory
        import memory_center
        self.memory_module = memory
        self.mc = memory_center.MemoryCenter
        self.old_instance = memory.Memory._instance
        self.old_memory_file = memory.MEMORY_FILE
        memory.Memory._instance = None
        memory.MEMORY_FILE = str(self.root / "memory.json")
        self.old_states = self.mc._conversations
        self.mc._conversations = {}

    def tearDown(self):
        self.mc._conversations = self.old_states
        self.memory_module.Memory._instance = self.old_instance
        self.memory_module.MEMORY_FILE = self.old_memory_file
        if self.old_root is None:
            os.environ.pop("PROJECT_ROOT", None)
        else:
            os.environ["PROJECT_ROOT"] = self.old_root
        os.chdir(self.old_cwd)
        self.tmp.cleanup()

    def test_inbound_outbound_and_idempotent(self):
        (self.mdir / "runtime" / "memories.json").write_text(json.dumps({
            "version": 1,
            "entries": [{
                "content": "我以前总是拖延，现在每天先做最重要的事",
                "target": "user", "importance": "high",
                "created_at": "2026-12-25T09:00:00Z",
                "updated_at": "2026-12-25T09:00:00Z",
            }],
        }, ensure_ascii=False), encoding="utf-8")
        (self.mdir / "runtime" / "USER.md").write_text(
            "# User\n- 偏好：回答简洁\n", encoding="utf-8")
        (self.mdir / "runtime" / "MEMORY.md").write_text(
            "# Memory\n- 项目规则：中间产物放指定目录\n", encoding="utf-8")

        import memory_bridge
        first = memory_bridge.sync_once(root=self.root, config_path=self.cfg,
                                        mnemon_dir=self.mdir)
        self.assertTrue(first["ok"], first)
        self.assertEqual(3, first["inbound"]["found"])
        self.assertEqual(3, first["inbound"]["ingested"])
        records = self.memory_module.Memory().get("memories") or []
        self.assertEqual(3, len(records))
        by_content = {r["content"]: r for r in records}
        story = by_content["我以前总是拖延，现在每天先做最重要的事"]
        self.assertEqual("state", story["kind"])
        self.assertIn("现状：现在每天先做最重要的事", story["state_text"])
        self.assertEqual("dsh_mnemon", story["source"])
        # HCQ -> DSH 反向投影：USER.md 受管区块含现状，原手写内容保留
        user_md = (self.mdir / "runtime" / "USER.md").read_text(encoding="utf-8")
        self.assertIn("HCQ_UNIFIED_STATE_START", user_md)
        self.assertIn("现状：现在每天先做最重要的事", user_md)
        self.assertIn("偏好：回答简洁", user_md)
        self.assertEqual(1, first["outbound"]["states"])
        self.assertTrue(first["outbound"]["written"])

        # 第二次同步：不重复写入，不把受管区块回灌成新记忆
        second = memory_bridge.sync_once(root=self.root, config_path=self.cfg,
                                         mnemon_dir=self.mdir)
        self.assertTrue(second["ok"], second)
        self.assertEqual(0, second["inbound"]["ingested"])
        self.assertGreaterEqual(second["inbound"]["already_seen"], 3)
        self.assertEqual(3, len(self.memory_module.Memory().get("memories") or []))
        self.assertEqual(1, len(self.mc.get_current_states()))

    def test_missing_mnemon_dir_is_safe(self):
        import memory_bridge
        res = memory_bridge.sync_mnemon_to_hcq(
            root=self.root, config_path=self.cfg,
            mnemon_dir=self.root / "does-not-exist")
        self.assertTrue(res["ok"])
        self.assertEqual("mnemon_dir_missing", res.get("note"))
        out = memory_bridge.project_hcq_to_mnemon(
            root=self.root, config_path=self.cfg,
            mnemon_dir=self.root / "does-not-exist")
        self.assertFalse(out["ok"])
        self.assertEqual([], self.memory_module.Memory().get("memories") or [])


if __name__ == "__main__":
    unittest.main()