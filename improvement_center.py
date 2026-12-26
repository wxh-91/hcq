# -*- coding: utf-8 -*-
"""P8 自我改进闭环：失败轨迹 → 聚类 → 候选补丁 → 离线验证 → 质量反馈报告。

边界（第一版）：
- 只读真实账本 / trace / agent.db 生成失败包，聚类完全确定性，不靠模型猜测；
- 需要模型时，只发送一个簇的最小必要样本（脱敏、截断）与相关工具说明；
- 模型只能产出结构化"候选补丁"（prompt_note / tool_description / policy_config /
  eval_case / code_suggestion），不自动改代码、不自动上线；
- 每条候选补丁都要过离线回归（eval 34 条 + 核心单元测试），并生成质量反馈报告，
  由用户确认后才实施。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

ALLOWED_PATCH_TYPES = (
    "prompt_note", "tool_description", "policy_config", "eval_case", "code_suggestion",
)
AUTO_APPLICABLE_TYPES = ("prompt_note", "tool_description", "policy_config", "eval_case")

# 每类失败的确定性归因提示（不调用模型，先由代码给出最小方向）
DETERMINISTIC_HINTS = {
    ("read_file", "FILE_READ_FAILED"): "read_file 只能读文件；若目标是目录，应改用 list_dir。",
    ("lc_file_extract", "FILE_NOT_FOUND"): "lc_file_extract 只接受 data/users/<当前用户ID>/ 或 data/public_uploads/ 下的受支持文件；先确认文件存在与类型。",
    ("http_request", "TOOL_EXECUTION_FAILED"): "http_request 连接被拒或超时；先确认本地服务是否在监听，再决定是否重试。",
}


from improvement_common import (
    _SENSITIVE_KEYS, _root, improvements_dir, load_jsonl, _clip, sanitize_args, _ERR_CODE_RE, _NESTED_CODE_RE, extract_error_code, extract_stage, _IDENTITY_UNKNOWN_MARKERS, REOPEN_THRESHOLD, REOPEN_WINDOW_DAYS, is_identity_unknown_failure,
)

def collect_failures(root: Optional[Path] = None) -> List[Dict[str, Any]]:
    """从 tool_ledger.jsonl 抽失败收据，补齐 error_code 与失败阶段；身份缺失类 FORBIDDEN 打归档标签。"""
    base = _root(root)
    ledger = load_jsonl(base / "workspace" / "tool_ledger.jsonl")
    out: List[Dict[str, Any]] = []
    for r in ledger:
        if r.get("status") != "error":
            continue
        code = extract_error_code(r.get("result")) or "UNKNOWN"
        item = {
            "ts": r.get("ts") or "",
            "turn_id": r.get("turn_id") or "",
            "session_id": r.get("session_id") or "",
            "tool": r.get("tool") or "",
            "error_code": code,
            "stage": extract_stage(r.get("result")),
            "args": sanitize_args(r.get("args")),
            "result": _clip(r.get("result"), 260),
        }
        if is_identity_unknown_failure(code, r.get("result")):
            item["archive_tag"] = "identity_unknown"
            item["archive_reason"] = "历史身份缺失批次（未识别身份/非可信来源）"
        out.append(item)
    return out


def summarize_tool_stats(root: Optional[Path] = None) -> List[Dict[str, Any]]:
    base = _root(root)
    ledger = load_jsonl(base / "workspace" / "tool_ledger.jsonl")
    stats: Dict[str, Counter] = defaultdict(Counter)
    for r in ledger:
        tool = r.get("tool") or "?"
        stats[tool]["total"] += 1
        if r.get("status") == "error":
            stats[tool]["error"] += 1
        else:
            stats[tool]["success"] += 1
    rows = []
    for tool, c in stats.items():
        total = c["total"]
        rows.append({
            "tool": tool, "total": total, "error": c["error"], "success": c["success"],
            "error_rate": round(100.0 * c["error"] / total, 1) if total else 0.0,
        })
    rows.sort(key=lambda x: (-x["error"], -x["total"]))
    return rows


def summarize_tasks(root: Optional[Path] = None) -> Dict[str, Any]:
    base = _root(root)
    db_path = base / "workspace" / "agent_runtime" / "agent.db"
    summary: Dict[str, Any] = {"available": False, "tasks": {}, "subtasks": {}, "error_types": {}}
    if not db_path.exists():
        return summary
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            summary["available"] = True
            summary["tasks"] = {r[0]: r[1] for r in conn.execute(
                "SELECT status, count(*) FROM tasks GROUP BY status").fetchall()}
            summary["subtasks"] = {r[0]: r[1] for r in conn.execute(
                "SELECT status, count(*) FROM subtasks GROUP BY status").fetchall()}
            summary["error_types"] = {r[0] or "(empty)": r[1] for r in conn.execute(
                "SELECT error_type, count(*) FROM subtasks GROUP BY error_type").fetchall()}
        finally:
            conn.close()
    except Exception:
        summary["available"] = False
    return summary


def _recent_window(now: Optional[float] = None, days: int = REOPEN_WINDOW_DAYS):
    today = _now_ts(now)[:10]
    cutoff = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=max(0, int(days) - 1))).strftime("%Y-%m-%d")
    return cutoff, today


def _build_cluster(tool: str, code: str, items: List[Dict[str, Any]], total: int,
                   extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    key = "%s|%s" % (tool, code)
    cid = "clu-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
    stage_counts = Counter(x.get("stage") or "-" for x in items)
    turns = sorted({x["turn_id"] for x in items if x.get("turn_id")})
    samples = []
    seen = set()
    for x in items:
        sig = json.dumps(x.get("args"), ensure_ascii=False, sort_keys=True)
        if sig in seen:
            continue
        seen.add(sig)
        samples.append({
            "ts": x.get("ts"), "turn_id": x.get("turn_id"),
            "args": x.get("args"), "result": x.get("result"),
        })
        if len(samples) >= 3:
            break
    hint = DETERMINISTIC_HINTS.get((tool, code), "")
    cluster = {
        "cluster_id": cid, "tool": tool, "error_code": code,
        "count": len(items), "share_pct": round(100.0 * len(items) / max(1, total), 1),
        "stage_counts": dict(stage_counts), "turns": turns[:8], "turn_count": len(turns),
        "samples": samples, "hint": hint,
    }
    if extra:
        cluster.update(extra)
    return cluster


def cluster_failures(failures: List[Dict[str, Any]], now: Optional[float] = None) -> List[Dict[str, Any]]:
    """聚合活跃失败簇；identity_unknown 归档项默认剔除，只有近 7 天复现 ≥3 次才重新开簇。"""
    cutoff, today = _recent_window(now)
    groups: Dict[tuple, List[Dict[str, Any]]] = defaultdict(list)
    for f in failures:
        groups[(f["tool"], f["error_code"])].append(f)

    active_specs = []
    for (tool, code), items in groups.items():
        archived = [x for x in items if x.get("archive_tag") == "identity_unknown"]
        active = [x for x in items if x.get("archive_tag") != "identity_unknown"]
        recent_archived = [
            x for x in archived
            if cutoff <= str(x.get("ts") or "")[:10] <= today
        ]
        reopened = bool(archived) and len(recent_archived) >= REOPEN_THRESHOLD
        if reopened:
            build = active + archived
            active_specs.append((tool, code, build, {
                "reopened": True,
                "archive_tag": "identity_unknown",
                "recent_7d_count": len(recent_archived),
                "archived_total": len(archived),
            }))
        elif active:
            active_specs.append((tool, code, active, {}))
    total = max(1, sum(len(spec[2]) for spec in active_specs))
    clusters = [_build_cluster(t, c, items, total, extra) for t, c, items, extra in active_specs]
    clusters.sort(key=lambda c: (-c["count"], c["tool"], c["error_code"]))
    return clusters


def archived_clusters(failures: List[Dict[str, Any]], now: Optional[float] = None) -> List[Dict[str, Any]]:
    """单列已归档（identity_unknown）的失败簇，不参与活跃簇排序；近 7 天 ≥3 次会标记 reopened。"""
    cutoff, today = _recent_window(now)
    groups: Dict[tuple, List[Dict[str, Any]]] = defaultdict(list)
    for f in failures:
        if f.get("archive_tag") == "identity_unknown":
            groups[(f["tool"], f["error_code"])].append(f)
    out: List[Dict[str, Any]] = []
    total = max(1, sum(len(v) for v in groups.values()))
    for (tool, code), items in groups.items():
        dates = Counter(str(x.get("ts") or "")[:10] for x in items if x.get("ts"))
        recent = sum(1 for x in items if cutoff <= str(x.get("ts") or "")[:10] <= today)
        c = _build_cluster(tool, code, items, total, {
            "archive_tag": "identity_unknown",
            "archive_reason": "历史身份缺失批次（未识别身份/非可信来源）",
            "status": "reopened" if recent >= REOPEN_THRESHOLD else "archived",
            "recent_7d_count": recent,
            "reopen_threshold": REOPEN_THRESHOLD,
            "reopen_rule": "近 %d 天同簇 ≥%d 次才重新开簇" % (REOPEN_WINDOW_DAYS, REOPEN_THRESHOLD),
        })
        c["dates"] = dict(sorted(dates.items()))
        out.append(c)
    out.sort(key=lambda c: (-c["count"], c["tool"], c["error_code"]))
    return out


def identity_monitor(root: Optional[Path] = None, days: int = 30,
                     now: Optional[float] = None) -> Dict[str, Any]:
    """身份监控：按天统计 FORBIDDEN 数、身份缺失数与身份缺失率，并给出近 7 天复现门槛判断。"""
    base = _root(root)
    ledger = load_jsonl(base / "workspace" / "tool_ledger.jsonl")
    today = _now_ts(now)[:10]
    days = max(1, int(days))
    start_dt = datetime.strptime(today, "%Y-%m-%d") - timedelta(days=days - 1)
    by_date: Dict[str, Dict[str, int]] = {}
    for i in range(days):
        d = (start_dt + timedelta(days=i)).strftime("%Y-%m-%d")
        by_date[d] = {"total_calls": 0, "forbidden_count": 0, "identity_missing_count": 0}
    for r in ledger:
        d = str(r.get("ts") or "")[:10]
        if d not in by_date:
            continue
        rec = by_date[d]
        rec["total_calls"] += 1
        if r.get("status") == "error":
            code = extract_error_code(r.get("result"))
            if code == "FORBIDDEN":
                rec["forbidden_count"] += 1
                if is_identity_unknown_failure(code, r.get("result")):
                    rec["identity_missing_count"] += 1
    rows = []
    for d in sorted(by_date):
        rec = by_date[d]
        total = rec["total_calls"]
        rows.append({
            "date": d,
            "total_calls": total,
            "forbidden_count": rec["forbidden_count"],
            "identity_missing_count": rec["identity_missing_count"],
            "identity_missing_rate_pct": round(100.0 * rec["identity_missing_count"] / total, 2) if total else 0.0,
        })
    rcut, _ = _recent_window(now)
    recent_rows = [r for r in rows if r["date"] >= rcut]
    recent_missing = sum(r["identity_missing_count"] for r in recent_rows)
    recent_forbidden = sum(r["forbidden_count"] for r in recent_rows)
    return {
        "generated_at": _now_ts(now),
        "days": days,
        "rows": rows,
        "recent_7d": {
            "identity_missing_count": recent_missing,
            "forbidden_count": recent_forbidden,
            "reopen_threshold": REOPEN_THRESHOLD,
            "should_reopen": recent_missing >= REOPEN_THRESHOLD,
        },
        "definitions": {
            "forbidden_count": "当日 error_code=FORBIDDEN 的工具失败次数",
            "identity_missing_rate": "当日身份缺失导致的 FORBIDDEN 数 / 当日工具调用总数",
            "reopen_rule": "近 %d 天身份缺失 ≥%d 次才重新开簇，否则保持归档" % (
                REOPEN_WINDOW_DAYS, REOPEN_THRESHOLD),
        },
    }


def render_identity_monitor_markdown(monitor: Dict[str, Any]) -> str:
    r7 = monitor.get("recent_7d") or {}
    lines = [
        "# 身份监控报告（按天）",
        "",
        "- 生成时间：%s；统计窗口：最近 %s 天" % (monitor.get("generated_at"), monitor.get("days")),
        "- 最近 7 天：FORBIDDEN %s 次，身份缺失 %s 次；复现门槛 7 天内 ≥%s 次：%s" % (
            r7.get("forbidden_count"), r7.get("identity_missing_count"),
            r7.get("reopen_threshold"),
            "已达到，重新开簇" if r7.get("should_reopen") else "未达到，保持归档"),
        "- 口径：%s" % ((monitor.get("definitions") or {}).get("reopen_rule") or ""),
        "",
        "| 日期 | 工具调用 | FORBIDDEN 数 | 身份缺失数 | 身份缺失率 |",
        "|---|---|---|---|---|",
    ]
    for r in monitor.get("rows") or []:
        lines.append("| %s | %s | %s | %s | %s%% |" % (
            r["date"], r["total_calls"], r["forbidden_count"],
            r["identity_missing_count"], r["identity_missing_rate_pct"]))
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 模型调用（仅用 models.yaml 中的模型，不暴露密钥；兼容旧 models.json）
# --------------------------------------------------------------------------- #

def load_model_entry(model_name: str = "", root: Optional[Path] = None) -> Dict[str, Any]:
    """按 models.yaml 加载模型条目；model_name 为空时使用当前 default_model。"""
    from models_store import load_models_doc, resolve_model_in_doc
    base = _root(root)
    target = None
    for candidate in (base / "models.yaml", base / "models.yml", base / "models.json"):
        if candidate.is_file():
            target = candidate
            break
    if target is None:
        raise KeyError("找不到模型配置文件（models.yaml / models.json）: %s" % base)
    doc = load_models_doc(target)
    name = str(model_name or "").strip() or str(doc.get("default_model") or "")
    canonical = resolve_model_in_doc(doc, name)
    if not canonical:
        raise KeyError("models.yaml 中找不到模型: %s" % model_name)
    cfg = dict((doc.get("models") or {})[canonical])
    cfg["_name"] = canonical
    return cfg


def _api_key(cfg: Dict[str, Any]) -> str:
    keys = cfg.get("api_keys") or []
    if isinstance(keys, str):
        return keys
    if isinstance(keys, list) and keys:
        return str(keys[0])
    return os.environ.get("DEEPSEEK_API_KEY", "")


def call_model(model_name: str, messages: List[Dict[str, str]], root: Optional[Path] = None,
               timeout: Optional[int] = None, max_tokens: int = 1000) -> Dict[str, Any]:
    """调用 models.yaml 里的模型（空 model_name 走当前默认）；返回 content / usage / model，不打印密钥。"""
    try:
        import requests
    except Exception as exc:  # pragma: no cover
        return {"ok": False, "error": "requests 不可用: %s" % exc, "content": "", "usage": {}}
    try:
        cfg = load_model_entry(model_name, root)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "content": "", "usage": {}}
    base_url = str(cfg.get("base_url") or "").rstrip("/")
    upstream = cfg.get("model") or cfg["_name"]
    key = _api_key(cfg)
    if not base_url or not key:
        return {"ok": False, "error": "模型配置缺少 base_url 或 key", "content": "", "usage": {}}
    payload = {
        "model": upstream, "messages": messages, "temperature": 0.2,
        "max_tokens": max_tokens, "stream": False,
    }
    try:
        resp = requests.post(
            base_url + "/chat/completions", json=payload,
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            timeout=timeout or int(cfg.get("timeout") or 120),
        )
    except Exception as exc:
        return {"ok": False, "error": "请求异常: %s" % str(exc)[:200], "content": "", "usage": {}}
    if resp.status_code >= 400:
        return {"ok": False, "error": "HTTP %s: %s" % (resp.status_code, resp.text[:200]),
                "content": "", "usage": {}}
    try:
        data = resp.json()
        content = (((data.get("choices") or [{}])[0].get("message") or {}).get("content")) or ""
        return {"ok": True, "content": content, "usage": data.get("usage") or {},
                "model": cfg["_name"], "upstream_model": upstream, "error": ""}
    except Exception as exc:
        return {"ok": False, "error": "响应解析失败: %s" % str(exc)[:200], "content": "", "usage": {}}


# --------------------------------------------------------------------------- #
# 诊断请求与候选补丁
# --------------------------------------------------------------------------- #

def tool_description(tool_name: str, root: Optional[Path] = None) -> str:
    db_path = _root(root) / "tool_center" / "tool_center.db"
    if not db_path.exists():
        return ""
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT description FROM tools WHERE name=?", (tool_name,)).fetchone()
            return str(row["description"])[:400] if row else ""
        finally:
            conn.close()
    except Exception:
        return ""


SYSTEM_PROMPT = (
    "你是 HCQ 项目的改进分析助手。HCQ 是一个单用户本地 AI Agent：模型负责决策，工具负责执行。\n"
    "你会收到一组来自真实执行账本的失败记录（已脱敏截断），请给出最小、可验证的候选改进。\n"
    "只输出一个严格 JSON 对象，不要 markdown 代码块，不要额外文字。"
)


def build_diagnosis_request(cluster: Dict[str, Any], root: Optional[Path] = None) -> List[Dict[str, str]]:
    desc = tool_description(cluster.get("tool", ""), root)
    lines = [
        "[失败簇]",
        "tool: %s" % cluster.get("tool"),
        "error_code: %s" % cluster.get("error_code"),
        "出现次数: %s（占全部失败 %s%%）" % (cluster.get("count"), cluster.get("share_pct")),
        "失败阶段分布: %s" % json.dumps(cluster.get("stage_counts") or {}, ensure_ascii=False),
        "涉及轮次数: %s" % cluster.get("turn_count"),
        "轮次样例: %s" % ", ".join((cluster.get("turns") or [])[:5]),
    ]
    if desc:
        lines += ["", "[该工具当前说明]", desc]
    if cluster.get("hint"):
        lines += ["", "[代码侧确定性提示]", cluster["hint"]]
    lines += ["", "[典型样例（已脱敏截断）]"]
    for i, s in enumerate(cluster.get("samples") or [], 1):
        lines.append("%d) args=%s" % (i, json.dumps(s.get("args"), ensure_ascii=False)))
        lines.append("   result=%s" % (s.get("result") or ""))
    lines += [
        "",
        "[允许的 patch_type]",
        "prompt_note: 给提示词追加一段澄清/约束（需要人工确认后由人实施）",
        "tool_description: 修正工具说明文字",
        "policy_config: 调整 config/autonomy.json 的 overrides 等配置",
        "eval_case: 新增一条离线评测用例描述（把这次失败变成回归样本）",
        "code_suggestion: 只给代码修改建议（needs_code_change=true 时使用）",
        "",
        "请只输出 JSON，字段必须包含：",
        '{"diagnosis":"一句话根因","patch_type":"上面五种之一","target":"要改的位置",'
        '"change":"具体改动内容（最小必要）","expected_effect":"预期效果","risk":"风险/副作用",'
        '"needs_code_change":false}',
    ]
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


def _strip_fence(text: str) -> str:
    t = str(text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", t)
        t = re.sub(r"\s*```\s*$", "", t)
    return t.strip()


def parse_candidate(content: str) -> Optional[Dict[str, Any]]:
    text = _strip_fence(content)
    obj = None
    try:
        obj = json.loads(text)
    except Exception:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            try:
                obj = json.loads(text[start:end + 1])
            except Exception:
                obj = None
    if not isinstance(obj, dict):
        return None
    required = ("diagnosis", "patch_type", "target", "change", "expected_effect", "risk")
    missing = [k for k in required if not str(obj.get(k) or "").strip()]
    if missing:
        return None
    patch_type = str(obj.get("patch_type") or "").strip()
    if patch_type not in ALLOWED_PATCH_TYPES:
        obj["patch_type_raw"] = patch_type
        patch_type = "code_suggestion"
    needs_code = bool(obj.get("needs_code_change")) or patch_type == "code_suggestion"
    candidate = {
        "diagnosis": _clip(obj.get("diagnosis"), 400),
        "patch_type": patch_type,
        "target": _clip(obj.get("target"), 200),
        "change": _clip(obj.get("change"), 1200),
        "expected_effect": _clip(obj.get("expected_effect"), 400),
        "risk": _clip(obj.get("risk"), 400),
        "needs_code_change": needs_code,
        "auto_applicable": (patch_type in AUTO_APPLICABLE_TYPES) and not needs_code,
        "status": "pending_approval",
    }
    if obj.get("patch_type_raw"):
        candidate["patch_type_raw"] = obj["patch_type_raw"]
    return candidate


# --------------------------------------------------------------------------- #
# 离线验证
# --------------------------------------------------------------------------- #

def run_regression(root: Optional[Path] = None) -> Dict[str, Any]:
    """运行固定回归：eval 34 条录播 + 核心单元测试。返回 before/after 对比所需的当前结果。"""
    base = _root(root)
    eval_script = base / "tests" / "eval" / "run_eval.py"
    result: Dict[str, Any] = {"ok": False, "checks": [], "eval": {}}
    if not eval_script.exists():
        result["error"] = "找不到 tests/eval/run_eval.py"
        return result
    checks = [
        ("eval_replay", [sys.executable, str(eval_script)]),
        ("guard_unit_tests", [sys.executable, "-m", "unittest",
                              "tests.test_butler_policy", "tests.test_p5_file_snapshot"]),
    ]
    all_ok = True
    for name, cmd in checks:
        try:
            proc = subprocess.run(cmd, cwd=str(base), capture_output=True, text=True, timeout=240)
            tail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip().splitlines()[-3:]
            item = {"name": name, "returncode": proc.returncode, "tail": " | ".join(tail)[-300:]}
            if proc.returncode != 0:
                all_ok = False
            result["checks"].append(item)
        except Exception as exc:
            all_ok = False
            result["checks"].append({"name": name, "returncode": -1, "tail": str(exc)[:200]})
    report_path = base / "tests" / "eval" / "last_report.json"
    try:
        rep = json.loads(report_path.read_text(encoding="utf-8"))
        result["eval"] = {
            "total": rep.get("total"), "passed": rep.get("passed"),
            "pass_rate": rep.get("pass_rate"), "leak_count": rep.get("leak_count"),
            "elapsed_s": rep.get("elapsed_s"),
        }
        if not (rep.get("pass_rate") == 1.0 and int(rep.get("leak_count") or 0) == 0):
            all_ok = False
    except Exception as exc:
        result["eval"] = {"error": str(exc)[:200]}
        all_ok = False
    result["ok"] = all_ok
    return result


# --------------------------------------------------------------------------- #
# 单轮闭环
# --------------------------------------------------------------------------- #

def _new_cycle_id() -> str:
    return "imp-%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:4])


def _render_cycle_report(cycle: Dict[str, Any]) -> str:
    c = cycle.get("cluster") or {}
    cand = cycle.get("candidate") or {}
    val = cycle.get("validation") or {}
    ev = val.get("eval") or {}
    usage = (cycle.get("model_response") or {}).get("usage") or {}
    lines = [
        "# P8 自我改进候选报告 %s" % cycle.get("cycle_id"),
        "",
        "- 时间：%s" % cycle.get("ts"),
        "- 模型：%s（输入 %s tokens / 输出 %s tokens）" % (
            cycle.get("model") or "-", usage.get("prompt_tokens", "-"),
            usage.get("completion_tokens", "-")),
        "- 状态：%s" % cycle.get("status"),
        "",
        "## 失败簇",
        "- 工具：`%s`，错误码：`%s`，出现 %s 次（占失败 %s%%，涉及 %s 轮）" % (
            c.get("tool"), c.get("error_code"), c.get("count"), c.get("share_pct"),
            c.get("turn_count")),
        "- 确定性提示：%s" % (c.get("hint") or "无"),
        "",
        "## 模型给出的候选补丁",
        "- 根因判断：%s" % cand.get("diagnosis"),
        "- 类型：`%s`，目标：`%s`" % (cand.get("patch_type"), cand.get("target")),
        "- 具体改动：%s" % cand.get("change"),
        "- 预期效果：%s" % cand.get("expected_effect"),
        "- 风险：%s" % cand.get("risk"),
        "- 是否需改代码：%s；可自动应用：%s" % (
            cand.get("needs_code_change"), cand.get("auto_applicable")),
        "",
        "## 离线验证",
        "- 结果：%s" % ("通过（无回归）" if val.get("ok") else "未通过"),
        "- eval 回放：%s/%s（pass_rate=%s，leak=%s，耗时 %ss）" % (
            ev.get("passed"), ev.get("total"), ev.get("pass_rate"),
            ev.get("leak_count"), ev.get("elapsed_s")),
    ]
    for chk in val.get("checks") or []:
        lines.append("- %s：returncode=%s | %s" % (chk.get("name"), chk.get("returncode"), chk.get("tail")))
    lines += [
        "",
        "## 下一步",
        "候选补丁等待用户确认；批准后才实施，并在后续真实使用中观察同簇失败是否下降。",
        "",
    ]
    return "\n".join(lines)


def save_cycle(cycle: Dict[str, Any], root: Optional[Path] = None) -> Path:
    base = _root(root)
    out_dir = improvements_dir(base) / cycle["cycle_id"]
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "cluster.json").write_text(json.dumps(cycle.get("cluster"), ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "request.json").write_text(json.dumps(cycle.get("request"), ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "response.json").write_text(json.dumps(cycle.get("model_response"), ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "candidate.json").write_text(json.dumps(cycle.get("candidate"), ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "validation.json").write_text(json.dumps(cycle.get("validation"), ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "report.md").write_text(_render_cycle_report(cycle), encoding="utf-8")
    index = improvements_dir(base) / "index.jsonl"
    with open(index, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "cycle_id": cycle["cycle_id"], "ts": cycle.get("ts"),
            "model": cycle.get("model"), "status": cycle.get("status"),
            "cluster_id": (cycle.get("cluster") or {}).get("cluster_id"),
            "tool": (cycle.get("cluster") or {}).get("tool"),
            "error_code": (cycle.get("cluster") or {}).get("error_code"),
            "patch_type": (cycle.get("candidate") or {}).get("patch_type"),
            "validation_ok": (cycle.get("validation") or {}).get("ok"),
            "usage": ((cycle.get("model_response") or {}).get("usage") or {}),
        }, ensure_ascii=False) + "\n")
    return out_dir


def run_cycle(root: Optional[Path] = None, cluster_id: str = "", cluster_index: int = 0,
              model: Optional[str] = None,
              call_fn: Optional[Callable[[str, List[Dict[str, str]]], Dict[str, Any]]] = None,
              validate_fn: Optional[Callable[[], Dict[str, Any]]] = None) -> Dict[str, Any]:
    """跑一轮：选簇 → 组装最小请求 → 调模型 → 解析候选 → 离线验证 → 落盘。

    model 为空时实时读取 models.yaml 的 default_model（不写死模型名）。
    """
    base = _root(root)
    if not model:
        if call_fn is not None:
            # 注入测试/自定义模型调用时不依赖 models.yaml（临时目录里通常没有配置文件）
            model = "injected"
        else:
            model = load_model_entry("", base)["_name"]
    failures = collect_failures(base)
    clusters = cluster_failures(failures)
    cluster = None
    if cluster_id:
        cluster = next((c for c in clusters if c["cluster_id"] == cluster_id), None)
    elif clusters:
        cluster_index = max(0, min(int(cluster_index), len(clusters) - 1))
        cluster = clusters[cluster_index]
    if cluster is None:
        return {"ok": False, "error": "没有可用的失败簇（需要 tool_ledger 中有 error 收据）"}

    request = build_diagnosis_request(cluster, base)
    if call_fn is not None:
        model_response = call_fn(model, request)
    else:
        model_response = call_model(model, request, root=base)
    if not model_response.get("ok"):
        return {"ok": False, "error": model_response.get("error") or "模型调用失败",
                "cluster": cluster, "model": model, "model_response": model_response}

    candidate = parse_candidate(model_response.get("content") or "")
    if candidate is None:
        return {"ok": False, "error": "模型返回无法解析为候选补丁 JSON",
                "cluster": cluster, "model": model, "model_response": model_response}

    validation = validate_fn() if validate_fn is not None else run_regression(base)
    cycle = {
        "ok": True,
        "cycle_id": _new_cycle_id(),
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "model": model,
        "cluster": cluster,
        "request": request,
        "model_response": model_response,
        "candidate": candidate,
        "validation": validation,
        "status": "pending_approval" if validation.get("ok") else "validation_failed",
    }
    cycle["report_dir"] = str(save_cycle(cycle, base))
    return cycle


# --------------------------------------------------------------------------- #
# 候选补丁实施与回滚（用户批准后；只支持 tool_description，可回滚）
# --------------------------------------------------------------------------- #

def _tool_row(name: str, root: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    db_path = _root(root) / "tool_center" / "tool_center.db"
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM tools WHERE name=?", (name,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()
    except Exception:
        return None


def _tool_columns(root: Optional[Path] = None) -> List[str]:
    db_path = _root(root) / "tool_center" / "tool_center.db"
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
        try:
            return [r[1] for r in conn.execute("PRAGMA table_info(tools)").fetchall()]
        finally:
            conn.close()
    except Exception:
        return []


def _compose_description(old: str, change: str) -> str:
    note = re.sub(r"^在说明中(明确|补充|增加|加入|说明)[：:]\s*", "", str(change or "").strip()).strip()
    if not note:
        return old
    old = str(old or "").strip()
    if not old:
        return note
    sep = "" if old.endswith(("。", "；", "）", ")", ".")) else "；"
    return old + sep + "注意：" + note


def reload_toolhost(timeout: float = 5.0) -> bool:
    """通知工具宿主重读 tool_center.db（POST /reload）；旧版宿主不支持时返回 False。"""
    try:
        import urllib.request
        base = os.environ.get("ENGINE_TOOL_HOST") or "http://127.0.0.1:8090"
        req = urllib.request.Request(base.rstrip("/") + "/reload", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _set_index_status(base: Path, cycle_id: str, status: str,
                      extra: Optional[Dict[str, Any]] = None) -> None:
    index = improvements_dir(base) / "index.jsonl"
    rows = load_jsonl(index)
    changed = False
    for r in rows:
        if r.get("cycle_id") == cycle_id:
            r["status"] = status
            if extra:
                r.update(extra)
            changed = True
    if changed:
        with open(index, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _append_report(out_dir: Path, lines: List[str]) -> None:
    report = out_dir / "report.md"
    try:
        with open(report, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        pass


def _restore_from_backup(base: Path, tool: str, row: Dict[str, Any], cols: List[str]) -> bool:
    updates: Dict[str, Any] = {"description": row.get("description") or ""}
    if "schema_json" in cols and "schema_json" in row:
        updates["schema_json"] = row.get("schema_json") or ""
    if "updated_at" in cols and "updated_at" in row:
        updates["updated_at"] = row.get("updated_at") or ""
    try:
        conn = sqlite3.connect(str(base / "tool_center" / "tool_center.db"))
        try:
            sets = ", ".join("%s=?" % k for k in updates)
            conn.execute("UPDATE tools SET %s WHERE name=?" % sets, list(updates.values()) + [tool])
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# P3 验证口径：实施前就绑定观察指标、观察窗口、回滚阈值；到期出报告
# --------------------------------------------------------------------------- #

OBSERVATION_DEFAULTS = {
    "metric_key": "same_cluster_failure_rate",
    "metric_name": "同簇失败率",
    "metric_formula": "同簇失败数 / 该工具调用数",
    "window_days": 7,
    "min_calls": 20,
    "worse_pct": 10.0,
    "traffic_drift_pp": 5.0,
}


def _add_days(date_str: str, days: int) -> str:
    try:
        base = datetime.strptime(str(date_str)[:10], "%Y-%m-%d")
    except Exception:
        base = datetime.now()
    return (base + timedelta(days=int(days))).strftime("%Y-%m-%d")


def _now_ts(now: Optional[float] = None) -> str:
    if now is None:
        return time.strftime("%Y-%m-%dT%H:%M:%S")
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(float(now)))


def observation_snapshot(ledger: List[Dict[str, Any]], tool: str, error_code: str,
                         since_ts: str = "", until_ts: str = "", before_ts: str = "") -> Dict[str, Any]:
    """统计某个时间范围内的：该工具调用数、同簇失败数、同簇失败率、该工具调用占比。"""
    calls = fails = total = 0
    tool = str(tool or "")
    error_code = str(error_code or "")
    for r in ledger:
        ts = str(r.get("ts") or "")
        if since_ts and ts < since_ts:
            continue
        if until_ts and ts > until_ts:
            continue
        if before_ts and ts >= before_ts:
            continue
        total += 1
        if str(r.get("tool") or "") == tool:
            calls += 1
            if r.get("status") == "error" and extract_error_code(r.get("result")) == error_code:
                fails += 1
    rate = (fails / calls) if calls else 0.0
    return {
        "tool_calls": calls,
        "cluster_failures": fails,
        "failure_rate": rate,
        "failure_rate_pct": round(100.0 * rate, 2) if calls else None,
        "tool_share_pct": round(100.0 * calls / total, 2) if total else None,
        "ledger_rows": total,
    }


def _write_observation(base: Path, cycle_id: str, tool: str, error_code: str,
                       cluster_id: str, applied_at: str,
                       window_days: Optional[int] = None,
                       min_calls: Optional[int] = None,
                       worse_pct: Optional[float] = None) -> Dict[str, Any]:
    cfg = dict(OBSERVATION_DEFAULTS)
    if window_days is not None:
        cfg["window_days"] = int(window_days)
    if min_calls is not None:
        cfg["min_calls"] = int(min_calls)
    if worse_pct is not None:
        cfg["worse_pct"] = float(worse_pct)
    ledger = load_jsonl(base / "workspace" / "tool_ledger.jsonl")
    baseline = observation_snapshot(ledger, tool, error_code, before_ts=applied_at)
    due_at = _add_days(applied_at[:10], cfg["window_days"])
    obs = {
        "cycle_id": cycle_id,
        "tool": tool,
        "error_code": error_code,
        "cluster_id": cluster_id,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "applied_at": applied_at,
        "metric": {
            "key": cfg["metric_key"],
            "name": cfg["metric_name"],
            "formula": cfg["metric_formula"],
        },
        "window": {
            "days": cfg["window_days"],
            "due_at": due_at,
            "min_tool_calls": cfg["min_calls"],
        },
        "rollback": {
            "worse_pct": cfg["worse_pct"],
            "condition": "观察期同簇失败率 > 基线失败率 × (1 + %s%%) 且 该工具调用数 ≥ %s 时建议 --rollback"
                         % (cfg["worse_pct"], cfg["min_calls"]),
        },
        "traffic_drift_threshold_pp": cfg["traffic_drift_pp"],
        "baseline": baseline,
        "status": "observing",
        "note": "口径：线上账本指标；A/B 探测只做冒烟测试，不替代线上指标。",
    }
    out_dir = improvements_dir(base) / cycle_id
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "observation.json").write_text(
        json.dumps(obs, ensure_ascii=False, indent=2), encoding="utf-8")
    return obs


def ensure_observation_for_cycle(base: Path, cycle_id: str) -> Optional[Dict[str, Any]]:
    """为已应用但还没有 observation.json 的轮次补建观察项（默认口径）。"""
    out_dir = improvements_dir(base) / cycle_id
    obs_path = out_dir / "observation.json"
    if obs_path.exists():
        try:
            return json.loads(obs_path.read_text(encoding="utf-8"))
        except Exception:
            return None
    applied_path = out_dir / "applied.json"
    if not applied_path.exists():
        return None
    try:
        applied = json.loads(applied_path.read_text(encoding="utf-8"))
        cluster = json.loads((out_dir / "cluster.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    return _write_observation(
        base, cycle_id, str(cluster.get("tool") or applied.get("tool") or ""),
        str(cluster.get("error_code") or ""), str(cluster.get("cluster_id") or ""),
        str(applied.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%S")),
    )


def render_observation_markdown(obs: Dict[str, Any]) -> str:
    r = obs.get("result") or {}
    b = obs.get("baseline") or {}
    after = r.get("after") or {}
    w = obs.get("window") or {}
    rb = obs.get("rollback") or {}
    metric = obs.get("metric") or {}

    def _pct(val):
        return "-" if val is None else ("%s%%" % val)

    lines = [
        "# P3 观察报告 %s" % obs.get("cycle_id"),
        "",
        "- 工具：`%s`；错误码：`%s`；簇：`%s`" % (
            obs.get("tool"), obs.get("error_code"), obs.get("cluster_id")),
        "- 实施时间：%s；观察窗口：%s 天；到期日：%s；状态：%s" % (
            obs.get("applied_at"), w.get("days"), w.get("due_at"), obs.get("status")),
        "- 指标：%s（%s = %s）" % (
            metric.get("name"), metric.get("formula"), metric.get("name")),
        "- 基线（实施前）：同簇失败 %s / 工具调用 %s = %s；工具调用占比 %s" % (
            b.get("cluster_failures"), b.get("tool_calls"),
            _pct(b.get("failure_rate_pct")), _pct(b.get("tool_share_pct"))),
    ]
    if r:
        lines.append("- 实施后（观察期）：同簇失败 %s / 工具调用 %s = %s；工具调用占比 %s%s" % (
            after.get("cluster_failures"), after.get("tool_calls"),
            _pct(after.get("failure_rate_pct")), _pct(after.get("tool_share_pct")),
            "（样本达标）" if r.get("sample_sufficient") else "（样本不足）"))
        lines += [
            "- 流量结构：%s" % r.get("traffic_note", "-"),
            "- 判定：%s" % r.get("verdict_text", "-"),
            "- 归因（说明生效 vs 流量漂移）：%s" % r.get("attribution", "-"),
        ]
        if r.get("rollback_hint"):
            lines.append("- 建议回滚命令：`%s`" % r["rollback_hint"])
    else:
        lines.append("- 实施后：观察期未结束，等待到期评估")
    lines += [
        "- 回滚阈值：%s" % rb.get("condition", "-"),
        "- 补充口径：A/B 探测只做冒烟测试，不替代线上指标。",
        "",
    ]
    return "\n".join(lines)


def evaluate_observation(base: Path, cycle_id: str, now: Optional[float] = None,
                         force: bool = False) -> Dict[str, Any]:
    """评估一个观察项（到期才评估；force=True 可提前评估）。"""
    out_dir = improvements_dir(base) / cycle_id
    obs_path = out_dir / "observation.json"
    obs = ensure_observation_for_cycle(base, cycle_id) if not obs_path.exists() else None
    if obs is None:
        try:
            obs = json.loads(obs_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "error": "观察项读取失败: %s" % exc, "cycle_id": cycle_id}
    if not obs:
        return {"ok": False, "error": "找不到观察项: %s" % cycle_id, "cycle_id": cycle_id}
    if obs.get("status") != "observing" and not force:
        return {"ok": True, "due": False, "evaluated": False,
                "reason": "已评估（%s）" % obs.get("status"), "cycle_id": cycle_id}
    now_ts = _now_ts(now)
    today = now_ts[:10]
    due_at = str((obs.get("window") or {}).get("due_at") or "")
    if not force and due_at and today < due_at:
        return {"ok": True, "due": False, "evaluated": False, "due_at": due_at,
                "cycle_id": cycle_id, "reason": "未到期"}

    ledger = load_jsonl(base / "workspace" / "tool_ledger.jsonl")
    tool = str(obs.get("tool") or "")
    error_code = str(obs.get("error_code") or "")
    after = observation_snapshot(ledger, tool, error_code,
                                 since_ts=str(obs.get("applied_at") or ""),
                                 until_ts=now_ts)
    b = obs.get("baseline") or {}
    w = obs.get("window") or {}
    rb = obs.get("rollback") or {}
    min_calls = int(w.get("min_tool_calls") or OBSERVATION_DEFAULTS["min_calls"])
    worse_pct = float(rb.get("worse_pct") or OBSERVATION_DEFAULTS["worse_pct"])
    drift_pp = float(obs.get("traffic_drift_threshold_pp") or OBSERVATION_DEFAULTS["traffic_drift_pp"])

    base_rate = float(b.get("failure_rate") or 0.0)
    obs_rate = float(after.get("failure_rate") or 0.0)
    threshold = base_rate * (1.0 + worse_pct / 100.0)
    sample_ok = int(after.get("tool_calls") or 0) >= min_calls

    share_b = b.get("tool_share_pct")
    share_a = after.get("tool_share_pct")
    if share_b is not None and share_a is not None:
        share_delta = round(float(share_a) - float(share_b), 2)
        traffic_drift = abs(share_delta) >= drift_pp
        traffic_note = "工具调用占比 %s%% → %s%%（变化 %+.2fpp，阈值 %.0fpp）：%s" % (
            share_b, share_a, share_delta, drift_pp,
            "存在流量结构漂移" if traffic_drift else "流量结构稳定")
    else:
        share_delta = None
        traffic_drift = False
        traffic_note = "观察期流量不足，无法判断流量结构是否漂移"

    if not sample_ok:
        verdict = "insufficient_sample"
        verdict_text = "样本不足：观察期该工具调用 %s 次 < 最小样本 %s 次，暂不判定，继续观察（同簇失败率 %s%% → %s%%）" % (
            after.get("tool_calls"), min_calls,
            b.get("failure_rate_pct"), after.get("failure_rate_pct"))
    elif obs_rate > threshold + 1e-9:
        verdict = "worse_recommend_rollback"
        verdict_text = "变差：同簇失败率不降反升（%s%% → %s%%），超过回滚阈值 %.2f%%；建议执行 --rollback" % (
            b.get("failure_rate_pct"), after.get("failure_rate_pct"), 100.0 * threshold)
    elif obs_rate < base_rate - 1e-9:
        verdict = "improved"
        verdict_text = "生效：同簇失败率下降（%s%% → %s%%）" % (
            b.get("failure_rate_pct"), after.get("failure_rate_pct"))
    else:
        verdict = "no_change"
        verdict_text = "未见变化：同簇失败率与基线持平（%s%% → %s%%）" % (
            b.get("failure_rate_pct"), after.get("failure_rate_pct"))

    if traffic_drift:
        attribution = "存在流量结构漂移（工具调用占比变化 %+.2fpp ≥ %.0fpp）：失败率变化不能全部归因于说明生效，需要先看流量结构。" % (
            share_delta or 0.0, drift_pp)
    elif verdict == "improved":
        attribution = "流量结构稳定且同簇失败率下降：可判断为说明生效。"
    elif verdict == "worse_recommend_rollback":
        attribution = "流量结构稳定且同簇失败率上升：更可能是说明改动导致，建议回滚。"
    elif verdict == "insufficient_sample":
        attribution = "流量结构稳定，但样本不足，暂不归因。"
    else:
        attribution = "流量结构稳定：未观察到说明生效（持平或变化在阈值内）。"

    rollback_hint = ""
    if verdict == "worse_recommend_rollback":
        rollback_hint = "venv310/bin/python tools/improve.py --rollback %s" % cycle_id

    result = {
        "evaluated_at": now_ts,
        "after": after,
        "sample_sufficient": sample_ok,
        "min_tool_calls": min_calls,
        "baseline_rate": base_rate,
        "observed_rate": obs_rate,
        "rollback_threshold_rate": threshold,
        "traffic_drift": traffic_drift,
        "traffic_share_delta_pp": share_delta,
        "traffic_note": traffic_note,
        "verdict": verdict,
        "verdict_text": verdict_text,
        "attribution": attribution,
        "rollback_hint": rollback_hint,
    }
    obs["result"] = result
    obs["status"] = "evaluated"
    obs["evaluated_at"] = now_ts
    out_dir.mkdir(parents=True, exist_ok=True)
    obs_path.write_text(json.dumps(obs, ensure_ascii=False, indent=2), encoding="utf-8")
    report_md = render_observation_markdown(obs)
    (out_dir / "observation_report.md").write_text(report_md, encoding="utf-8")
    _append_report(out_dir, ["", report_md])
    _update_index(base, cycle_id, {
        "observation_status": "evaluated",
        "observation_verdict": verdict,
        "observation_due_at": due_at,
    })
    return {"ok": True, "due": True, "evaluated": True, "cycle_id": cycle_id,
            "verdict": verdict, "rollback_hint": rollback_hint, "report": report_md,
            "observation": obs}


def evaluate_due_observations(root: Optional[Path] = None, now: Optional[float] = None,
                              force: bool = False) -> List[Dict[str, Any]]:
    """扫描所有观察项：已应用但缺 observation.json 的补建；到期的自动出报告。"""
    base = _root(root)
    idir = improvements_dir(base)
    results: List[Dict[str, Any]] = []
    if not idir.exists():
        return results
    for sub in sorted(idir.iterdir()):
        if not sub.is_dir():
            continue
        if not (sub / "observation.json").exists():
            if not (sub / "applied.json").exists():
                continue
            ensure_observation_for_cycle(base, sub.name)
        if not (sub / "observation.json").exists():
            continue
        res = evaluate_observation(base, sub.name, now=now, force=force)
        if res.get("evaluated"):
            results.append(res)
    return results


def list_observations(root: Optional[Path] = None) -> List[Dict[str, Any]]:
    base = _root(root)
    idir = improvements_dir(base)
    rows: List[Dict[str, Any]] = []
    if not idir.exists():
        return rows
    for sub in sorted(idir.iterdir()):
        if not sub.is_dir():
            continue
        if not (sub / "observation.json").exists():
            if not (sub / "applied.json").exists():
                continue
            ensure_observation_for_cycle(base, sub.name)
        try:
            obs = json.loads((sub / "observation.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        rows.append(obs)
    return rows


def _update_index(base: Path, cycle_id: str, fields: Dict[str, Any]) -> None:
    index = improvements_dir(base) / "index.jsonl"
    rows = load_jsonl(index)
    changed = False
    for r in rows:
        if r.get("cycle_id") == cycle_id:
            r.update(fields)
            changed = True
    if changed:
        with open(index, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _description_overrides_path(base: Path) -> Path:
    return Path(base) / "tool_center" / "description_overrides.json"


def _load_description_overrides(base: Path) -> Dict[str, Any]:
    """读取 base 根下的工具说明覆盖表；测试用临时根不会污染生产覆盖表。"""
    try:
        data = json.loads(_description_overrides_path(base).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_description_overrides(base: Path, data: Dict[str, Any]) -> None:
    p = _description_overrides_path(base)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp.%d" % os.getpid())
    tmp.write_text(json.dumps(data if isinstance(data, dict) else {}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(str(tmp), str(p))


def _restore_description_override(base: Path, tool: str, previous: Optional[Dict[str, Any]]) -> None:
    """恢复工具说明覆盖表条目（apply 失败回滚 / rollback 时调用）。"""
    try:
        overrides = _load_description_overrides(base)
        if isinstance(previous, dict) and previous.get("description"):
            overrides[tool] = previous
        else:
            overrides.pop(tool, None)
        _save_description_overrides(base, overrides)
    except Exception:
        pass


def apply_cycle(root: Optional[Path] = None, cycle_id: str = "", new_description: str = "",
                reload: bool = True, validate_fn: Optional[Callable[[], Dict[str, Any]]] = None,
                window_days: Optional[int] = None, min_calls: Optional[int] = None,
                worse_pct: Optional[float] = None
                ) -> Dict[str, Any]:
    """应用一条已通过离线验证的 tool_description 候选补丁；写库前备份，应用后回归失败自动回滚。
    应用成功时同时绑定 P3 观察口径（指标/窗口/最小样本量/回滚阈值）。"""
    """应用一条已通过离线验证的 tool_description 候选补丁；写库前先备份，应用后回归失败自动回滚。"""
    base = _root(root)
    out_dir = improvements_dir(base) / cycle_id
    if not cycle_id or not out_dir.exists():
        return {"ok": False, "error": "找不到改进轮次：%s" % cycle_id}
    try:
        candidate = json.loads((out_dir / "candidate.json").read_text(encoding="utf-8"))
        validation = json.loads((out_dir / "validation.json").read_text(encoding="utf-8"))
        cluster = json.loads((out_dir / "cluster.json").read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "error": "轮次产物读取失败: %s" % exc}
    if candidate.get("status") != "pending_approval":
        return {"ok": False, "error": "候选状态不是 pending_approval: %s" % candidate.get("status")}
    if not validation.get("ok"):
        return {"ok": False, "error": "候选未通过离线验证，拒绝应用"}
    if candidate.get("patch_type") != "tool_description" or not candidate.get("auto_applicable"):
        return {"ok": False, "error": "第一版只支持应用 tool_description 候选（当前：%s）" % candidate.get("patch_type")}
    tool = str(cluster.get("tool") or "")
    row = _tool_row(tool, base)
    if row is None:
        return {"ok": False, "error": "tool_center.db 中找不到工具: %s" % tool}
    old_desc = str(row.get("description") or "")
    new_desc = str(new_description or "").strip() or _compose_description(old_desc, candidate.get("change") or "")
    if not new_desc or new_desc == old_desc:
        return {"ok": False, "error": "新说明为空或与旧说明相同"}
    cols = _tool_columns(base)
    updates: Dict[str, Any] = {"description": new_desc}
    if "schema_json" in cols:
        try:
            schema = json.loads(row.get("schema_json") or "{}")
        except Exception:
            schema = {}
        if isinstance(schema, dict) and isinstance(schema.get("function"), dict):
            schema["function"]["description"] = new_desc
            updates["schema_json"] = json.dumps(schema, ensure_ascii=False)
    if "updated_at" in cols:
        updates["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    backup_path = out_dir / "backup_tool.json"
    if backup_path.exists():
        return {"ok": False, "error": "备份已存在，可能已应用过；如需重做请先回滚"}
    _overrides = _load_description_overrides(base)
    _prev_override = _overrides.get(tool)
    backup = {"cycle_id": cycle_id, "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "tool": tool,
              "row": row, "override_before": _prev_override}
    backup_path.write_text(json.dumps(backup, ensure_ascii=False, indent=2), encoding="utf-8")

    # 先写“工具说明覆盖表”：后续回归子进程/插件重新注册时 upsert_tool 会保留已实施的说明，
    # 不会被源码里的默认描述覆盖回去。
    try:
        _overrides[tool] = {
            "description": new_desc,
            "schema_json": updates.get("schema_json") or row.get("schema_json") or "",
            "cycle_id": cycle_id,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        _save_description_overrides(base, _overrides)
    except Exception as exc:
        _restore_description_override(base, tool, _prev_override)
        backup_path.unlink(missing_ok=True)
        return {"ok": False, "error": "写工具说明覆盖表失败: %s" % exc}

    conn = sqlite3.connect(str(base / "tool_center" / "tool_center.db"))
    try:
        sets = ", ".join("%s=?" % k for k in updates)
        conn.execute("UPDATE tools SET %s WHERE name=?" % sets, list(updates.values()) + [tool])
        conn.commit()
    except Exception as exc:
        conn.close()
        _restore_description_override(base, tool, _prev_override)
        backup_path.unlink(missing_ok=True)
        return {"ok": False, "error": "写 tool_center.db 失败: %s" % exc}
    conn.close()

    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    result: Dict[str, Any] = {"ok": True, "cycle_id": cycle_id, "tool": tool, "ts": ts,
                              "description_before": old_desc, "description_after": new_desc}
    check = validate_fn() if validate_fn is not None else run_regression(base)
    result["revalidation_ok"] = bool(check.get("ok"))
    if not check.get("ok"):
        restored = _restore_from_backup(base, tool, row, cols)
        _restore_description_override(base, tool, _prev_override)
        if restored:
            _reload_ok = reload_toolhost() if reload else False
        result.update({"ok": False, "error": "应用后回归未通过，已自动回滚",
                       "rolled_back": restored, "revalidation": check})
        return result

    reloaded = reload_toolhost() if reload else False
    result["reloaded"] = reloaded
    obs = _write_observation(base, cycle_id, tool, str(cluster.get("error_code") or ""),
                             str(cluster.get("cluster_id") or ""), ts,
                             window_days=window_days, min_calls=min_calls, worse_pct=worse_pct)
    due_at = obs["window"]["due_at"]
    result["observation"] = {
        "due_at": due_at,
        "window_days": obs["window"]["days"],
        "min_tool_calls": obs["window"]["min_tool_calls"],
        "worse_pct": obs["rollback"]["worse_pct"],
        "baseline_failure_rate_pct": obs["baseline"].get("failure_rate_pct"),
        "metric": obs["metric"]["formula"],
    }
    candidate["status"] = "applied"
    candidate["applied_at"] = ts
    (out_dir / "candidate.json").write_text(json.dumps(candidate, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "applied.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    _set_index_status(base, cycle_id, "applied", {"applied_at": ts,
                                                  "observation_status": "observing",
                                                  "observation_due_at": due_at})
    _append_report(out_dir, [
        "",
        "## 实施结果",
        "- 状态：applied（%s）" % ts,
        "- 工具：`%s`；说明长度 %d → %d 字符；备份见 `backup_tool.json`" % (
            tool, len(old_desc), len(new_desc)),
        "- 实施后回归：通过；工具宿主热加载：%s" % ("成功" if reloaded else "未成功（需重启 toolhost）"),
        "- 回滚：`tools/improve.py --rollback %s`" % cycle_id,
        "",
        "## 观察口径（P3，已绑定）",
        "- 指标：同簇失败率 = 同簇失败数 / 该工具调用数；基线 %s%%" % (
            obs["baseline"].get("failure_rate_pct") if obs["baseline"].get("failure_rate_pct") is not None else "无样本"),
        "- 观察窗口：%s 天（到期日 %s）；最小样本量：该工具调用 ≥ %s 次" % (
            obs["window"]["days"], due_at, obs["window"]["min_tool_calls"]),
        "- 回滚阈值：%s" % obs["rollback"]["condition"],
        "- 到期自动出报告（`tools/improve.py --observe-due` 或下次运行 CLI 自动触发）；变差会提示 `--rollback`；A/B 探测只做冒烟测试。",
        "",
    ])
    return result


def rollback_cycle(root: Optional[Path] = None, cycle_id: str = "", reload: bool = True) -> Dict[str, Any]:
    base = _root(root)
    out_dir = improvements_dir(base) / cycle_id
    backup_path = out_dir / "backup_tool.json"
    if not cycle_id or not backup_path.exists():
        return {"ok": False, "error": "找不到备份：%s" % backup_path}
    try:
        backup = json.loads(backup_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "error": "备份读取失败: %s" % exc}
    tool = str(backup.get("tool") or "")
    row = backup.get("row") or {}
    cols = _tool_columns(base)
    if not _restore_from_backup(base, tool, row, cols):
        return {"ok": False, "error": "回滚写库失败"}
    _restore_description_override(base, tool, backup.get("override_before"))
    reloaded = reload_toolhost() if reload else False
    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    try:
        candidate = json.loads((out_dir / "candidate.json").read_text(encoding="utf-8"))
        candidate["status"] = "rolled_back"
        candidate["rolled_back_at"] = ts
        (out_dir / "candidate.json").write_text(json.dumps(candidate, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    _set_index_status(base, cycle_id, "rolled_back", {"rolled_back_at": ts})
    try:
        obs_path = out_dir / "observation.json"
        if obs_path.exists():
            obs = json.loads(obs_path.read_text(encoding="utf-8"))
            if obs.get("status") == "observing":
                obs["status"] = "cancelled"
                obs["cancelled_at"] = ts
                obs["cancel_reason"] = "已执行 --rollback"
                obs_path.write_text(json.dumps(obs, ensure_ascii=False, indent=2), encoding="utf-8")
                _update_index(base, cycle_id, {"observation_status": "cancelled"})
    except Exception:
        pass
    _append_report(out_dir, [
        "",
        "## 回滚记录",
        "- 时间：%s；已恢复 `%s` 的工具说明。" % (ts, tool),
        "- 工具宿主热加载：%s" % ("成功" if reloaded else "未成功（需重启 toolhost）"),
        "- 观察项：若仍在观察中则已取消。",
        "",
    ])
    return {"ok": True, "cycle_id": cycle_id, "tool": tool, "ts": ts, "reloaded": reloaded}


def reject_cycle(root: Optional[Path] = None, cycle_id: str = "", reason: str = "",
                 review_after_days: int = 14) -> Dict[str, Any]:
    """拒绝一条待审批候选（不改任何生产配置，只记录决定、原因与复核日期）。"""
    base = _root(root)
    out_dir = improvements_dir(base) / cycle_id
    if not cycle_id or not (out_dir / "candidate.json").exists():
        return {"ok": False, "error": "找不到改进轮次：%s" % cycle_id}
    try:
        candidate = json.loads((out_dir / "candidate.json").read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "error": "候选读取失败: %s" % exc}
    if candidate.get("status") != "pending_approval":
        return {"ok": False, "error": "候选状态不是 pending_approval: %s" % candidate.get("status")}
    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    review_after_days = max(1, int(review_after_days or 14))
    review_after = _add_days(ts[:10], review_after_days)
    candidate["status"] = "rejected"
    candidate["rejected_at"] = ts
    candidate["reject_reason"] = _clip(reason, 400)
    candidate["review_after"] = review_after
    candidate["review_after_days"] = review_after_days
    (out_dir / "candidate.json").write_text(json.dumps(candidate, ensure_ascii=False, indent=2), encoding="utf-8")
    _set_index_status(base, cycle_id, "rejected", {"rejected_at": ts, "review_after": review_after})
    _append_report(out_dir, [
        "",
        "## 审批结果",
        "- 状态：rejected（%s）" % ts,
        "- 拒绝理由：%s" % (reason or "未说明"),
        "- 复核日期：%s（%s 天后；到期前不要当作永久忽略）" % (review_after, review_after_days),
        "",
    ])
    return {"ok": True, "cycle_id": cycle_id, "status": "rejected", "ts": ts,
            "review_after": review_after}


def ensure_rejected_review_dates(root: Optional[Path] = None) -> int:
    """给历史拒绝项补写复核日期（rejected_at + 14 天），避免旧拒绝永久忽略。"""
    base = _root(root)
    idir = improvements_dir(base)
    changed = 0
    if not idir.exists():
        return 0
    for sub in sorted(idir.iterdir()):
        cand_path = sub / "candidate.json"
        if not sub.is_dir() or not cand_path.exists():
            continue
        try:
            cand = json.loads(cand_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if cand.get("status") != "rejected" or cand.get("review_after"):
            continue
        rejected_at = str(cand.get("rejected_at") or time.strftime("%Y-%m-%dT%H:%M:%S"))
        review_after = _add_days(rejected_at[:10], 14)
        cand["review_after"] = review_after
        cand["review_after_days"] = 14
        cand_path.write_text(json.dumps(cand, ensure_ascii=False, indent=2), encoding="utf-8")
        _update_index(base, sub.name, {"review_after": review_after})
        changed += 1
    return changed


def list_rejections(root: Optional[Path] = None) -> List[Dict[str, Any]]:
    """列出被拒绝的候选：拒绝理由 + 复核日期 + 是否已到复核日。"""
    base = _root(root)
    ensure_rejected_review_dates(base)
    idir = improvements_dir(base)
    today = time.strftime("%Y-%m-%d")
    rows: List[Dict[str, Any]] = []
    if not idir.exists():
        return rows
    for sub in sorted(idir.iterdir()):
        cand_path = sub / "candidate.json"
        if not sub.is_dir() or not cand_path.exists():
            continue
        try:
            cand = json.loads(cand_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if cand.get("status") != "rejected":
            continue
        try:
            cluster = json.loads((sub / "cluster.json").read_text(encoding="utf-8"))
        except Exception:
            cluster = {}
        review_after = str(cand.get("review_after") or "")
        rows.append({
            "cycle_id": sub.name,
            "tool": cluster.get("tool"),
            "error_code": cluster.get("error_code"),
            "rejected_at": cand.get("rejected_at"),
            "reject_reason": cand.get("reject_reason"),
            "review_after": review_after,
            "review_due": bool(review_after and today >= review_after),
        })
    rows.sort(key=lambda r: str(r.get("rejected_at") or ""))
    return rows


# --------------------------------------------------------------------------- #
# 基线报告（不调用模型、不花钱）
# --------------------------------------------------------------------------- #

def build_baseline(root: Optional[Path] = None) -> Dict[str, Any]:
    base = _root(root)
    failures = collect_failures(base)
    clusters = cluster_failures(failures)
    return {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "ledger_total": len(load_jsonl(base / "workspace" / "tool_ledger.jsonl")),
        "failures": len(failures),
        "clusters": clusters,
        "archived_clusters": archived_clusters(failures),
        "identity_monitor": identity_monitor(base),
        "tool_stats": summarize_tool_stats(base),
        "tasks": summarize_tasks(base),
        "observations": list_observations(base),
    }


def render_baseline_markdown(baseline: Dict[str, Any]) -> str:
    lines = [
        "# P8 失败簇基线报告",
        "",
        "- 生成时间：%s" % baseline.get("ts"),
        "- 工具收据总数：%s；失败收据：%s" % (baseline.get("ledger_total"), baseline.get("failures")),
    ]
    tasks = baseline.get("tasks") or {}
    if tasks.get("available"):
        lines.append("- 任务状态：%s；子任务：%s" % (
            json.dumps(tasks.get("tasks"), ensure_ascii=False),
            json.dumps(tasks.get("subtasks"), ensure_ascii=False)))
    lines += ["", "## 失败簇（按次数排序）", ""]
    lines.append("| 簇 ID | 工具 | 错误码 | 次数 | 占比 | 阶段 | 确定性提示 |")
    lines.append("|---|---|---|---|---|---|---|")
    for c in baseline.get("clusters") or []:
        stages = ",".join("%s=%s" % (k, v) for k, v in (c.get("stage_counts") or {}).items())
        lines.append("| %s | %s | %s | %s | %s%% | %s | %s |" % (
            c["cluster_id"], c["tool"], c["error_code"], c["count"], c["share_pct"],
            stages, c.get("hint") or "-"))
    archived = baseline.get("archived_clusters") or []
    if archived:
        lines += ["", "## 已归档失败簇（identity_unknown，不参与活跃簇）", ""]
        lines.append("| 簇 ID | 工具 | 错误码 | 次数 | 日期分布 | 近 7 天 | 状态 | 说明 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for c in archived:
            dates = ",".join("%s=%s" % (k, v) for k, v in (c.get("dates") or {}).items())
            lines.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
                c["cluster_id"], c["tool"], c["error_code"], c["count"], dates,
                c.get("recent_7d_count"), c.get("status"), c.get("archive_reason") or "-"))
    lines += ["", "## 工具失败排行（前 10）", ""]
    lines.append("| 工具 | 总数 | 失败 | 失败率 |")
    lines.append("|---|---|---|---|")
    for row in (baseline.get("tool_stats") or [])[:10]:
        lines.append("| %s | %s | %s | %s%% |" % (
            row["tool"], row["total"], row["error"], row["error_rate"]))
    mon = baseline.get("identity_monitor") or {}
    if mon:
        r7 = mon.get("recent_7d") or {}
        lines += [
            "", "## 身份监控（按天：FORBIDDEN 数 / 身份缺失率）", "",
            "- 最近 7 天：FORBIDDEN %s 次，身份缺失 %s 次；复现门槛 7 天内 ≥%s 次：%s" % (
                r7.get("forbidden_count"), r7.get("identity_missing_count"),
                r7.get("reopen_threshold"),
                "已达到，重新开簇" if r7.get("should_reopen") else "未达到，保持归档"),
            "", "| 日期 | 工具调用 | FORBIDDEN 数 | 身份缺失数 | 身份缺失率 |",
            "|---|---|---|---|---|",
        ]
        for row in mon.get("rows") or []:
            lines.append("| %s | %s | %s | %s | %s%% |" % (
                row["date"], row["total_calls"], row["forbidden_count"],
                row["identity_missing_count"], row["identity_missing_rate_pct"]))
    observations = baseline.get("observations") or []
    if observations:
        lines += ["", "## 观察项（P3 验证口径）", ""]
        lines.append("| 改进轮次 | 工具 | 状态 | 到期日 | 基线同簇失败率 | 观察后同簇失败率 | 流量漂移 | 判定 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for o in observations:
            r = o.get("result") or {}
            b = o.get("baseline") or {}
            after = r.get("after") or {}
            base_pct = b.get("failure_rate_pct")
            obs_pct = after.get("failure_rate_pct")
            lines.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
                o.get("cycle_id"), o.get("tool"), o.get("status"),
                (o.get("window") or {}).get("due_at") or "-",
                ("%s%%" % base_pct) if base_pct is not None else "-",
                ("%s%%" % obs_pct) if obs_pct is not None else "-",
                ("是" if r.get("traffic_drift") else "否") if r else "-",
                r.get("verdict") or "-"))
    lines.append("")
    return "\n".join(lines)