#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Daily HCQ trace/token report and per-turn call-tree viewer.

Usage:
  venv310/bin/python tools/trace_report.py
  venv310/bin/python tools/trace_report.py --date 2026-12-18 --turn turn-xxx
  venv310/bin/python tools/trace_report.py --json
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(os.environ.get("PROJECT_ROOT") or Path(__file__).resolve().parents[1])


def load_jsonl(path: Path) -> list:
    rows = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    if line.strip():
                        rows.append(json.loads(line))
                except (ValueError, TypeError):
                    continue
    except OSError:
        pass
    return rows


def _traces(root: Path, day: str) -> list:
    directory = root / "workspace" / "traces"
    paths = [directory / (day + ".jsonl")] if day else sorted(directory.glob("*.jsonl"))
    rows = []
    for path in paths:
        rows.extend(load_jsonl(path))
    if day:
        rows = [r for r in rows if str(r.get("ts") or "").startswith(day)]
    return rows


def _db_rows(root: Path, day: str) -> tuple[list, list]:
    path = root / "workspace" / "agent_runtime" / "agent.db"
    if not path.exists():
        return [], []
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tasks = [dict(r) for r in conn.execute("SELECT * FROM tasks")]
        if day:
            tasks = [r for r in tasks if str(r.get("created_at") or "").startswith(day)]
        ids = [str(r.get("task_id")) for r in tasks]
        subs = []
        if ids:
            marks = ",".join("?" for _ in ids)
            subs = [dict(r) for r in conn.execute(
                "SELECT * FROM subtasks WHERE task_id IN (%s)" % marks, ids,
            )]
        return tasks, subs
    finally:
        conn.close()


def _meta(task: dict) -> dict:
    value = task.get("meta")
    if isinstance(value, dict):
        return value
    try:
        return json.loads(value or "{}")
    except Exception:
        return {}


def _rate(numerator: int, denominator: int) -> float:
    return round(100.0 * numerator / denominator, 2) if denominator else 0.0


def _tokens(spans: list) -> dict:
    llm = [s for s in spans if s.get("kind") == "llm_call"]
    tokens_in = sum(int((s.get("attrs") or {}).get("tokens_in") or 0) for s in llm)
    tokens_out = sum(int((s.get("attrs") or {}).get("tokens_out") or 0) for s in llm)
    return {"llm_calls": len(llm), "tokens_in": tokens_in,
            "tokens_out": tokens_out, "tokens_total": tokens_in + tokens_out}


def build_report(root: Path = ROOT, day: str = "") -> dict:
    spans = _traces(root, day)
    tasks, subs = _db_rows(root, day)
    ledger = load_jsonl(root / "workspace" / "tool_ledger.jsonl")
    if day:
        ledger = [r for r in ledger if str(r.get("ts") or "").startswith(day)]
    tool_ok = sum(1 for r in ledger if r.get("status") == "success")
    evidence_finished = [s for s in subs if s.get("status") in ("success", "partial", "failed")]
    evidence_ok = sum(1 for s in evidence_finished if s.get("status") == "success")
    task_ok = sum(1 for t in tasks if t.get("status") == "done")
    replanned = sum(1 for t in tasks if int(_meta(t).get("replan_count") or 0) > 0)
    trace_tools = [s for s in spans if s.get("kind") == "tool_call"]
    task_to_trace = {str((s.get("attrs") or {}).get("task_id")): str(s.get("trace_id"))
                     for s in spans if s.get("kind") == "agent_task"
                     and (s.get("attrs") or {}).get("task_id")}
    trace_tool_counts = Counter(str(s.get("trace_id")) for s in trace_tools)
    ledger_trace_counts = Counter(
        task_to_trace.get(str(r.get("turn_id") or ""), str(r.get("turn_id") or ""))
        for r in ledger
    )
    mismatch_ids = sorted(tid for tid, count in trace_tool_counts.items()
                          if ledger_trace_counts.get(tid, 0) != count)
    return {
        "date": day or "all",
        "tasks": {"total": len(tasks), "done": task_ok,
                  "success_rate_pct": _rate(task_ok, len(tasks)),
                  "replanned": replanned, "replan_rate_pct": _rate(replanned, len(tasks))},
        "tools": {"ledger_total": len(ledger), "ledger_success": tool_ok,
                  "success_rate_pct": _rate(tool_ok, len(ledger)),
                  "trace_total": len(trace_tools),
                  "compared_trace_ids": len(trace_tool_counts),
                  "mismatch_trace_ids": mismatch_ids,
                  "reconciled": not mismatch_ids,
                  "daily_total_matches": len(trace_tools) == len(ledger)},
        "evidence": {"finished": len(evidence_finished), "passed": evidence_ok,
                     "pass_rate_pct": _rate(evidence_ok, len(evidence_finished))},
        "tokens": _tokens(spans),
        "trace_spans": len(spans),
        "trace_ids": sorted({str(s.get("trace_id")) for s in spans if s.get("trace_id")}),
    }


