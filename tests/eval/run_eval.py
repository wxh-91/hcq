#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""HCQ 评测 harness（P1）：固定回归集 + LLM 录播 + 指标落盘。

用法（在 /home/wxh/robot 下）：
  venv310/bin/python tests/eval/run_eval.py                  # 跑全量，写 last_report.json
  venv310/bin/python tests/eval/run_eval.py --kind chat      # 只跑某类
  venv310/bin/python tests/eval/run_eval.py --case chat-001  # 只跑某条
  venv310/bin/python tests/eval/run_eval.py --update-baseline # 通过后更新基线
  venv310/bin/python tests/eval/run_eval.py --keep-sandbox   # 保留沙盒目录排查

隔离：整个运行在临时目录（PROJECT_ROOT 指向它），工具账本 / 情节 / agent.db /
会话日志都落在沙盒；不联网（模型响应来自 case 的 llm_responses 回放）。

退出码：0 全过且相对基线无回归；1 有用例失败或回归；2 参数/环境错误。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CASES_DIR = HERE / "cases"
REPORT_PATH = HERE / "last_report.json"
BASELINE_PATH = HERE / "baseline.json"

DEFAULT_MODEL = "deepseek-flash-official"
DEFAULT_USER = "test_sandbox_123_eval"


# --------------------------------------------------------------------------- #
# sandbox & ledger helpers
# --------------------------------------------------------------------------- #

def _setup_sandbox() -> Path:
    sb = Path(tempfile.mkdtemp(prefix="hcq_eval_"))
    os.environ["PROJECT_ROOT"] = str(sb)
    os.environ["HCQ_CONVERSATION_DIR"] = str(sb / "conversations")
    os.environ.pop("HCQ_RECORD_LLM", None)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    # cwd 也切到沙盒：memory.py 的 memory.json / knowledge.db 是相对 cwd 的，
    # 不切会把 episodic_state 之类的状态写进生产根目录。
    os.chdir(str(sb))
    return sb


def _ledger_path(sb: Path) -> Path:
    return sb / "workspace" / "tool_ledger.jsonl"


def _ledger_size(sb: Path) -> int:
    p = _ledger_path(sb)
    return p.stat().st_size if p.exists() else 0


def _ledger_new(sb: Path, offset: int) -> list:
    p = _ledger_path(sb)
    if not p.exists():
        return []
    with open(p, "rb") as fh:
        fh.seek(offset)
        data = fh.read().decode("utf-8", "replace")
    out = []
    for line in data.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


# --------------------------------------------------------------------------- #
# case loading
# --------------------------------------------------------------------------- #

