#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Shadow comparison report, grouped by model and session prefix.

Writes a JSON report and prints a compact Markdown table.  Tool comparison is
restricted to samples that actually carry the old chain's code-level receipts.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(os.environ.get("HCQ_ROOT") or os.environ.get("PROJECT_ROOT") or Path(__file__).resolve().parents[1])


def load(path: Path) -> list:
    rows = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    if line.strip():
                        rows.append(json.loads(line))
                except (TypeError, ValueError):
                    continue
    except OSError:
        pass
    return rows


def _pct(n: int, total: int) -> float:
    return round(100.0 * n / total, 2) if total else 0.0


def _number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _avg(values: list):
    nums = [_number(v) for v in values]
    nums = [v for v in nums if v is not None]
    return round(sum(nums) / len(nums), 3) if nums else None


def _old_error(reply) -> bool:
    text = str(reply or "").strip()
    return text.startswith(("API HTTP 错误", "API 错误", "API 返回", "请求超时", "请求异常",
                            "执行异常", "任务超时中断", "所有 Key 不可用", "未知模型", "请求失败"))


def _engine_ok(row: dict) -> bool:
    if "engine_ok" in row:
        return bool(row.get("engine_ok"))
    return not row.get("engine_error") and row.get("engine_reply") is not None


def _tools(row: dict, side: str) -> tuple[set, bool]:
    if side == "old":
        items = row.get("old_tools")
        if not isinstance(items, list):
            return set(), False
        return {str(x.get("tool")) for x in items
                if isinstance(x, dict) and x.get("tool")}, True
    trace = row.get("trace") or row.get("engine_trace") or []
    if not isinstance(trace, list):
        return set(), True
    return {str(x.get("tool")) for x in trace
            if isinstance(x, dict) and x.get("step") == "tool" and x.get("tool")}, True


def _session_prefix(row: dict) -> str:
    session = str(row.get("session_id") or row.get("thread") or "unknown")
    for sep in (":", "|"):
        session = session.split(sep, 1)[0]
    # /api/model_chat 的私有会话形如 private_<route>_dsh_<user>；按路由前缀
    # 聚合，避免每个测试 user 都变成只有一个样本的“假分桶”。
    if session.startswith("private_") and "_dsh_" in session:
        return session.split("_dsh_", 1)[0] + "_dsh"
    if session.startswith("test_sandbox_123_"):
        return "test_sandbox_123"
    return session or "unknown"


def summarize(rows: list, bucket_type: str = "all", bucket: str = "all") -> dict:
    total = len(rows)
    engine_success = sum(1 for r in rows if _engine_ok(r))
    engine_errors = sum(1 for r in rows if bool(r.get("engine_error")) or not _engine_ok(r))
    old_errors = sum(1 for r in rows if _old_error(r.get("old_reply")))
    engine_empty = sum(1 for r in rows if not str(r.get("engine_reply") or "").strip())
    old_empty = sum(1 for r in rows if not str(r.get("old_reply") or "").strip())
    old_only, engine_only = set(), set()
    tool_diffs = 0
    tool_compared = 0
    for row in rows:
        old, comparable = _tools(row, "old")
        if not comparable:
            continue
        engine, _ = _tools(row, "engine")
        tool_compared += 1
        if old != engine:
            tool_diffs += 1
        old_only.update(old - engine)
        engine_only.update(engine - old)
    error_messages = Counter(str(r.get("engine_error"))[:160] for r in rows if r.get("engine_error"))
    engine_rate = _pct(engine_errors, total)
    old_rate = _pct(old_errors, total)
    return {
        "bucket_type": bucket_type, "bucket": bucket, "samples": total,
        "engine_success": engine_success, "engine_success_rate_pct": _pct(engine_success, total),
        "engine_errors": engine_errors, "engine_error_rate_pct": engine_rate,
        "old_errors": old_errors, "old_error_rate_pct": old_rate,
        "error_rate_delta_pp": round(engine_rate - old_rate, 2),
        "error_rate_abs_delta_pp": round(abs(engine_rate - old_rate), 2),
        "old_elapsed_avg_s": _avg([r.get("old_elapsed") for r in rows]),
        "old_elapsed_samples": sum(1 for r in rows if _number(r.get("old_elapsed")) is not None),
        "engine_elapsed_avg_s": _avg([r.get("engine_elapsed") for r in rows]),
        "engine_elapsed_samples": sum(1 for r in rows if _number(r.get("engine_elapsed")) is not None),
        "engine_empty": engine_empty, "engine_empty_rate_pct": _pct(engine_empty, total),
        "old_empty": old_empty, "old_empty_rate_pct": _pct(old_empty, total),
        "tool_comparison_samples": tool_compared,
        "tool_diff_samples": tool_diffs,
        "old_only_tools": sorted(old_only), "engine_only_tools": sorted(engine_only),
        "engine_error_messages": dict(error_messages.most_common(5)),
    }


