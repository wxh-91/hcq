# -*- coding: utf-8 -*-
"""HCQ 全量工具与模块经验卡（后端资产查询层）。

经验卡保存在 knowledge.db 的 experience_cards 表中，与 skill_base（报错自愈）
分开存放，避免大量卡片污染现有报错指南检索。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

DEFAULT_DB_NAME = "knowledge.db"


def default_db_path(root: Optional[Any] = None) -> Path:
    if root:
        r = Path(root)
        return r if r.name == DEFAULT_DB_NAME else r / DEFAULT_DB_NAME
    env_root = os.environ.get("PROJECT_ROOT")
    base = Path(env_root) if env_root else Path(__file__).resolve().parent
    return base / DEFAULT_DB_NAME


def connect(db_path: Optional[Any] = None) -> sqlite3.Connection:
    p = Path(db_path) if db_path else default_db_path()
    conn = sqlite3.connect(str(p), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS experience_cards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            card_id TEXT NOT NULL UNIQUE,
            card_type TEXT NOT NULL,
            name TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            when_to_use TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '',
            structured_json TEXT NOT NULL DEFAULT '{}',
            keywords TEXT NOT NULL DEFAULT '',
            source_hash TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            verified INTEGER NOT NULL DEFAULT 1,
            generated_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_experience_cards_type ON experience_cards(card_type)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_experience_cards_name ON experience_cards(name)"
    )


def _keywords_text(keywords: Any) -> str:
    if isinstance(keywords, str):
        return keywords
    if isinstance(keywords, Iterable):
        return ",".join(str(x).strip() for x in keywords if str(x).strip())
    return ""


def _row_to_card(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    try:
        d["structured"] = json.loads(d.pop("structured_json", "{}") or "{}")
    except Exception:
        d["structured"] = {}
    d["verified"] = bool(d.get("verified"))
    raw_kw = d.get("keywords") or ""
    d["keyword_list"] = [k.strip() for k in str(raw_kw).split(",") if k.strip()]
    return d


def upsert_cards(
    records: Iterable[Dict[str, Any]],
    db_path: Optional[Any] = None,
) -> int:
    """按 card_id 幂等写入或更新经验卡，返回处理条数。"""
    records = list(records)
    if not records:
        return 0
    conn = connect(db_path)
    try:
        ensure_schema(conn)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with conn:
            for r in records:
                cid = str(r.get("card_id") or "").strip()
                ctype = str(r.get("card_type") or "").strip()
                name = str(r.get("name") or "").strip()
                if not cid or not ctype or not name:
                    raise ValueError("经验卡缺少 card_id/card_type/name")
                structured = r.get("structured")
                if not isinstance(structured, dict):
                    structured = {}
                conn.execute(
                    """
                    INSERT INTO experience_cards
                        (card_id, card_type, name, category, summary, when_to_use,
                         content, structured_json, keywords, source_hash, model,
                         verified, generated_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(card_id) DO UPDATE SET
                        card_type=excluded.card_type,
                        name=excluded.name,
                        category=excluded.category,
                        summary=excluded.summary,
                        when_to_use=excluded.when_to_use,
                        content=excluded.content,
                        structured_json=excluded.structured_json,
                        keywords=excluded.keywords,
                        source_hash=excluded.source_hash,
                        model=excluded.model,
                        verified=excluded.verified,
                        generated_at=excluded.generated_at,
                        updated_at=excluded.updated_at
                    """,
                    (
                        cid,
                        ctype,
                        name,
                        str(r.get("category") or ""),
                        str(r.get("summary") or ""),
                        str(r.get("when_to_use") or ""),
                        str(r.get("content") or ""),
                        json.dumps(structured, ensure_ascii=False, sort_keys=True),
                        _keywords_text(r.get("keywords")),
                        str(r.get("source_hash") or ""),
                        str(r.get("model") or ""),
                        1 if r.get("verified", True) else 0,
                        str(r.get("generated_at") or now),
                        now,
                    ),
                )
        return len(records)
    finally:
        conn.close()


def get_card(card_id: str, db_path: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    conn = connect(db_path)
    try:
        ensure_schema(conn)
        row = conn.execute(
            "SELECT * FROM experience_cards WHERE card_id = ?", (str(card_id),)
        ).fetchone()
        return _row_to_card(row) if row else None
    finally:
        conn.close()


def list_cards(
    card_type: str = "",
    limit: int = 500,
    offset: int = 0,
    db_path: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    conn = connect(db_path)
    try:
        ensure_schema(conn)
        sql = (
            "SELECT id, card_id, card_type, name, category, summary, when_to_use, "
            "keywords, model, verified, generated_at, updated_at FROM experience_cards"
        )
        args: List[Any] = []
        if card_type:
            sql += " WHERE card_type = ?"
            args.append(str(card_type))
        sql += " ORDER BY card_type, name LIMIT ? OFFSET ?"
        args.extend([max(1, int(limit or 500)), max(0, int(offset or 0))])
        rows = conn.execute(sql, args).fetchall()
        return [_row_to_card(r) for r in rows]
    finally:
        conn.close()


def search_cards(
    query: str,
    card_type: str = "",
    limit: int = 5,
    db_path: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """轻量关键词检索：命中姓名/关键词/摘要/适用范围/正文即计分。"""
    q = str(query or "").strip().lower()
    if not q:
        return []
    tokens = [t for t in q.replace("_", " ").replace("-", " ").split() if t]
    conn = connect(db_path)
    try:
        ensure_schema(conn)
        sql = "SELECT * FROM experience_cards WHERE verified = 1"
        args: List[Any] = []
        if card_type:
            sql += " AND card_type = ?"
            args.append(str(card_type))
        rows = conn.execute(sql, args).fetchall()
        scored = []
        for row in rows:
            card = _row_to_card(row)
            name = str(card.get("name") or "").lower()
            keywords = [str(k).lower() for k in card.get("keyword_list") or []]
            hay = " ".join(
                [
                    name,
                    str(card.get("summary") or ""),
                    str(card.get("when_to_use") or ""),
                    str(card.get("keywords") or ""),
                    str(card.get("content") or ""),
                ]
            ).lower()
            score = 0.0
            if q in name:
                score += 12
            if q in hay:
                score += 6
            for tok in tokens:
                if tok and tok in name:
                    score += 5
                if tok and any(tok in k or k in tok for k in keywords if k):
                    score += 3
                elif tok and tok in hay:
                    score += 1
            if score > 0:
                card["score"] = round(score, 2)
                scored.append(card)
        scored.sort(key=lambda c: (-float(c["score"]), str(c["card_id"])))
        return scored[: max(1, int(limit or 5))]
    finally:
        conn.close()


def stats(db_path: Optional[Any] = None) -> Dict[str, Any]:
    conn = connect(db_path)
    try:
        ensure_schema(conn)
        by_type = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT card_type, COUNT(*) FROM experience_cards GROUP BY card_type"
            ).fetchall()
        }
        return {
            "db_path": str(db_path or default_db_path()),
            "total": conn.execute("SELECT COUNT(*) FROM experience_cards").fetchone()[0],
            "by_type": by_type,
        }
    finally:
        conn.close()


def _main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="HCQ 经验卡查询")
    ap.add_argument("action", choices=["stats", "search", "show", "export"])
    ap.add_argument("value", nargs="?", default="")
    ap.add_argument("--type", default="")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--db", default="")
    args = ap.parse_args()
    db = args.db or None
    if args.action == "stats":
        print(json.dumps(stats(db), ensure_ascii=False, indent=2))
    elif args.action == "search":
        rows = search_cards(args.value, card_type=args.type, limit=args.limit, db_path=db)
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    elif args.action == "show":
        print(json.dumps(get_card(args.value, db_path=db), ensure_ascii=False, indent=2))
    elif args.action == "export":
        rows = list_cards(card_type=args.type, limit=100000, db_path=db)
        if args.value:
            with open(args.value, "w", encoding="utf-8") as fh:
                for row in rows:
                    full = get_card(row["card_id"], db_path=db)
                    fh.write(json.dumps(full, ensure_ascii=False) + "\n")
        print(json.dumps({"exported": len(rows), "path": args.value}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
