# -*- coding: utf-8 -*-
import sqlite3
import tempfile
import unittest
from pathlib import Path

import experience_cards


ROOT = Path(__file__).resolve().parents[1]


class ExperienceCardsTest(unittest.TestCase):
    def test_all_active_tools_have_cards_with_grounded_params(self):
        tc = sqlite3.connect(str(ROOT / "tool_center" / "tool_center.db"))
        active = {r[0] for r in tc.execute("SELECT name FROM tools WHERE is_active=1").fetchall()}
        meta = {}
        for name, schema_json in tc.execute(
            "SELECT name, schema_json FROM tools WHERE is_active=1"
        ).fetchall():
            import json
            try:
                params = (json.loads(schema_json or "{}").get("function") or {}).get("parameters") or {}
            except Exception:
                params = {}
            meta[name] = set((params.get("properties") or {}).keys())
        tc.close()
        db = ROOT / "knowledge.db"
        conn = experience_cards.connect(db)
        try:
            experience_cards.ensure_schema(conn)
            rows = conn.execute(
                "SELECT card_id, name, summary, content, structured_json, verified "
                "FROM experience_cards WHERE card_type='tool'"
            ).fetchall()
        finally:
            conn.close()
        by_name = {r["name"]: r for r in rows}
        missing = sorted(active - set(by_name))
        self.assertEqual([], missing, "active 工具缺少经验卡: %s" % missing[:10])
        for name in active:
            card = by_name[name]
            self.assertTrue(card["verified"])
            self.assertTrue(str(card["summary"]).strip())
            self.assertIn(name, card["content"])
            import json
            structured = json.loads(card["structured_json"] or "{}")
            example_args = structured.get("example_args") or {}
            self.assertTrue(set(example_args).issubset(meta[name]),
                            "%s 经验卡示例参数包含不存在的参数" % name)

    def test_module_cards_cover_core_modules(self):
        stats = experience_cards.stats(ROOT / "knowledge.db")
        self.assertGreaterEqual(stats["by_type"].get("module", 0), 25)
        for rel in ("ai.py", "experience_bank.py", "agent_runtime/orchestrator.py",
                    "governance/contract.py", "memory_hub/service.py"):
            card = experience_cards.get_card("module:" + rel, db_path=ROOT / "knowledge.db")
            self.assertIsNotNone(card, "缺少模块经验卡: " + rel)
            self.assertTrue(card["content"].startswith("# 模块经验卡"))
            self.assertTrue(card["structured"].get("entry_points"))

    def test_search_and_skill_base_not_polluted(self):
        hits = experience_cards.search_cards("system_status", card_type="tool", limit=3,
                                             db_path=ROOT / "knowledge.db")
        self.assertTrue(hits)
        self.assertEqual("system_status", hits[0]["name"])
        conn = sqlite3.connect(str(ROOT / "knowledge.db"))
        polluted = conn.execute(
            "SELECT COUNT(*) FROM skill_base WHERE title LIKE '工具经验卡%' OR title LIKE '模块经验卡%'"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(0, polluted)

    def test_upsert_idempotent_and_search_on_temp_db(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "knowledge.db"
            rec = {
                "card_id": "tool:demo_card",
                "card_type": "tool",
                "name": "demo_card",
                "category": "demo",
                "summary": "演示经验卡",
                "when_to_use": "测试时",
                "content": "# 工具经验卡：demo_card\n演示",
                "structured": {"a": 1},
                "keywords": ["demo_card", "测试"],
                "source_hash": "abc",
                "model": "test",
                "verified": True,
            }
            self.assertEqual(1, experience_cards.upsert_cards([rec], db_path=db))
            rec2 = dict(rec, summary="更新后的演示经验卡")
            self.assertEqual(1, experience_cards.upsert_cards([rec2], db_path=db))
            self.assertEqual(1, experience_cards.stats(db)["total"])
            got = experience_cards.get_card("tool:demo_card", db_path=db)
            self.assertEqual("更新后的演示经验卡", got["summary"])
            self.assertTrue(experience_cards.search_cards("demo_card", db_path=db))


if __name__ == "__main__":
    unittest.main()