def build_report(rows: list, source: str = "") -> dict:
    groups = []
    for dimension, key_fn in (("model", lambda r: str(r.get("model") or "unknown")),
                              ("session_prefix", _session_prefix)):
        buckets = defaultdict(list)
        for row in rows:
            buckets[key_fn(row)].append(row)
        for name in sorted(buckets):
            groups.append(summarize(buckets[name], dimension, name))
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": source, "sample_count": len(rows),
        "overall": summarize(rows), "buckets": groups,
        "acceptance": {
            "min_20_samples": len(rows) >= 20,
            "buckets_with_error_delta_below_5pp": [
                "%s:%s" % (b["bucket_type"], b["bucket"]) for b in groups
                if b["samples"] > 0 and b["error_rate_abs_delta_pp"] < 5.0
            ],
        },
    }


def markdown(report: dict) -> str:
    lines = [
        "# HCQ 影子对比报告", "",
        "样本总数：%d；工具差只统计带旧链路账本的样本。" % report["sample_count"], "",
        "| 分桶 | 桶 | 样本 | 引擎成功率 | 旧/引擎错误率 | 差值(pp) | 平均耗时 旧→引擎(s) | 引擎空回复 | 工具差(样本/可比) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for b in report["buckets"]:
        lines.append("| %s | %s | %d | %.2f%% | %.2f%% / %.2f%% | %+.2f | %s → %s | %.2f%% | %d/%d |" % (
            b["bucket_type"], b["bucket"], b["samples"], b["engine_success_rate_pct"],
            b["old_error_rate_pct"], b["engine_error_rate_pct"], b["error_rate_delta_pp"],
            b["old_elapsed_avg_s"] if b["old_elapsed_avg_s"] is not None else "—",
            b["engine_elapsed_avg_s"] if b["engine_elapsed_avg_s"] is not None else "—",
            b["engine_empty_rate_pct"], b["tool_diff_samples"], b["tool_comparison_samples"],
        ))
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="HCQ engine shadow comparison")
    ap.add_argument("--input", default=str(ROOT / "workspace" / "engine" / "shadow.jsonl"))
    ap.add_argument("--output", default=str(ROOT / "workspace" / "engine" / "shadow_report.json"))
    ap.add_argument("--date", default="", help="只统计 YYYY-MM-DD；默认全部")
    ap.add_argument("--require-samples", type=int, default=0)
    ap.add_argument("--json", action="store_true", help="同时在 stdout 输出 JSON")
    args = ap.parse_args()
    source = Path(args.input)
    rows = load(source)
    if args.date:
        rows = [r for r in rows if str(r.get("ts") or "").startswith(args.date)]
    report = build_report(rows, str(source))
    output = Path(args.output) if args.output else None
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(markdown(report))
    if output:
        print("\nJSON：%s" % output)
    if args.json:
        print("\n" + json.dumps(report, ensure_ascii=False, indent=2))
    if len(rows) < args.require_samples:
        print("\n样本不足：%d < %d" % (len(rows), args.require_samples), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
