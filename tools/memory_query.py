#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only query for the Stage 1 raw conversation log and tool receipts.

Examples:
    python3 tools/memory_query.py --date 2026-12-10 --limit 100
    python3 tools/memory_query.py --session private_123 --keyword 登录
    python3 tools/memory_query.py --session private_123 --tools
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from plugins.core_utils import conversation_log  # noqa: E402

LEDGER = ROOT / "workspace" / "tool_ledger.jsonl"
AUDIT = ROOT / "audit.log"


def _short(text, width: int = 240) -> str:
    text = str(text or "").replace("\r", " ").replace("\n", " ")
    return text if len(text) <= width else text[:width] + "..."


def _read_jsonl(path: Path):
    if not path.exists():
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except Exception:
                    continue
    except Exception:
        return


def _tool_rows(session_id: str):
    for rec in _read_jsonl(LEDGER):
        if session_id and rec.get("session_id") != session_id:
            continue
        yield "ledger", rec
    for rec in _read_jsonl(AUDIT):
        if session_id and rec.get("session_id") != session_id:
            continue
        yield "audit", rec


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 1 memory query (read-only)")
    parser.add_argument("--date", default="", help="YYYY-MM-DD; empty means all days")
    parser.add_argument("--session", default="", help="session_id, e.g. private_123")
    parser.add_argument("--keyword", default="", help="substring match on content")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--tools", action="store_true", help="also show tool receipts")
    parser.add_argument("--json", action="store_true", help="print JSON lines")
    args = parser.parse_args()

    count = 0
    for rec in conversation_log.iter_records(
        date=args.date, session_id=args.session, keyword=args.keyword, limit=args.limit
    ):
        if args.json:
            print(json.dumps(rec, ensure_ascii=False))
        else:
            print("[%s] %-9s %s turn=%s" % (
                rec.get("ts", ""), rec.get("role", ""),
                rec.get("session_id", ""), rec.get("turn_id", "")))
            print("  " + _short(rec.get("content", "")))
        count += 1
    print("# conversation records: %d" % count)

    if args.tools:
        tool_count = 0
        for source, rec in _tool_rows(args.session):
            if args.json:
                rec["_source"] = source
                print(json.dumps(rec, ensure_ascii=False))
            else:
                print("[%s] %-6s %-24s turn=%s status=%s" % (
                    rec.get("ts", ""), source, rec.get("tool", ""),
                    rec.get("turn_id", ""), rec.get("status", "")))
                print("  args=" + _short(rec.get("args", ""), 160))
                print("  result=" + _short(rec.get("result_preview", rec.get("result", "")), 200))
            tool_count += 1
        print("# tool receipts: %d" % tool_count)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