def call_tree(spans: list, trace_id: str) -> str:
    selected = [s for s in spans if str(s.get("trace_id")) == trace_id]
    if not selected:
        return "未找到 trace_id：%s" % trace_id
    children = defaultdict(list)
    by_id = {str(s.get("span_id")): s for s in selected}
    for span in selected:
        children[str(span.get("parent_id") or "")].append(span)
    lines = ["TRACE %s（%d spans）" % (trace_id, len(selected))]

    def walk(parent: str, depth: int, seen: set) -> None:
        for span in children.get(parent, []):
            sid = str(span.get("span_id"))
            if sid in seen:
                continue
            seen.add(sid)
            attrs = span.get("attrs") or {}
            extras = []
            if span.get("kind") == "llm_call":
                extras.append("tokens=%s+%s" % (attrs.get("tokens_in") or 0,
                                                attrs.get("tokens_out") or 0))
            if span.get("kind") == "tool_call":
                extras.append("tool_status=%s" % (attrs.get("status") or span.get("status")))
            lines.append("%s- %s/%s [%s] %sms%s" % (
                "  " * depth, span.get("kind"), span.get("name"), span.get("status"),
                span.get("elapsed_ms"), ("；" + "；".join(extras)) if extras else ""))
            walk(sid, depth + 1, seen)

    roots = [s for s in selected if not s.get("parent_id") or str(s.get("parent_id")) not in by_id]
    seen = set()
    walk("", 0, seen)
    for root in roots:
        sid = str(root.get("span_id"))
        if sid in seen:
            continue
        parent = str(root.get("parent_id") or "")
        walk(parent, 0, seen)
    return "\n".join(lines)


def markdown(report: dict) -> str:
    t, tools, ev, tok = (report[k] for k in ("tasks", "tools", "evidence", "tokens"))
    lines = [
        "# HCQ 每日运行报表（%s）" % report["date"], "",
        "| 指标 | 数值 | 对账口径 |", "|---|---:|---|",
        "| 任务成功率 | %.2f%%（%d/%d） | agent.db tasks.status=done |" % (
            t["success_rate_pct"], t["done"], t["total"]),
        "| 工具成功率 | %.2f%%（%d/%d） | tool_ledger.jsonl |" % (
            tools["success_rate_pct"], tools["ledger_success"], tools["ledger_total"]),
        "| 证据通过率 | %.2f%%（%d/%d） | agent.db 已完成子任务，skipped 不计 |" % (
            ev["pass_rate_pct"], ev["passed"], ev["finished"]),
        "| replan 率 | %.2f%%（%d/%d） | agent.db meta.replan_count>0 |" % (
            t["replan_rate_pct"], t["replanned"], t["total"]),
        "| token 成本 | 输入 %d；输出 %d；合计 %d | traces.llm_call usage，共 %d 次 |" % (
            tok["tokens_in"], tok["tokens_out"], tok["tokens_total"], tok["llm_calls"]),
        "| 工具 trace 对账 | %s（%d 个 trace；trace %d / 全日 ledger %d） | 同 trace/任务 id 逐条对账；上线前历史无 trace 不计差额 |" % (
            "一致" if tools["reconciled"] else "存在差额", tools["compared_trace_ids"],
            tools["trace_total"], tools["ledger_total"]),
        "", "trace 覆盖：%d spans / %d 个 trace_id。" % (report["trace_spans"], len(report["trace_ids"])),
        "金额为站点动态价格且当前模型配置未固定单价，因此本报表只把 token 作为可比成本，不虚构美元金额。",
    ]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="HCQ trace/token daily report")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"))
    ap.add_argument("--turn", action="append", default=[], help="打印指定 trace_id 的调用树，可重复")
    ap.add_argument("--json", action="store_true", help="同时输出机器可读 JSON")
    args = ap.parse_args()
    root = Path(args.root)
    report = build_report(root, args.date)
    print(markdown(report))
    for trace_id in args.turn:
        print("\n" + call_tree(_traces(root, args.date), trace_id))
    if args.json:
        print("\n" + json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
