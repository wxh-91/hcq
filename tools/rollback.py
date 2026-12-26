#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P5 文件快照回滚工具。

用法：
  venv310/bin/python tools/rollback.py --list
  venv310/bin/python tools/rollback.py --list --turn <turn_id>
  venv310/bin/python tools/rollback.py --turn <turn_id> [--force] [--json]

默认只恢复“快照之后没有再被改过”的文件；若目标文件在快照之后又被修改，
会跳过并提示，确认要覆盖时加 --force。快照目录由 HCQ_SNAPSHOT_DIR 或
PROJECT_ROOT/workspace/snapshots 决定。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from plugins.core_utils import file_snapshot as fs  # noqa: E402


def _print_turns(turns, target_turn=""):
    if target_turn:
        turns = [t for t in turns if t["turn_id"] == fs.safe_turn_id(target_turn)]
    if not turns:
        print("没有快照记录。")
        return
    for t in turns:
        print("turn %s | 快照 %d | 待恢复 %d | 最近 %s | 工具 %s"
              % (t["turn_id"], t["snapshots"], t["pending"], t.get("last_ts") or "-",
                 ",".join(t.get("tools") or [])))
        for target in t.get("targets") or []:
            print("    - %s" % target)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="HCQ 文件快照回滚")
    parser.add_argument("--list", action="store_true", help="查看快照轮次")
    parser.add_argument("--turn", default="", help="指定 turn_id")
    parser.add_argument("--force", action="store_true", help="覆盖快照后被修改过的文件")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    if args.list or not args.turn:
        turns = fs.list_turns()
        if args.json:
            print(json.dumps(turns, ensure_ascii=False, indent=2))
        else:
            _print_turns(turns, args.turn)
        return 0

    result = fs.rollback_turn(args.turn, force=args.force)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1
    if not result.get("ok"):
        print("回滚失败：%s" % result.get("error"))
        return 1
    print("turn %s 回滚完成：恢复 %d，移除新建文件 %d，跳过 %d"
          % (result.get("turn_id"), result.get("restored", 0),
             result.get("removed", 0), len(result.get("skipped") or [])))
    for item in result.get("results") or []:
        line = "  %s  %s" % (item.get("status"), item.get("target"))
        if item.get("reason"):
            line += " — " + str(item.get("reason"))
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())