#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主记忆写入审批 CLI。

用法（在 /home/wxh/robot 下）：
  venv310/bin/python tools/memory_approval.py list [--status pending] [--json]
  venv310/bin/python tools/memory_approval.py policy
  venv310/bin/python tools/memory_approval.py approve <request_id> [--actor local-admin] [--note "..."]
  venv310/bin/python tools/memory_approval.py reject <request_id> [--actor local-admin] [--note "..."]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import memory_policy  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="HCQ 主记忆写入审批")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="列出审批请求")
    p_list.add_argument("--status", default="", choices=["", "pending", "approved", "rejected"])
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--json", action="store_true")

    sub.add_parser("policy", help="显示策略概览")

    for name in ("approve", "reject"):
        p_dec = sub.add_parser(name, help=("批准" if name == "approve" else "拒绝") + "一条请求")
        p_dec.add_argument("request_id")
        p_dec.add_argument("--actor", default="local-admin")
        p_dec.add_argument("--note", default="")

    args = parser.parse_args()
    if args.cmd == "policy":
        print(json.dumps(memory_policy.policy_summary(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "list":
        rows = memory_policy.list_requests(status=args.status, limit=args.limit)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            if not rows:
                print("无审批请求")
            for row in rows:
                snippet = str(row.get("text") or "").replace("\n", " ")[:80]
                print("%s | %s | %s | %s | %s" % (
                    row.get("id"), row.get("status"), row.get("session_id"),
                    row.get("entry"), snippet,
                ))
        return 0
    res = memory_policy.decide_request(
        args.request_id, args.cmd, actor=args.actor, note=args.note,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())