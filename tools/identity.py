#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""身份透传守卫 CLI（P1）。

用法（在 /home/wxh/robot 下）：
  venv310/bin/python tools/identity.py --status
  venv310/bin/python tools/identity.py --report        # 汇总 shadow / audit 日志
  venv310/bin/python tools/identity.py --mode shadow   # shadow / enforce / off
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import identity_guard as ig  # noqa: E402


def _load(path: Path):
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
    except OSError:
        pass
    return rows


def render_report(root: Path) -> str:
    cfg = ig.get_config(root)
    shadow = _load(root / str(cfg.get("shadow_log") or ig.DEFAULT_CONFIG["shadow_log"]))
    audit = _load(root / str(cfg.get("audit_log") or ig.DEFAULT_CONFIG["audit_log"]))
    lines = [
        "# 身份透传守卫状态",
        "",
        "- 当前模式：`%s`" % ig.get_mode(root),
        "- shadow 记录：%d 条；audit 记录：%d 条" % (len(shadow), len(audit)),
    ]
    if shadow:
        dec = Counter(r.get("decision") for r in shadow)
        cur = Counter(r.get("current_decision") for r in shadow)
        why = Counter(r.get("reason") for r in shadow)
        changed = sum(1 for r in shadow if r.get("would_change"))
        lines += [
            "- shadow 注入身份后的判定：%s；当前（无身份）判定：%s" % (dict(dec), dict(cur)),
            "- 注入身份会改变结果的调用：%d / %d（%.1f%%）" % (
                changed, len(shadow), 100.0 * changed / len(shadow)),
            "- 原因分布：%s" % dict(why),
            "- 最近一条：%s" % (shadow[-1].get("ts") or ""),
        ]
    if audit:
        dec = Counter(r.get("decision") for r in audit)
        lines.append("- audit 判定分布：%s；最近一条：%s" % (dict(dec), audit[-1].get("ts") or ""))
    lines.append("")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="HCQ 身份透传守卫")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--mode", default="", help="shadow | enforce | off")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.mode:
        ok = ig.set_mode(args.mode, ROOT)
        if not ok:
            print("未知模式：%s（可选 shadow / enforce / off）" % args.mode)
            return 1
        print("身份透传模式已设为：%s" % args.mode)
        return 0
    if args.status:
        data = {"mode": ig.get_mode(ROOT), "config": ig.get_config(ROOT),
                "guarded_tools": list(ig.PATH_GUARDED_TOOLS)}
        print(json.dumps(data, ensure_ascii=False, indent=2) if args.json
              else "mode=%s guarded_tools=%s" % (data["mode"], ",".join(data["guarded_tools"])))
        return 0
    if args.report or True:
        print(render_report(ROOT))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())