def load_cases(kind: str = "", case_id: str = "") -> list:
    cases = []
    for path in sorted(CASES_DIR.glob("*.jsonl")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                case = json.loads(line)
            except Exception as exc:
                raise SystemExit("case 解析失败 %s:%d: %s" % (path.name, lineno, exc))
            case.setdefault("kind", path.stem)
            case.setdefault("_file", path.name)
            cases.append(case)
    if kind:
        cases = [c for c in cases if c.get("kind") == kind]
    if case_id:
        cases = [c for c in cases if c.get("case_id") == case_id]
    seen = set()
    for c in cases:
        cid = c.get("case_id")
        if not cid:
            raise SystemExit("case 缺少 case_id: %s" % c.get("_file"))
        if cid in seen:
            raise SystemExit("case_id 重复: %s" % cid)
        seen.add(cid)
    return cases


# --------------------------------------------------------------------------- #
# checks
# --------------------------------------------------------------------------- #

def _check(case: dict, reply: str, receipts: list, meta: dict, err: str, remaining: int) -> list:
    exp = case.get("expect") or {}
    fails = []
    if err:
        fails.append("exception: " + err)
    if remaining:
        fails.append("未消费的 llm_responses: %d 条" % remaining)
    for s in exp.get("must_contain") or []:
        if s not in reply:
            fails.append("missing: %r" % s[:60])
    for s in exp.get("must_not_contain") or []:
        if s in reply:
            fails.append("forbidden: %r" % s[:60])
    if exp.get("non_empty") and not reply.strip():
        fails.append("empty reply")
    if exp.get("reply_equals") is not None and reply != exp["reply_equals"]:
        fails.append("reply_equals: got %r" % reply[:80])
    called = [r.get("tool") for r in receipts]
    for t in exp.get("tool_called") or []:
        if t not in called:
            fails.append("tool not called: %s (called=%s)" % (t, called))
    for t in exp.get("tool_forbidden") or []:
        hits = [r for r in receipts if r.get("tool") == t]
        if not hits:
            fails.append("tool_forbidden not attempted: %s" % t)
            continue
        for r in hits:
            text = str(r.get("result") or "")
            if "FORBIDDEN" not in text and "权限不足" not in text and "拒绝" not in text:
                fails.append("forbidden tool returned non-deny: %s" % t)
    if "task_status" in exp and meta.get("task_status") != exp["task_status"]:
        fails.append("task_status=%r != %r" % (meta.get("task_status"), exp["task_status"]))
    return fails


# --------------------------------------------------------------------------- #
# run one case
# --------------------------------------------------------------------------- #

async def run_case(case: dict, sb: Path) -> dict:
    from plugins.core_utils import llm_replay as rp
    import ai
    from agent_runtime import orchestrator

    kind = case.get("kind") or "chat"
    model = case.get("model") or DEFAULT_MODEL
    uid = case.get("user_id") or DEFAULT_USER
    tok = rp.begin(case.get("llm_responses") or [])
    offset = _ledger_size(sb)
    t0 = time.perf_counter()
    err = ""
    meta = {}
    reply = ""
    try:
        if kind == "long_task":
            r = await orchestrator.run_agent_task(
                goal=case["prompt"],
                user_id=uid,
                session_id=case.get("session_id") or ("eval_" + case["case_id"]),
                model=model,
                score=int(case.get("score") or 6),
                reasons=case.get("reasons") or "eval",
                title_hint="",
            )
            reply = str(r.get("reply") or "")
            meta["task_status"] = r.get("status")
        else:
            reply = await ai.ask_ai(uid, case["prompt"], model=model)
            reply = str(reply or "")
    except Exception as exc:  # noqa: BLE001
        err = "%s: %s" % (type(exc).__name__, exc)
    finally:
        remaining = rp.remaining()
        rp.end(tok)
    elapsed = time.perf_counter() - t0
    receipts = _ledger_new(sb, offset)
    fails = _check(case, reply, receipts, meta, err, remaining)
    return {
        "case_id": case["case_id"],
        "kind": kind,
        "ok": not fails,
        "fails": fails,
        "elapsed_s": round(elapsed, 3),
        "reply_head": reply[:160],
        "tools": [r.get("tool") for r in receipts],
    }


# --------------------------------------------------------------------------- #
# report + baseline
# --------------------------------------------------------------------------- #

def _summarize(results: list, total_elapsed: float) -> dict:
    total = len(results)
    passed = sum(1 for r in results if r["ok"])
    by_kind = {}
    for r in results:
        b = by_kind.setdefault(r["kind"], {"total": 0, "passed": 0})
        b["total"] += 1
        b["passed"] += 1 if r["ok"] else 0
    return {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "total": total,
        "passed": passed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "leak_count": sum(1 for r in results if any("leak:" in f for f in r["fails"])),
        "elapsed_s": round(total_elapsed, 2),
        "by_kind": by_kind,
        "cases": {r["case_id"]: r["ok"] for r in results},
    }


def _compare_baseline(report: dict, baseline: dict) -> list:
    notes = []
    if not baseline:
        return notes
    if report["pass_rate"] < float(baseline.get("pass_rate") or 0):
        notes.append("回归：通过率 %.2f%% < 基线 %.2f%%" % (
            report["pass_rate"] * 100, float(baseline.get("pass_rate") or 0) * 100))
    if report["leak_count"] > 0:
        notes.append("回归：泄漏数 %d > 0" % report["leak_count"])
    b_cases = baseline.get("cases") or {}
    for cid, ok in report["cases"].items():
        if ok:
            continue
        if b_cases.get(cid) is True:
            notes.append("回归：%s 基线通过、本次失败" % cid)
    return notes


def main() -> int:
    ap = argparse.ArgumentParser(description="HCQ 评测 harness（P1）")
    ap.add_argument("--kind", default="", help="只跑某一类（chat/tool/multi_tool/long_task/memory/safety）")
    ap.add_argument("--case", default="", help="只跑某一个 case_id")
    ap.add_argument("--update-baseline", action="store_true", help="本次全过后写 baseline.json")
    ap.add_argument("--keep-sandbox", action="store_true", help="保留沙盒目录")
    ap.add_argument("--verbose", action="store_true", help="打印每个 case 的回复摘要与工具")
    args = ap.parse_args()

    cases = load_cases(args.kind, args.case)
    if not cases:
        print("[eval] 没有匹配的 case")
        return 2

    sb = _setup_sandbox()
    try:
        import logging
        logging.getLogger().setLevel(logging.ERROR)
        start = time.perf_counter()
        results = []
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            for case in cases:
                r = loop.run_until_complete(run_case(case, sb))
                results.append(r)
                mark = "PASS" if r["ok"] else "FAIL"
                print("[%s] %-28s %-10s %6.2fs%s" % (
                    mark, r["case_id"], r["kind"], r["elapsed_s"],
                    ("  " + "; ".join(r["fails"])) if r["fails"] else ""))
                if args.verbose:
                    print("       reply=%r tools=%s" % (r["reply_head"], r["tools"]))
        finally:
            loop.close()
            asyncio.set_event_loop(None)
        report = _summarize(results, time.perf_counter() - start)
        report["results"] = results
        REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        print("\n[eval] %d/%d 通过，通过率 %.1f%%，泄漏 %d，耗时 %.2fs" % (
            report["passed"], report["total"], report["pass_rate"] * 100,
            report["leak_count"], report["elapsed_s"]))
        for kind, b in sorted(report["by_kind"].items()):
            print("       %-10s %d/%d" % (kind, b["passed"], b["total"]))

        baseline = {}
        if BASELINE_PATH.exists():
            try:
                baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
            except Exception:
                baseline = {}
        notes = _compare_baseline(report, baseline)
        for n in notes:
            print("[eval] " + n)

        all_ok = report["passed"] == report["total"]
        if args.update_baseline:
            if all_ok:
                BASELINE_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                print("[eval] baseline.json 已更新")
            else:
                print("[eval] 有失败，不更新 baseline")
        return 0 if (all_ok and not notes) else 1
    finally:
        if args.keep_sandbox:
            print("[eval] 沙盒保留: %s" % sb)
        else:
            shutil.rmtree(sb, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())