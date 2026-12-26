# -*- coding: utf-8 -*-
"""工具健康度（只读 workspace/tool_ledger.jsonl，不建新库）。

口径：
  - 窗口 = 最近 7 天或最近 50 次调用（同工具最近 50 条记录里取 7 天内的）
  - unhealthy：窗口内 calls >= 5 且 (error + empty) / calls > 0.5
  - quarantined：unhealthy 且最近 5 次全败
只用于排序降权（tool_router.select_main_tools / scores.py），不删工具、不改工具可见性。
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Optional

_ROOT = os.environ.get("PROJECT_ROOT") or os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
DEFAULT_LEDGER_PATH = os.path.join(_ROOT, "workspace", "tool_ledger.jsonl")

WINDOW_DAYS = 7
WINDOW_CALLS = 50
MIN_CALLS = 5
BAD_RATE_THRESHOLD = 0.5
LAST_N = 5

STATE_RANK = {"healthy": 0, "unhealthy": 1, "quarantined": 2}

_cache: Dict[str, Any] = {"key": None, "data": None}


def ledger_path() -> str:
    return os.environ.get("HCQ_TOOL_LEDGER_PATH") or DEFAULT_LEDGER_PATH


def reset_cache() -> None:
    _cache["key"] = None
    _cache["data"] = None


def _is_empty(result: Any) -> bool:
    s = ("" if result is None else str(result)).strip()
    return (not s) or s in ("{}", "[]", "null", "None")


def _is_error(rec: dict) -> bool:
    return str(rec.get("status") or "").lower() == "error"


def _is_bad(rec: dict) -> bool:
    return _is_error(rec) or _is_empty(rec.get("result"))


def _parse_ts(value: Any) -> Optional[float]:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        return time.mktime(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return None


def _load_records(path: str) -> List[dict]:
    if not path or not os.path.exists(path):
        return []
    out: List[dict] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if isinstance(rec, dict) and rec.get("tool"):
                    out.append(rec)
    except Exception:
        return []
    return out


def compute_report(records: Optional[List[dict]] = None, now: Optional[float] = None) -> Dict[str, Any]:
    if records is None:
        records = _load_records(ledger_path())
    now = time.time() if now is None else now
    cutoff = now - WINDOW_DAYS * 86400

    grouped: Dict[str, List[dict]] = {}
    for rec in records:
        grouped.setdefault(str(rec.get("tool") or ""), []).append(rec)

    tools: Dict[str, Dict[str, Any]] = {}
    for name, recs in grouped.items():
        if not name:
            continue
        recent: List[dict] = []
        for rec in recs[-WINDOW_CALLS:]:
            ts = _parse_ts(rec.get("ts"))
            if ts is not None and ts < cutoff:
                continue
            recent.append(rec)
        calls = len(recent)
        if calls == 0:
            continue
        bad_flags = [_is_bad(r) for r in recent]
        bad = sum(1 for b in bad_flags if b)
        errors = sum(1 for r in recent if _is_error(r))
        empties = sum(1 for r in recent if (not _is_error(r)) and _is_empty(r.get("result")))
        bad_rate = bad / calls
        state = "healthy"
        if calls >= MIN_CALLS and bad_rate > BAD_RATE_THRESHOLD:
            state = "unhealthy"
            last = bad_flags[-LAST_N:]
            if len(last) == LAST_N and all(last):
                state = "quarantined"
        tools[name] = {
            "state": state,
            "calls": calls,
            "errors": errors,
            "empties": empties,
            "bad": bad,
            "bad_rate": round(bad_rate, 3),
            "last5": ["bad" if b else "ok" for b in bad_flags[-LAST_N:]],
        }

    counts = {"healthy": 0, "unhealthy": 0, "quarantined": 0}
    for t in tools.values():
        counts[t["state"]] = counts.get(t["state"], 0) + 1
    return {
        "window": {"days": WINDOW_DAYS, "calls": WINDOW_CALLS},
        "thresholds": {"min_calls": MIN_CALLS, "bad_rate_gt": BAD_RATE_THRESHOLD, "last_n": LAST_N},
        "counts": counts,
        "tools": tools,
    }


def report(force: bool = False) -> Dict[str, Any]:
    """返回健康度报告（按 ledger 文件 mtime/size 缓存，force=True 强制重算）。"""
    path = ledger_path()
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        key = (path, None, None)
    if not force and _cache.get("key") == key and _cache.get("data") is not None:
        return _cache["data"]
    data = compute_report(_load_records(path))
    _cache["key"] = key
    _cache["data"] = data
    return data


def state(tool: str) -> str:
    info = (report().get("tools") or {}).get(str(tool or ""))
    return str(info.get("state")) if info else "healthy"


def rank(tool: str) -> int:
    """排序降权用：healthy=0, unhealthy=1, quarantined=2。"""
    return STATE_RANK.get(state(tool), 0)


def summary() -> Dict[str, str]:
    """{tool: state} 简表。"""
    return {k: str(v.get("state")) for k, v in (report().get("tools") or {}).items()}