# -*- coding: utf-8 -*-
"""P5.2 文件快照与回滚验收（走真实工具入口 admin.execute_tool_directly）。

Run: cd /home/wxh/robot && venv310/bin/python -m unittest tests.test_p5_file_snapshot -v
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path("/home/wxh/robot")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import admin  # noqa: E402
import task_scope  # noqa: E402
from cl import DEFAULT_ADMIN  # noqa: E402
from plugins.core_utils import correlation, file_snapshot as fs, security, tool_ledger  # noqa: E402
from plugins.core_utils import scores  # noqa: E402
from plugins.core_utils.butler import undo  # noqa: E402


class P5FileSnapshotTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sb = Path(tempfile.mkdtemp(prefix="hcq_p5_test_"))
        self._old_snap = os.environ.get("HCQ_SNAPSHOT_DIR")
        self._old_trace = os.environ.get("HCQ_TRACE_DIR")
        os.environ["HCQ_SNAPSHOT_DIR"] = str(self.sb / "snapshots")
        os.environ["HCQ_TRACE_DIR"] = str(self.sb / "traces")
        self._old_ledger_path = tool_ledger.LEDGER_PATH
        tool_ledger.LEDGER_PATH = str(self.sb / "tool_ledger.jsonl")
        self._old_audit = security.AUDIT_LOG
        security.AUDIT_LOG = str(self.sb / "audit.log")
        self._old_undo_db = undo.DB_PATH
        undo.DB_PATH = self.sb / "undo.db"
        undo._initialized = False
        self._orig_add_score = scores.add_score
        scores.add_score = lambda *a, **k: None
        fs._LAST.set(None)

    def tearDown(self):
        if self._old_snap is None:
            os.environ.pop("HCQ_SNAPSHOT_DIR", None)
        else:
            os.environ["HCQ_SNAPSHOT_DIR"] = self._old_snap
        if self._old_trace is None:
            os.environ.pop("HCQ_TRACE_DIR", None)
        else:
            os.environ["HCQ_TRACE_DIR"] = self._old_trace
        tool_ledger.LEDGER_PATH = self._old_ledger_path
        security.AUDIT_LOG = self._old_audit
        undo.DB_PATH = self._old_undo_db
        scores.add_score = self._orig_add_score
        fs._LAST.set(None)
        shutil.rmtree(self.sb, ignore_errors=True)

    async def _call(self, tool, args, turn):
        correlation.set_current(session_id="s-p5", user_id=str(DEFAULT_ADMIN), turn_id=turn)
        return await admin.execute_tool_directly(tool, args, str(DEFAULT_ADMIN))

    def _index(self, turn):
        path = self.sb / "snapshots" / turn / "index.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def _last_ledger(self):
        lines = [json.loads(x) for x in
                 Path(tool_ledger.LEDGER_PATH).read_text(encoding="utf-8").splitlines() if x.strip()]
        return lines[-1]

    async def test_write_file_snapshot_then_rollback_restores_original(self):
        target = self.sb / "docs" / "note.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("原始内容 v0\n", encoding="utf-8")
        turn = "turn-p5-restore"

        res = await self._call("write_file", {"filepath": str(target), "content": "新内容 v1\n"}, turn)
        self.assertIn("已写入", str(res))
        self.assertEqual("新内容 v1\n", target.read_text(encoding="utf-8"))

        records = self._index(turn)
        snaps = [r for r in records if r.get("event") == "snapshot"]
        self.assertEqual(1, len(snaps))
        snap = snaps[0]
        for key in ("tool", "args", "target", "backup", "ts"):
            self.assertIn(key, snap)
        self.assertEqual("write_file", snap["tool"])
        self.assertEqual(str(target.resolve()), snap["target"])
        self.assertTrue(os.path.isfile(snap["backup"]))
        self.assertEqual("原始内容 v0\n", Path(snap["backup"]).read_text(encoding="utf-8"))
        self.assertTrue(any(r.get("event") == "after" and r.get("id") == snap["id"] for r in records))

        # 账本标记：写文件工具已留快照
        tool_ledger.record("write_file", {"filepath": str(target), "content": "新内容 v1\n"}, res, turn_id=turn)
        ledger = self._last_ledger()
        self.assertEqual("saved", ledger["snapshot"])
        self.assertEqual([snap["id"]], ledger["snapshot_ids"])

        # 审计日志：策略 decision_id + 配置版本落盘
        audit = [json.loads(x) for x in
                 Path(security.AUDIT_LOG).read_text(encoding="utf-8").splitlines() if x.strip()]
        write_audit = [a for a in audit if a.get("tool") == "write_file"][-1]
        self.assertRegex(write_audit.get("decision_id", ""), r"^dec-[0-9a-f]{12}$")
        self.assertEqual(1, write_audit.get("policy_version"))
        self.assertEqual(2, write_audit.get("policy_level"))
        self.assertFalse(write_audit.get("policy_blocked"))

        rb = fs.rollback_turn(turn)
        self.assertTrue(rb["ok"], rb)
        self.assertEqual(1, rb["restored"])
        self.assertEqual("原始内容 v0\n", target.read_text(encoding="utf-8"))

        rb2 = fs.rollback_turn(turn)
        self.assertEqual(0, rb2["restored"])
        self.assertEqual("原始内容 v0\n", target.read_text(encoding="utf-8"))

    async def test_new_file_is_removed_by_rollback(self):
        target = self.sb / "created" / "fresh.txt"
        self.assertFalse(target.exists())
        turn = "turn-p5-new"
        res = await self._call("write_file", {"filepath": str(target), "content": "新建文件\n"}, turn)
        self.assertIn("已写入", str(res))
        self.assertTrue(target.is_file())
        snaps = [r for r in self._index(turn) if r.get("event") == "snapshot"]
        self.assertFalse(snaps[0]["existed"])
        self.assertEqual("", snaps[0]["backup"])

        rb = fs.rollback_turn(turn)
        self.assertTrue(rb["ok"], rb)
        self.assertEqual(1, rb["removed"])
        self.assertFalse(target.exists())

    async def test_multiple_writes_rollback_in_reverse_order(self):
        target = self.sb / "multi.txt"
        target.write_text("v0\n", encoding="utf-8")
        turn = "turn-p5-multi"
        await self._call("write_file", {"filepath": str(target), "content": "v1\n"}, turn)
        await self._call("write_file", {"filepath": str(target), "content": "v2\n"}, turn)
        self.assertEqual("v2\n", target.read_text(encoding="utf-8"))
        ids = [r["id"] for r in self._index(turn) if r.get("event") == "snapshot"]
        self.assertEqual(2, len(ids))

        rb = fs.rollback_turn(turn)
        self.assertTrue(rb["ok"], rb)
        self.assertEqual(2, rb["restored"])
        self.assertEqual(ids[1], rb["results"][0]["id"])
        self.assertEqual("v0\n", target.read_text(encoding="utf-8"))

    async def test_rollback_skips_when_file_changed_after_snapshot(self):
        target = self.sb / "edited.txt"
        target.write_text("v0\n", encoding="utf-8")
        turn = "turn-p5-modified"
        await self._call("write_file", {"filepath": str(target), "content": "v1\n"}, turn)
        target.write_text("用户后来改的\n", encoding="utf-8")

        rb = fs.rollback_turn(turn)
        self.assertTrue(rb["ok"], rb)
        self.assertEqual(0, rb["restored"])
        self.assertEqual(1, len(rb["skipped"]))
        self.assertEqual("用户后来改的\n", target.read_text(encoding="utf-8"))

        rb2 = fs.rollback_turn(turn, force=True)
        self.assertTrue(rb2["ok"], rb2)
        self.assertTrue(any(r.get("status") == "forced" for r in rb2["results"]))
        self.assertEqual("v0\n", target.read_text(encoding="utf-8"))

    async def test_non_file_tool_no_snapshot_and_ledger_not_reversible(self):
        target = self.sb / "readme.txt"
        target.write_text("hello p5\n", encoding="utf-8")
        turn = "turn-p5-read"
        res = await self._call("read_file", {"filepath": str(target)}, turn)
        self.assertIn("hello p5", str(res))
        self.assertFalse((self.sb / "snapshots" / turn).exists())

        tool_ledger.record("read_file", {"filepath": str(target)}, res, turn_id=turn)
        ledger = self._last_ledger()
        self.assertEqual("not_reversible", ledger["snapshot"])
        self.assertNotIn("snapshot_ids", ledger)
        # 不是写文件工具，即使带 filepath 也不生成快照
        self.assertEqual([], fs.target_paths("json_query", {"filepath": str(target)}))

    async def test_cli_list_and_turn_rollback(self):
        target = self.sb / "cli.txt"
        target.write_text("v0\n", encoding="utf-8")
        turn = "turn-p5-cli"
        await self._call("write_file", {"filepath": str(target), "content": "v1\n"}, turn)
        env = dict(os.environ, HCQ_SNAPSHOT_DIR=str(self.sb / "snapshots"))
        script = str(ROOT / "tools" / "rollback.py")
        listed = subprocess.run([sys.executable, script, "--list"], capture_output=True,
                                text=True, env=env, cwd=str(ROOT), timeout=30)
        self.assertEqual(0, listed.returncode, listed.stderr)
        self.assertIn(turn, listed.stdout)
        done = subprocess.run([sys.executable, script, "--turn", turn, "--json"],
                              capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=30)
        self.assertEqual(0, done.returncode, done.stderr)
        payload = json.loads(done.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(1, payload["restored"])
        self.assertEqual("v0\n", target.read_text(encoding="utf-8"))

    async def test_gc_expires_old_snapshots_and_task_scope_cleans_them(self):
        root = self.sb / "snapshots"
        old_turn = root / "turn-old"
        old_turn.mkdir(parents=True)
        old_file = old_turn / "index.jsonl"
        old_file.write_text("{}\n", encoding="utf-8")
        old = time.time() - 8 * 86400
        os.utime(old_file, (old, old))
        os.utime(old_turn, (old, old))
        fresh = root / "turn-fresh"
        fresh.mkdir(parents=True)
        (fresh / "index.jsonl").write_text("{}\n", encoding="utf-8")

        self.assertEqual(1, fs.gc(days=7))
        self.assertFalse(old_turn.exists())
        self.assertTrue(fresh.exists())

        # TaskScope 回收路径顺带清理过期快照
        old_turn2 = root / "turn-old2"
        old_turn2.mkdir(parents=True)
        old_file2 = old_turn2 / "index.jsonl"
        old_file2.write_text("{}\n", encoding="utf-8")
        os.utime(old_file2, (old, old))
        os.utime(old_turn2, (old, old))
        scope = task_scope.TaskScope("task-p5-gc")
        scope.cleanup()
        self.assertFalse(old_turn2.exists())
        self.assertTrue(fresh.exists())


if __name__ == "__main__":
    unittest.main()