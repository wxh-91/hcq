# -*- coding: utf-8 -*-
"""P9：改进闭环自动化与审批卡片后端引擎。

设计要点（全部配置化，不按工具/错误码硬编码）：
- 配置：config/improve_automation.json（阈值、冷却、预算、Top-K、模型名、观察口径）。
- 双通道触发：
  * 事件主通道：按活跃 (tool, error_code) 簇统计“近 N 次该工具调用”的同簇失败数、
    失败率、相对基线的 EWMA 变化与 z-score；任一满足即触发。
  * 时间兜底：每 interval_days 全量扫描活跃簇（不绕过审批）。
- 预算：每次自动周期（run）限制模型调用次数与 credit；超预算只记录并排队，不调模型。
- 审批卡片：workspace/improvements/<cycle_id>/card.json + approval.json；
  审批审计：workspace/improvements/approval_audit.jsonl；
  自动触发审计：workspace/improvements/automation/audit.jsonl。
- 三态决策：A 允许（二次确认后调用 improvement_center.apply_cycle 并绑定 P3 观察）；
  B 不允许（reject_cycle 记原因+复核日）；C 自定义（保存反馈原文→生成修订候选→重新回归→再次推送）。
- 幂等：同一卡片已处于终态时重复相同决策返回原结果，不重复应用/不重复调模型。
- 模型：只通过 models.yaml 的键名（config.model）调用；留空即跟随后端 default_model，不在这里写死。
"""
from __future__ import annotations

import copy
import json
import logging
import math
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import improvement_center as ic

logger = logging.getLogger("improvement_automation")

DEFAULT_CONFIG: Dict[str, Any] = {
    "version": 1,
    "enabled": True,
    "model": "",   # 留空 = 跟随 models.yaml 的 default_model（不写死模型名）
    "event": {
        "enabled": True,
        "window_calls": 20,
        "min_failures": 3,
        "failure_rate_threshold": 0.2,
        "baseline_min_calls": 10,
        "ewma_alpha": 0.3,
        "ewma_delta_threshold": 0.15,
        "zscore_threshold": 2.5,
        "event_check_seconds": 15,
    },
    "timer": {"enabled": True, "interval_days": 4},
    "cooldown_minutes": 720,
    "top_k": 3,
    "budget": {
        "max_model_calls_per_cycle": 2,
        "max_credit_per_cycle": 0.10,
        "estimated_credits_per_call": 0.03,
        "currency": "USD",
    },
    "observation": {"window_days": 7, "min_calls": 20, "worse_pct": 10.0},
    "skip_statuses": ["pending_approval", "custom_feedback", "applied"],
    "review_after_days": 14,
    "approval": {"allow_requires_confirm": True},
}

STATE_LABELS: Dict[str, str] = {
    "pending_approval": "待审批",
    "approved": "已允许",
    "rejected": "已拒绝",
    "custom_feedback": "已修订",
    "applied": "已实施",
    "observing": "观察中",
    "improved": "已改善",
    "worse_recommend_rollback": "建议回滚",
    "rolled_back": "已回滚",
    "validation_failed": "验证未通过",
    "unknown": "未知",
}

_source_lock = threading.RLock()
_worker_task = None


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #

from improvement_storage import (
    _root, _base_dir, _improvements, _automation_dir, _config_path, _now, _iso, _fmt_minute, _parse_ts, _deep_merge, _as_bool, _as_int, _as_float, _lock, _state_path, load_state, save_state, _append_jsonl, _read_jsonl, _automation_audit_path, _approval_audit_path, ledger_signature, _ledger_rows,
)


def load_config(root: Optional[Path] = None) -> Dict[str, Any]:
    """读取配置并与默认值深合并；坏字段回退默认，不中断自动循环。"""
    base = _base_dir(root)
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    path = _config_path(base)
    try:
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg = _deep_merge(cfg, raw)
    except Exception as exc:
        logger.warning("[automation] 配置读取失败，使用默认值: %s", exc)

    ev = cfg.setdefault("event", {})
    ev["enabled"] = _as_bool(ev.get("enabled"), True)
    ev["window_calls"] = _as_int(ev.get("window_calls"), 20, 1)
    ev["min_failures"] = _as_int(ev.get("min_failures"), 3, 1)
    ev["failure_rate_threshold"] = _as_float(ev.get("failure_rate_threshold"), 0.2, 0.0)
    ev["baseline_min_calls"] = _as_int(ev.get("baseline_min_calls"), 10, 1)
    ev["ewma_alpha"] = min(1.0, max(0.01, _as_float(ev.get("ewma_alpha"), 0.3, 0.01)))
    ev["ewma_delta_threshold"] = _as_float(ev.get("ewma_delta_threshold"), 0.15, 0.0)
    ev["zscore_threshold"] = _as_float(ev.get("zscore_threshold"), 2.5, 0.0)
    ev["event_check_seconds"] = _as_int(ev.get("event_check_seconds"), 15, 5)

    tm = cfg.setdefault("timer", {})
    tm["enabled"] = _as_bool(tm.get("enabled"), True)
    tm["interval_days"] = _as_float(tm.get("interval_days"), 4.0, 0.01)

    cfg["enabled"] = _as_bool(cfg.get("enabled"), True)
    if str(os.environ.get("HCQ_AUTOMATION_DISABLED") or "").strip().lower() in ("1", "true", "yes", "on"):
        cfg["enabled"] = False
    cfg["cooldown_minutes"] = _as_int(cfg.get("cooldown_minutes"), 720, 0)
    cfg["top_k"] = _as_int(cfg.get("top_k"), 3, 1)
    cfg["review_after_days"] = _as_int(cfg.get("review_after_days"), 14, 1)
    cfg["model"] = str(cfg.get("model") or "").strip()

    bud = cfg.setdefault("budget", {})
    bud["max_model_calls_per_cycle"] = _as_int(bud.get("max_model_calls_per_cycle"), 2, 0)
    bud["max_credit_per_cycle"] = _as_float(bud.get("max_credit_per_cycle"), 0.10, 0.0)
    bud["estimated_credits_per_call"] = _as_float(bud.get("estimated_credits_per_call"), 0.03, 0.0)
    bud["currency"] = str(bud.get("currency") or "USD")

    obs = cfg.setdefault("observation", {})
    obs["window_days"] = _as_int(obs.get("window_days"), 7, 1)
    obs["min_calls"] = _as_int(obs.get("min_calls"), 20, 1)
    obs["worse_pct"] = _as_float(obs.get("worse_pct"), 10.0, 0.0)

    skip = cfg.get("skip_statuses")
    if not isinstance(skip, list):
        skip = list(DEFAULT_CONFIG["skip_statuses"])
    cfg["skip_statuses"] = [str(x) for x in skip if str(x).strip()]
    appr = cfg.setdefault("approval", {})
    appr["allow_requires_confirm"] = _as_bool(appr.get("allow_requires_confirm"), True)
    return cfg


# --------------------------------------------------------------------------- #
# 文件锁 / 状态 / 审计
# --------------------------------------------------------------------------- #

def _is_cluster_failure(row: Dict[str, Any], tool: str, code: str) -> bool:
    if str(row.get("tool") or "") != tool:
        return False
    if str(row.get("status") or "") != "error":
        return False
    rcode = ic.extract_error_code(row.get("result")) or "UNKNOWN"
    if rcode != code:
        return False
    if ic.is_identity_unknown_failure(rcode, row.get("result")):
        return False
    return True


# --------------------------------------------------------------------------- #
# 事件触发统计（近 N 次调用 / 失败率 / EWMA / z-score）
# --------------------------------------------------------------------------- #

def _cluster_stats(ledger: List[Dict[str, Any]], cluster: Dict[str, Any],
                   cfg: Dict[str, Any], mode: str = "event") -> Dict[str, Any]:
    tool = str(cluster.get("tool") or "")
    code = str(cluster.get("error_code") or "")
    ev = cfg["event"]
    window_n = int(ev["window_calls"])
    min_failures = int(ev["min_failures"])
    tool_calls = [r for r in ledger if str(r.get("tool") or "") == tool]

    recent = tool_calls[-window_n:] if window_n > 0 else []
    prior = tool_calls[:-window_n] if len(tool_calls) > window_n else []
    recent_marks = [1 if _is_cluster_failure(r, tool, code) else 0 for r in recent]
    prior_marks = [1 if _is_cluster_failure(r, tool, code) else 0 for r in prior]
    recent_failures = int(sum(recent_marks))
    recent_calls = len(recent)
    rate = (float(recent_failures) / recent_calls) if recent_calls else 0.0

    baseline_min = int(ev["baseline_min_calls"])
    baseline_available = len(prior_marks) >= baseline_min
    baseline_rate: Optional[float] = None
    ewma_baseline: Optional[float] = None
    if baseline_available and prior_marks:
        baseline_rate = float(sum(prior_marks)) / len(prior_marks)
        alpha = float(ev["ewma_alpha"])
        e = float(prior_marks[0])
        for m in prior_marks[1:]:
            e = alpha * float(m) + (1.0 - alpha) * e
        ewma_baseline = e

    zscore: Optional[float] = None
    if baseline_available and baseline_rate is not None and recent_calls > 0:
        p = baseline_rate
        n = recent_calls
        if p <= 0.0:
            zscore = 99.0 if rate > 0 else 0.0
        elif p >= 1.0:
            zscore = 0.0 if rate >= 1.0 else -99.0
        else:
            zscore = (rate - p) / math.sqrt(p * (1.0 - p) / n)
        zscore = round(zscore, 2)

    reasons: List[Dict[str, Any]] = []
    if mode == "event":
        if recent_failures >= min_failures:
            reasons.append({
                "code": "min_failures",
                "text": "近 %d 次 %s 调用同簇失败 %d 次 ≥ %d" % (
                    window_n, tool, recent_failures, min_failures),
                "value": recent_failures,
                "threshold": min_failures,
            })
        if recent_calls > 0 and rate >= float(ev["failure_rate_threshold"]):
            reasons.append({
                "code": "failure_rate",
                "text": "近 %d 次调用同簇失败率 %.2f%% ≥ %.2f%%" % (
                    window_n, rate * 100.0, float(ev["failure_rate_threshold"]) * 100.0),
                "value": round(rate, 4),
                "threshold": float(ev["failure_rate_threshold"]),
            })
        if baseline_available and ewma_baseline is not None and zscore is not None:
            delta = rate - ewma_baseline
            if delta >= float(ev["ewma_delta_threshold"]) and zscore >= float(ev["zscore_threshold"]):
                reasons.append({
                    "code": "baseline_rise",
                    "text": "相对基线显著上升：EWMA %.2f%% → 当前 %.2f%%（Δ=%.2f%%），z=%.2f ≥ %.2f" % (
                        ewma_baseline * 100.0, rate * 100.0, delta * 100.0,
                        zscore, float(ev["zscore_threshold"])),
                    "value": {"zscore": zscore, "ewma_delta": round(delta, 4),
                              "rate": round(rate, 4), "ewma_baseline": round(ewma_baseline, 4)},
                    "threshold": float(ev["zscore_threshold"]),
                })
    else:
        reasons.append({
            "code": "timer_scan",
            "text": "定时兜底全量扫描（每 %s 天）：活跃簇历史失败 %s 次、涉及 %s 轮" % (
                cfg["timer"]["interval_days"], cluster.get("count"), cluster.get("turn_count")),
            "value": cluster.get("count"),
            "threshold": 0,
        })

    frequency = recent_failures if mode == "event" else int(cluster.get("count") or 0)
    impact = max(1, int(cluster.get("turn_count") or 1))
    confidence = min(1.0, 0.5 + 0.5 * min(1.0, float(frequency) / max(1.0, float(min_failures))))
    if cluster.get("hint"):
        confidence = min(1.0, confidence + 0.1)
    confidence = round(confidence, 3)
    score = round(float(frequency) * float(impact) * float(confidence), 4)

    return {
        "mode": mode,
        "window_calls_requested": window_n,
        "window_calls_actual": recent_calls,
        "tool_calls_total": len(tool_calls),
        "recent_failures": recent_failures,
        "recent_calls": recent_calls,
        "failure_rate": round(rate, 4),
        "failure_rate_pct": round(rate * 100.0, 2) if recent_calls else None,
        "baseline_available": baseline_available,
        "baseline_calls": len(prior_marks),
        "baseline_rate": round(baseline_rate, 4) if baseline_rate is not None else None,
        "baseline_rate_pct": round(baseline_rate * 100.0, 2) if baseline_rate is not None else None,
        "ewma_baseline": round(ewma_baseline, 4) if ewma_baseline is not None else None,
        "zscore": zscore,
        "triggered": bool(reasons),
        "trigger_reasons": reasons,
        "frequency": frequency,
        "impact": impact,
        "confidence": confidence,
        "score": score,
    }


def detect_event_triggers(root: Optional[Path] = None, cfg: Optional[Dict[str, Any]] = None,
                          now: Optional[float] = None,
                          ledger: Optional[List[Dict[str, Any]]] = None,
                          clusters: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    base = _base_dir(root)
    cfg = cfg or load_config(base)
    if not (cfg.get("event") or {}).get("enabled"):
        return []
    if ledger is None:
        ledger = _ledger_rows(base)
    if clusters is None:
        failures = ic.collect_failures(base)
        clusters = ic.cluster_failures(failures, now=now)
    out: List[Dict[str, Any]] = []
    for cluster in clusters:
        stats = _cluster_stats(ledger, cluster, cfg, mode="event")
        if not stats["triggered"]:
            continue
        out.append({
            "cluster": cluster,
            "source": "event",
            "stats": stats,
            "trigger_reasons": stats["trigger_reasons"],
            "trigger_value": {
                "recent_failures": stats["recent_failures"],
                "failure_rate": stats["failure_rate"],
                "failure_rate_pct": stats["failure_rate_pct"],
                "zscore": stats["zscore"],
                "ewma_baseline": stats["ewma_baseline"],
                "window_calls": stats["window_calls_requested"],
            },
            "score": stats["score"],
            "ranking": {
                "failure_frequency": stats["frequency"],
                "impact": stats["impact"],
                "confidence": stats["confidence"],
                "score": stats["score"],
                "formula": "失败频次 × 影响面 × 置信度（失败频次=近N次同簇失败数；影响面=涉及轮次数；置信度=样本达标度，有确定性提示+0.1）",
            },
        })
    out.sort(key=lambda t: (-float(t.get("score") or 0), -(t["cluster"].get("count") or 0),
                            str(t["cluster"].get("tool") or "")))
    return out


def detect_timer_triggers(root: Optional[Path] = None, cfg: Optional[Dict[str, Any]] = None,
                          now: Optional[float] = None,
                          ledger: Optional[List[Dict[str, Any]]] = None,
                          clusters: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    base = _base_dir(root)
    cfg = cfg or load_config(base)
    if not (cfg.get("timer") or {}).get("enabled"):
        return []
    if ledger is None:
        ledger = _ledger_rows(base)
    if clusters is None:
        failures = ic.collect_failures(base)
        clusters = ic.cluster_failures(failures, now=now)
    out: List[Dict[str, Any]] = []
    for cluster in clusters:
        stats = _cluster_stats(ledger, cluster, cfg, mode="timer")
        out.append({
            "cluster": cluster,
            "source": "timer",
            "stats": stats,
            "trigger_reasons": stats["trigger_reasons"],
            "trigger_value": {
                "cluster_count": cluster.get("count"),
                "turn_count": cluster.get("turn_count"),
                "interval_days": cfg["timer"]["interval_days"],
            },
            "score": stats["score"],
            "ranking": {
                "failure_frequency": stats["frequency"],
                "impact": stats["impact"],
                "confidence": stats["confidence"],
                "score": stats["score"],
                "formula": "失败频次 × 影响面 × 置信度（定时扫描：失败频次=该簇累计失败数）",
            },
        })
    out.sort(key=lambda t: (-float(t.get("score") or 0), -(t["cluster"].get("count") or 0),
                            str(t["cluster"].get("tool") or "")))
    return out


def _timer_due(state: Dict[str, Any], cfg: Dict[str, Any], now_f: float) -> bool:
    last = state.get("last_timer_run_at")
    if not last:
        return False
    last_ts = _parse_ts(last)
    if last_ts <= 0:
        return False
    interval = float(cfg["timer"]["interval_days"]) * 86400.0
    return (now_f - last_ts) >= interval


# --------------------------------------------------------------------------- #
# 已存在轮次 / 冷却 / 拒绝复核阻塞判断
# --------------------------------------------------------------------------- #

def existing_cluster_cycles(root: Optional[Path] = None) -> Dict[str, List[Dict[str, Any]]]:
    """扫描 workspace/improvements 下已有的候选轮次，按 cluster_id 归组。"""
    base = _base_dir(root)
    out: Dict[str, List[Dict[str, Any]]] = {}
    idir = _improvements(base)
    if not idir.exists():
        return out
    for sub in sorted(idir.iterdir()):
        if not sub.is_dir():
            continue
        cand_path = sub / "candidate.json"
        cluster_path = sub / "cluster.json"
        if not cand_path.exists() or not cluster_path.exists():
            continue
        try:
            cand = json.loads(cand_path.read_text(encoding="utf-8"))
            cluster = json.loads(cluster_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        cid = str(cluster.get("cluster_id") or "")
        if not cid:
            continue
        out.setdefault(cid, []).append({
            "cycle_id": sub.name,
            "status": cand.get("status"),
            "review_after": cand.get("review_after"),
            "rejected_at": cand.get("rejected_at"),
            "applied_at": cand.get("applied_at"),
            "custom_feedback_text": cand.get("custom_feedback_text"),
            "revision_cycle_id": cand.get("revision_cycle_id"),
        })
    return out


def _is_blocked(cluster_id: str, base: Path, cfg: Dict[str, Any], state: Dict[str, Any],
                now_f: float, existing: Optional[Dict[str, List[Dict[str, Any]]]] = None
                ) -> Tuple[bool, str]:
    existing = existing if existing is not None else existing_cluster_cycles(base)
    for item in existing.get(cluster_id) or []:
        status = str(item.get("status") or "")
        if status in (cfg.get("skip_statuses") or []):
            return True, "已有活跃/已实施轮次 %s（%s），不重复生成候选" % (
                item.get("cycle_id"), STATE_LABELS.get(status, status))
        if status == "rejected":
            review_after = str(item.get("review_after") or "")
            today = _iso(now_f)[:10]
            if not review_after or today < review_after:
                return True, "已拒绝轮次 %s 未到复核日（%s）" % (
                    item.get("cycle_id"), review_after or "未设置")
    until = (state.get("cooldowns") or {}).get(cluster_id)
    if until:
        until_ts = _parse_ts(until)
        if until_ts > now_f:
            return True, "冷却中（至 %s）" % until
    return False, ""


# --------------------------------------------------------------------------- #
# 卡片构建 / 状态同步 / 列表 / 详情
# --------------------------------------------------------------------------- #

def _tool_cluster_rate(base: Path, tool: str, code: str,
                       ledger: Optional[List[Dict[str, Any]]] = None) -> Tuple[Optional[float], int]:
    rows = ledger if ledger is not None else _ledger_rows(base)
    tool_rows = [r for r in rows if str(r.get("tool") or "") == tool]
    if not tool_rows:
        return None, 0
    fails = sum(1 for r in tool_rows if _is_cluster_failure(r, tool, code))
    return round(100.0 * fails / len(tool_rows), 2), len(tool_rows)


def _obs_summary(cfg: Dict[str, Any]) -> Dict[str, Any]:
    obs = cfg.get("observation") or {}
    return {
        "metric_key": ic.OBSERVATION_DEFAULTS["metric_key"],
        "metric_name": ic.OBSERVATION_DEFAULTS["metric_name"],
        "formula": ic.OBSERVATION_DEFAULTS["metric_formula"],
        "window_days": int(obs.get("window_days") or ic.OBSERVATION_DEFAULTS["window_days"]),
        "min_tool_calls": int(obs.get("min_calls") or ic.OBSERVATION_DEFAULTS["min_calls"]),
        "worse_pct": float(obs.get("worse_pct") if obs.get("worse_pct") is not None
                           else ic.OBSERVATION_DEFAULTS["worse_pct"]),
        "due_at": None,
        "note": "实施后绑定观察口径；到期自动评估并出报告（A/B 探测只做冒烟测试，不替代线上指标）",
    }


def _trigger_summary(trigger: Optional[Dict[str, Any]], source_fallback: str = "manual") -> Dict[str, Any]:
    trigger = trigger or {}
    cluster = trigger.get("cluster") or {}
    stats = trigger.get("stats") or {}
    return {
        "source": str(trigger.get("source") or source_fallback),
        "cluster_id": cluster.get("cluster_id"),
        "trigger_reasons": trigger.get("trigger_reasons") or [],
        "trigger_value": trigger.get("trigger_value") or {},
        "stats": stats,
        "ranking": trigger.get("ranking") or {},
        "queued": bool(trigger.get("queued_from")),
        "queued_from": trigger.get("queued_from") or "",
    }


def build_card(base: Path, cycle: Dict[str, Any], trigger: Optional[Dict[str, Any]],
               cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = cfg or load_config(base)
    cluster = cycle.get("cluster") or {}
    cand = cycle.get("candidate") or {}
    val = cycle.get("validation") or {}
    ev = val.get("eval") or {}
    trigger = trigger or {}
    stats = trigger.get("stats") or {}
    rate_pct = stats.get("failure_rate_pct")
    rate_basis = "近 %s 次 %s 调用" % (
        stats.get("window_calls_requested"), cluster.get("tool")) if rate_pct is not None else ""
    if rate_pct is None:
        rate_pct, tool_calls = _tool_cluster_rate(base, str(cluster.get("tool") or ""),
                                                   str(cluster.get("error_code") or ""))
        rate_basis = "该工具历史全部调用（%s 次）" % tool_calls if rate_pct is not None else "无样本"
    ts = cycle.get("ts")
    status = "pending_approval" if val.get("ok") else "validation_failed"
    patch_type = cand.get("patch_type")
    summary = "%s → %s：%s" % (
        patch_type, cand.get("target"), ic._clip(cand.get("change"), 180))
    card = {
        "card_version": 1,
        "cycle_id": cycle.get("cycle_id"),
        "pushed_at": _fmt_minute(ts),
        "ts": ts,
        "model": cycle.get("model"),
        "state": status,
        "status": status,
        "state_label": STATE_LABELS.get(status, status),
        "cluster_id": cluster.get("cluster_id"),
        "tool": cluster.get("tool"),
        "error_code": cluster.get("error_code"),
        "failure_count": cluster.get("count"),
        "failure_rate_pct": rate_pct,
        "failure_rate_basis": rate_basis,
        "turn_count": cluster.get("turn_count"),
        "share_pct": cluster.get("share_pct"),
        "diagnosis": cand.get("diagnosis"),
        "patch_type": patch_type,
        "target": cand.get("target"),
        "change": cand.get("change"),
        "candidate_summary": summary,
        "expected_effect": cand.get("expected_effect"),
        "risk": cand.get("risk"),
        "needs_code_change": bool(cand.get("needs_code_change")),
        "auto_applicable": bool(cand.get("auto_applicable")),
        "patch_version": int(cand.get("patch_version") or 1),
        "validation": {
            "ok": bool(val.get("ok")),
            "eval": ev,
            "checks": [{
                "name": c.get("name"), "returncode": c.get("returncode"), "tail": ic._clip(c.get("tail"), 220),
            } for c in (val.get("checks") or [])],
        },
        "observation": _obs_summary(cfg),
        "trigger": _trigger_summary(trigger, source_fallback="manual"),
        "revision_of": cycle.get("revision_of") or cand.get("revision_of"),
        "feedback_text": cycle.get("feedback_text") or cand.get("feedback_text") or "",
        "revision_cycle_id": "",
        "usage": ((cycle.get("model_response") or {}).get("usage") or {}),
    }
    return card


def _effective_state(cand: Dict[str, Any], obs: Dict[str, Any]) -> str:
    status = str(cand.get("status") or "")
    if status == "pending_approval":
        return "pending_approval"
    if status == "validation_failed":
        return "validation_failed"
    if status == "rejected":
        return "rejected"
    if status == "custom_feedback":
        return "custom_feedback"
    if status == "rolled_back":
        return "rolled_back"
    if status == "applied":
        if obs:
            ost = str(obs.get("status") or "")
            verdict = str(((obs.get("result") or {}).get("verdict")) or "")
            if ost == "observing":
                return "observing"
            if ost == "cancelled":
                return "rolled_back"
            if ost == "evaluated":
                if verdict == "improved":
                    return "improved"
                if verdict == "worse_recommend_rollback":
                    return "worse_recommend_rollback"
                return "applied"
        return "observing"
    return status or "unknown"


def _index_row(base: Path, cycle_id: str) -> Dict[str, Any]:
    for row in ic.load_jsonl(_improvements(base) / "index.jsonl"):
        if row.get("cycle_id") == cycle_id:
            return row
    return {}


def _load_card_raw(base: Path, cycle_id: str, cfg: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    out_dir = _improvements(base) / cycle_id
    if not out_dir.is_dir():
        return None
    card_path = out_dir / "card.json"
    if card_path.exists():
        try:
            card = json.loads(card_path.read_text(encoding="utf-8"))
            if isinstance(card, dict):
                return card
        except Exception:
            pass
    # 兼容 P8 历史轮次：没有 card.json 时按已有产物合成
    try:
        cand = json.loads((out_dir / "candidate.json").read_text(encoding="utf-8"))
        cluster = json.loads((out_dir / "cluster.json").read_text(encoding="utf-8"))
        val = json.loads((out_dir / "validation.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    idx = _index_row(base, cycle_id)
    ts = idx.get("ts") or cand.get("applied_at") or cand.get("rejected_at") or ""
    if ts:
        # 若只有日期时间（applied_at/rejected_at），它晚于原始 ts；仅在无 ts 时兜底
        pass
    cycle = {
        "cycle_id": cycle_id,
        "ts": idx.get("ts") or ts,
        "model": idx.get("model") or "",
        "cluster": cluster,
        "candidate": cand,
        "validation": val,
        "model_response": {"usage": idx.get("usage") or {}},
    }
    synthetic_trigger = {
        "source": "manual",
        "cluster": cluster,
        "stats": {},
        "trigger_reasons": [{
            "code": "legacy_manual",
            "text": "P8 手工触发轮次（P9 自动化之前产生，无自动触发审计）",
        }],
        "trigger_value": {},
        "ranking": {},
    }
    return build_card(base, cycle, synthetic_trigger, cfg)


def decorate_card(base: Path, card: Optional[Dict[str, Any]],
                  cfg: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    if not card:
        return None
    cfg = cfg or load_config(base)
    cycle_id = str(card.get("cycle_id") or "")
    out_dir = _improvements(base) / cycle_id
    cand: Dict[str, Any] = {}
    obs: Dict[str, Any] = {}
    try:
        cand = json.loads((out_dir / "candidate.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    obs_path = out_dir / "observation.json"
    if obs_path.exists():
        try:
            obs = json.loads(obs_path.read_text(encoding="utf-8"))
        except Exception:
            obs = {}
    state = _effective_state(cand, obs)
    card = dict(card)
    card["state"] = state
    card["status"] = state
    card["state_label"] = STATE_LABELS.get(state, state)
    card["pending"] = state == "pending_approval"
    card["candidate_status"] = cand.get("status")
    for key in ("applied_at", "rejected_at", "reject_reason", "review_after",
                "custom_feedback_text", "custom_feedback_at", "revision_cycle_id",
                "patch_version"):
        if cand.get(key) is not None:
            card[key] = cand.get(key)
    if card.get("patch_version") is None:
        card["patch_version"] = int(cand.get("patch_version") or 1)
    if not card.get("revision_of") and cand.get("revision_of"):
        card["revision_of"] = cand.get("revision_of")
    if cand.get("feedback_text") and not card.get("feedback_text"):
        card["feedback_text"] = cand.get("feedback_text")
    patch_type = card.get("patch_type") or cand.get("patch_type")
    target = card.get("target") or cand.get("target")
    change = card.get("change") or cand.get("change")
    card["patch_type"] = patch_type
    card["target"] = target
    card["change"] = change
    card["diagnosis"] = card.get("diagnosis") or cand.get("diagnosis")
    card["risk"] = card.get("risk") or cand.get("risk")
    card["expected_effect"] = card.get("expected_effect") or cand.get("expected_effect")
    card["candidate_summary"] = card.get("candidate_summary") or (
        "%s → %s：%s" % (patch_type, target, ic._clip(change, 180)))
    card["auto_applicable"] = bool(card.get("auto_applicable") or cand.get("auto_applicable"))
    card["needs_code_change"] = bool(card.get("needs_code_change") or cand.get("needs_code_change"))

    obs_sum = dict(card.get("observation") or _obs_summary(cfg))
    if obs:
        result = obs.get("result") or {}
        obs_sum.update({
            "status": obs.get("status"),
            "due_at": (obs.get("window") or {}).get("due_at"),
            "baseline_failure_rate_pct": (obs.get("baseline") or {}).get("failure_rate_pct"),
            "min_tool_calls": (obs.get("window") or {}).get("min_tool_calls"),
            "window_days": (obs.get("window") or {}).get("days"),
            "worse_pct": (obs.get("rollback") or {}).get("worse_pct"),
            "verdict": result.get("verdict"),
            "traffic_drift": result.get("traffic_drift"),
            "after_failure_rate_pct": (result.get("after") or {}).get("failure_rate_pct"),
            "attribution": result.get("attribution"),
            "rollback_hint": result.get("rollback_hint"),
        })
        card["observation_due_at"] = (obs.get("window") or {}).get("due_at")
        card["observation_status"] = obs.get("status")
        card["observation_verdict"] = result.get("verdict")
    card["observation"] = obs_sum

    approval_path = out_dir / "approval.json"
    if approval_path.exists():
        try:
            approval = json.loads(approval_path.read_text(encoding="utf-8"))
            card["approval"] = approval
            card["decided_at"] = approval.get("decided_at")
            card["decided_by"] = approval.get("who")
            card["approval_decision"] = approval.get("decision")
        except Exception:
            pass
    return card


def _state_matches(state: str, query: str) -> bool:
    q = str(query or "").strip().lower()
    if not q or q in ("all", "全部"):
        return True
    groups = {
        "pending": ["pending_approval"],
        "待审批": ["pending_approval"],
        "implemented": ["applied", "observing", "improved", "worse_recommend_rollback", "rolled_back"],
        "已实施": ["applied", "observing", "improved", "worse_recommend_rollback", "rolled_back"],
        "rejected": ["rejected"],
        "已拒绝": ["rejected"],
        "custom": ["custom_feedback"],
        "已修订": ["custom_feedback"],
    }
    tokens = [t.strip() for t in q.replace(",", " ").split() if t.strip()]
    for tok in tokens:
        if tok in groups and state in groups[tok]:
            return True
        if tok == state or tok == STATE_LABELS.get(state, "").lower():
            return True
    return False


def list_cards(root: Optional[Path] = None, status: str = "", tool: str = "",
               date_from: str = "", date_to: str = "", limit: int = 100) -> List[Dict[str, Any]]:
    base = _base_dir(root)
    cfg = load_config(base)
    idir = _improvements(base)
    rows: List[Dict[str, Any]] = []
    if not idir.exists():
        return rows
    for sub in sorted(idir.iterdir()):
        if not sub.is_dir() or not (sub / "candidate.json").exists():
            continue
        try:
            card = _load_card_raw(base, sub.name, cfg)
            card = decorate_card(base, card, cfg)
        except Exception:
            card = None
        if not card:
            continue
        state = str(card.get("state") or "")
        if status and not _state_matches(state, status):
            continue
        if tool:
            tq = tool.strip().lower()
            hay = " ".join(str(card.get(k) or "") for k in ("tool", "error_code", "cycle_id")).lower()
            if tq not in hay:
                continue
        day = str(card.get("pushed_at") or "")[:10]
        if date_from and day and day < str(date_from)[:10]:
            continue
        if date_to and day and day > str(date_to)[:10]:
            continue
        rows.append(card)
    rows.sort(key=lambda c: (0 if c.get("pending") else 1, -_parse_ts(c.get("ts"))))
    pending = [c for c in rows if c.get("pending")]
    rest = [c for c in rows if not c.get("pending")]
    pending.sort(key=lambda c: str(c.get("ts") or ""), reverse=True)
    rest.sort(key=lambda c: str(c.get("ts") or ""), reverse=True)
    rows = pending + rest
    try:
        limit = max(1, int(limit))
    except Exception:
        limit = 100
    return rows[:limit]


def get_card(root: Optional[Path] = None, cycle_id: str = "") -> Optional[Dict[str, Any]]:
    base = _base_dir(root)
    cfg = load_config(base)
    card = decorate_card(base, _load_card_raw(base, cycle_id, cfg), cfg)
    if not card:
        return None
    out_dir = _improvements(base) / cycle_id
    detail = dict(card)
    try:
        detail["cluster"] = json.loads((out_dir / "cluster.json").read_text(encoding="utf-8"))
        detail["candidate"] = json.loads((out_dir / "candidate.json").read_text(encoding="utf-8"))
        detail["validation_full"] = json.loads((out_dir / "validation.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    for attr, fname in (("report_md", "report.md"), ("observation_report_md", "observation_report.md")):
        p = out_dir / fname
        if p.exists():
            try:
                detail[attr] = p.read_text(encoding="utf-8")[:24000]
            except Exception:
                pass
    detail["approval_history"] = [
        a for a in _read_jsonl(_approval_audit_path(base)) if a.get("cycle_id") == cycle_id
    ]
    detail["trigger_audit"] = [
        a for a in _read_jsonl(_automation_audit_path(base)) if a.get("cycle_id") == cycle_id
    ]
    if detail.get("revision_of"):
        prev = decorate_card(base, _load_card_raw(base, str(detail["revision_of"]), cfg), cfg)
        if prev:
            detail["previous_card"] = {
                "cycle_id": prev.get("cycle_id"), "state": prev.get("state"),
                "pushed_at": prev.get("pushed_at"), "candidate_summary": prev.get("candidate_summary"),
            }
    revisions = []
    for sub in sorted(_improvements(base).iterdir()):
        if not sub.is_dir() or not (sub / "candidate.json").exists():
            continue
        try:
            cand = json.loads((sub / "candidate.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        if cand.get("revision_of") == cycle_id:
            r = decorate_card(base, _load_card_raw(base, sub.name, cfg), cfg)
            if r:
                revisions.append({
                    "cycle_id": r.get("cycle_id"), "state": r.get("state"),
                    "pushed_at": r.get("pushed_at"), "candidate_summary": r.get("candidate_summary"),
                })
    if revisions:
        detail["revision_cards"] = revisions
    return detail


# --------------------------------------------------------------------------- #
# 修订候选（C 自定义）
# --------------------------------------------------------------------------- #

def _revision_messages(old_request: Any, cluster: Dict[str, Any],
                       old_candidate: Dict[str, Any], feedback_text: str) -> List[Dict[str, str]]:
    base_user = ""
    try:
        for m in reversed(old_request or []):
            if isinstance(m, dict) and m.get("role") == "user":
                base_user = str(m.get("content") or "")
                break
    except Exception:
        base_user = ""
    if not base_user:
        try:
            base_user = ic.build_diagnosis_request(cluster)[-1]["content"]
        except Exception:
            base_user = "[失败簇] %s" % json.dumps(cluster, ensure_ascii=False)
    system = (
        ic.SYSTEM_PROMPT + "\n"
        "这是对已有候选补丁的修订：必须遵守用户的自定义反馈，输出完整修订后的候选 JSON，"
        "仍然只输出一个严格 JSON 对象，不要 markdown 代码块。"
    )
    prev = {
        k: old_candidate.get(k) for k in (
            "diagnosis", "patch_type", "target", "change", "expected_effect", "risk", "needs_code_change")
    }
    user = "\n".join([
        base_user,
        "",
        "[上一版候选补丁]",
        json.dumps(prev, ensure_ascii=False),
        "",
        "[用户自定义反馈（必须遵守）]",
        str(feedback_text or ""),
        "",
        "[修订要求]",
        "基于上一版候选与用户反馈生成修订候选；保持最小必要改动，字段必须包含：",
        '{"diagnosis":"一句话根因","patch_type":"prompt_note|tool_description|policy_config|eval_case|code_suggestion",'
        '"target":"要改的位置","change":"具体改动内容（最小必要）","expected_effect":"预期效果",'
        '"risk":"风险/副作用","needs_code_change":false}',
    ])
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _create_revision(base: Path, old_cycle_id: str, feedback_text: str, who: str,
                     source: str, cfg: Dict[str, Any],
                     call_fn: Optional[Callable[[str, List[Dict[str, str]]], Dict[str, Any]]] = None,
                     validate_fn: Optional[Callable[[], Dict[str, Any]]] = None
                     ) -> Dict[str, Any]:
    old_dir = _improvements(base) / old_cycle_id
    try:
        cluster = json.loads((old_dir / "cluster.json").read_text(encoding="utf-8"))
        old_cand = json.loads((old_dir / "candidate.json").read_text(encoding="utf-8"))
        old_req_path = old_dir / "request.json"
        old_request = json.loads(old_req_path.read_text(encoding="utf-8")) if old_req_path.exists() else []
    except Exception as exc:
        return {"ok": False, "error": "旧轮次产物读取失败: %s" % exc}

    model_name = cfg.get("model") or ""
    messages = _revision_messages(old_request, cluster, old_cand, feedback_text)
    if call_fn is not None:
        model_response = call_fn(model_name, messages)
    else:
        try:
            timeout = int(ic.load_model_entry(model_name, base).get("timeout") or 120)
        except Exception:
            timeout = 120
        model_response = ic.call_model(model_name, messages, root=base, timeout=timeout, max_tokens=1200)
    if not model_response.get("ok"):
        return {"ok": False, "error": "修订模型调用失败: %s" % (model_response.get("error") or "unknown"),
                "model_response": model_response}
    new_cand = ic.parse_candidate(model_response.get("content") or "")
    if new_cand is None:
        return {"ok": False, "error": "修订模型返回无法解析为候选补丁 JSON",
                "model_response": model_response}

    version = int(old_cand.get("patch_version") or 1) + 1
    new_cand["patch_version"] = version
    new_cand["revision_of"] = old_cycle_id
    new_cand["feedback_text"] = ic._clip(feedback_text, 1000)
    new_cand["status"] = "pending_approval"
    validation = validate_fn() if validate_fn is not None else ic.run_regression(base)
    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    new_cycle_id = ic._new_cycle_id()
    status = "pending_approval" if validation.get("ok") else "validation_failed"
    cycle = {
        "ok": True,
        "cycle_id": new_cycle_id,
        "ts": ts,
        "model": model_name,
        "cluster": cluster,
        "request": messages,
        "model_response": model_response,
        "candidate": new_cand,
        "validation": validation,
        "status": status,
        "revision_of": old_cycle_id,
        "feedback_text": ic._clip(feedback_text, 1000),
    }
    out_dir = ic.save_cycle(cycle, base)
    ic._update_index(base, new_cycle_id, {
        "revision_of": old_cycle_id,
        "patch_version": version,
        "source": source,
        "feedback_text": ic._clip(feedback_text, 1000),
    })
    old_card = _load_card_raw(base, old_cycle_id, cfg) or {}
    old_trigger = old_card.get("trigger") or {}
    revision_trigger = {
        "source": source or old_trigger.get("source") or "manual",
        "cluster": cluster,
        "stats": old_trigger.get("stats") or {},
        "trigger_reasons": [{
            "code": "custom_feedback",
            "text": "用户自定义反馈触发修订（原轮次 %s，patch_version %s → %s）" % (
                old_cycle_id, version - 1, version),
            "value": ic._clip(feedback_text, 200),
            "threshold": 0,
        }],
        "trigger_value": {"previous_cycle_id": old_cycle_id, "patch_version": version},
        "ranking": old_trigger.get("ranking") or {},
    }
    card = build_card(base, cycle, revision_trigger, cfg)
    card["revision_of"] = old_cycle_id
    card["feedback_text"] = ic._clip(feedback_text, 1000)
    card["patch_version"] = version
    (out_dir / "card.json").write_text(json.dumps(card, ensure_ascii=False, indent=2), encoding="utf-8")

    # 旧轮次标记为 custom_feedback + 关联新修订候选
    old_cand["status"] = "custom_feedback"
    old_cand["custom_feedback_text"] = ic._clip(feedback_text, 1000)
    old_cand["custom_feedback_at"] = ts
    old_cand["custom_feedback_by"] = who
    old_cand["revision_cycle_id"] = new_cycle_id
    (old_dir / "candidate.json").write_text(json.dumps(old_cand, ensure_ascii=False, indent=2), encoding="utf-8")
    ic._set_index_status(base, old_cycle_id, "custom_feedback", {
        "custom_feedback_at": ts,
        "revision_cycle_id": new_cycle_id,
    })
    old_card_path = old_dir / "card.json"
    if old_card_path.exists():
        try:
            oc = json.loads(old_card_path.read_text(encoding="utf-8"))
            oc["state"] = "custom_feedback"
            oc["status"] = "custom_feedback"
            oc["state_label"] = STATE_LABELS["custom_feedback"]
            oc["revision_cycle_id"] = new_cycle_id
            oc["feedback_text"] = ic._clip(feedback_text, 1000)
            oc["custom_feedback_at"] = ts
            old_card_path.write_text(json.dumps(oc, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    ic._append_report(old_dir, [
        "",
        "## 自定义反馈与修订（P9）",
        "- 时间：%s；提交人：%s" % (ts, who),
        "- 自定义反馈原文：%s" % ic._clip(feedback_text, 1000),
        "- 修订候选：`%s`（patch_version %s → %s；状态 %s）" % (
            new_cycle_id, version - 1, version, status),
        "- 修订候选离线验证：%s" % ("通过" if validation.get("ok") else "未通过"),
        "",
    ])
    return {
        "ok": True,
        "revision_cycle_id": new_cycle_id,
        "cycle_id": new_cycle_id,
        "status": status,
        "validation_ok": bool(validation.get("ok")),
        "patch_version": version,
        "card": decorate_card(base, card, cfg),
        "model_response": model_response,
    }


# --------------------------------------------------------------------------- #
# 审批决策（幂等 + 三态）
# --------------------------------------------------------------------------- #

def _approval_record(base: Path, cycle_id: str) -> Dict[str, Any]:
    p = _improvements(base) / cycle_id / "approval.json"
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_approval(base: Path, cycle_id: str, record: Dict[str, Any]) -> None:
    p = _improvements(base) / cycle_id / "approval.json"
    p.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")


def _audit_decision(base: Path, rec: Dict[str, Any]) -> None:
    _append_jsonl(_approval_audit_path(base), rec)


def decide_card(root: Optional[Path] = None, cycle_id: str = "", decision: str = "",
                who: str = "local-admin", reason: str = "", text: str = "",
                confirm: bool = False, idempotency_key: str = "",
                decided_via: str = "api", source: str = "",
                review_after_days: Optional[int] = None,
                call_fn: Optional[Callable[[str, List[Dict[str, str]]], Dict[str, Any]]] = None,
                validate_fn: Optional[Callable[[], Dict[str, Any]]] = None,
                reload: bool = True) -> Dict[str, Any]:
    base = _base_dir(root)
    cfg = load_config(base)
    decision = str(decision or "").strip().lower()
    if decision in ("a", "allow", "approve", "允许"):
        decision = "allow"
    elif decision in ("b", "reject", "reject_decision", "不允许"):
        decision = "reject"
    elif decision in ("c", "custom", "feedback", "自定义"):
        decision = "custom"
    if decision not in ("allow", "reject", "custom"):
        return {"ok": False, "error": "decision 必须是 allow / reject / custom"}
    cycle_id = str(cycle_id or "").strip()
    if not cycle_id:
        return {"ok": False, "error": "cycle_id 不能为空"}
    out_dir = _improvements(base) / cycle_id
    if not (out_dir / "candidate.json").exists():
        return {"ok": False, "error": "找不到改进轮次：%s" % cycle_id}
    who = ic._clip(str(who or "local-admin"), 128)
    reason = ic._clip(str(reason or ""), 400)
    text = ic._clip(str(text or ""), 1000)
    idempotency_key = ic._clip(str(idempotency_key or ""), 120)
    if decision == "reject" and not reason:
        reason = "未说明原因（移动端/接口拒绝）"

    with _lock(base):
        card = decorate_card(base, _load_card_raw(base, cycle_id, cfg), cfg)
        if not card:
            return {"ok": False, "error": "找不到卡片：%s" % cycle_id}
        try:
            cand = json.loads((out_dir / "candidate.json").read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "error": "候选读取失败: %s" % exc}
        version = int(cand.get("patch_version") or 1)
        src = str(source or (card.get("trigger") or {}).get("source") or "manual")
        existing = _approval_record(base, cycle_id)
        now_iso = _iso()
        ts = now_iso

        # ---- 幂等：同一决策重复提交（含移动端重复点击/重试）直接返回原结果 ----
        if existing:
            same_decision = existing.get("decision") == decision
            same_feedback = (decision != "custom") or (
                str(existing.get("feedback_text") or "") == text)
            if same_decision and same_feedback:
                rec = {
                    "ts": ts, "who": who, "decision": decision, "reason": reason,
                    "feedback_text": text, "cycle_id": cycle_id, "patch_version": version,
                    "source": src, "decided_via": decided_via,
                    "idempotency_key": idempotency_key or existing.get("idempotency_key") or "",
                    "outcome": "idempotent_replay", "idempotent_replay": True,
                    "revision_cycle_id": existing.get("revision_cycle_id") or "",
                }
                _audit_decision(base, rec)
                fresh = decorate_card(base, _load_card_raw(base, cycle_id, cfg), cfg)
                return {"ok": True, "idempotent": True, "cycle_id": cycle_id,
                        "state": fresh.get("state") if fresh else card.get("state"),
                        "decision": decision, "card": fresh, "revision_cycle_id": existing.get("revision_cycle_id") or "",
                        "message": "该卡片已有相同审批结果，已幂等返回（未重复执行）"}
            if str(cand.get("status") or "") != "pending_approval":
                return {"ok": False, "error": "该卡片已有审批结果（%s），不能改为 %s" % (
                    STATE_LABELS.get(str(cand.get("status")), cand.get("status")), decision),
                    "cycle_id": cycle_id, "state": card.get("state"), "card": card}

        if str(cand.get("status") or "") != "pending_approval":
            return {"ok": False, "error": "候选状态不是 pending_approval：%s" % cand.get("status"),
                    "cycle_id": cycle_id, "state": card.get("state"), "card": card}

        # ---------------- A 允许：二次确认 → apply_cycle ----------------
        if decision == "allow":
            if cfg["approval"].get("allow_requires_confirm", True) and not _as_bool(confirm, False):
                return {"ok": False, "need_confirm": True, "cycle_id": cycle_id,
                        "error": "允许实施需要二次确认（confirm=true）；确认后将写库、回归并绑定观察口径"}
            patch_type = str(cand.get("patch_type") or "")
            if patch_type != "tool_description" or not cand.get("auto_applicable"):
                msg = "暂不支持自动应用 %s 候选（仅 tool_description 可实施）；可拒绝或选择自定义反馈" % patch_type
                _audit_decision(base, {
                    "ts": ts, "who": who, "decision": "allow", "reason": reason,
                    "feedback_text": "", "cycle_id": cycle_id, "patch_version": version,
                    "source": src, "decided_via": decided_via, "idempotency_key": idempotency_key,
                    "outcome": "error", "error": msg,
                })
                return {"ok": False, "cycle_id": cycle_id, "state": card.get("state"), "error": msg}
            obs_cfg = cfg.get("observation") or {}
            res = ic.apply_cycle(
                root=base, cycle_id=cycle_id, reload=reload, validate_fn=validate_fn,
                window_days=int(obs_cfg.get("window_days") or 7),
                min_calls=int(obs_cfg.get("min_calls") or 20),
                worse_pct=float(obs_cfg.get("worse_pct") if obs_cfg.get("worse_pct") is not None else 10.0),
            )
            if not res.get("ok"):
                _audit_decision(base, {
                    "ts": ts, "who": who, "decision": "allow", "reason": reason,
                    "feedback_text": "", "cycle_id": cycle_id, "patch_version": version,
                    "source": src, "decided_via": decided_via, "idempotency_key": idempotency_key,
                    "outcome": "error", "error": res.get("error"),
                })
                return {"ok": False, "cycle_id": cycle_id, "state": card.get("state"),
                        "error": res.get("error") or "应用失败", "detail": res}
            approval = {
                "cycle_id": cycle_id, "decision": "allow", "who": who, "decided_at": ts,
                "reason": reason, "feedback_text": "", "patch_version": version,
                "source": src, "decided_via": decided_via, "idempotency_key": idempotency_key,
                "outcome": "applied", "applied_at": res.get("ts"),
                "observation_due_at": (res.get("observation") or {}).get("due_at"),
            }
            _write_approval(base, cycle_id, approval)
            # 同步卡片状态
            card_path = out_dir / "card.json"
            if card_path.exists():
                try:
                    raw = json.loads(card_path.read_text(encoding="utf-8"))
                except Exception:
                    raw = card
            else:
                raw = card
            raw.update({
                "state": "observing", "status": "observing", "state_label": STATE_LABELS["observing"],
                "decided_at": ts, "decided_by": who, "approval_decision": "allow",
                "applied_at": res.get("ts"),
                "observation": {**(raw.get("observation") or {}), **(res.get("observation") or {})},
            })
            card_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
            _audit_decision(base, dict(approval, ts=ts))
            fresh = decorate_card(base, _load_card_raw(base, cycle_id, cfg), cfg)
            return {"ok": True, "cycle_id": cycle_id, "decision": "allow",
                    "state": fresh.get("state") if fresh else "observing",
                    "card": fresh, "applied": res, "idempotent": False,
                    "message": "已允许并实施；观察口径已绑定，到期自动出报告"}

        # ---------------- B 不允许：reject_cycle ----------------
        if decision == "reject":
            days = int(review_after_days or cfg.get("review_after_days") or 14)
            res = ic.reject_cycle(root=base, cycle_id=cycle_id, reason=reason,
                                  review_after_days=days)
            if not res.get("ok"):
                _audit_decision(base, {
                    "ts": ts, "who": who, "decision": "reject", "reason": reason,
                    "feedback_text": "", "cycle_id": cycle_id, "patch_version": version,
                    "source": src, "decided_via": decided_via, "idempotency_key": idempotency_key,
                    "outcome": "error", "error": res.get("error"),
                })
                return {"ok": False, "cycle_id": cycle_id, "state": card.get("state"),
                        "error": res.get("error") or "拒绝失败"}
            approval = {
                "cycle_id": cycle_id, "decision": "reject", "who": who, "decided_at": ts,
                "reason": reason, "feedback_text": "", "patch_version": version,
                "source": src, "decided_via": decided_via, "idempotency_key": idempotency_key,
                "outcome": "rejected", "review_after": res.get("review_after"),
            }
            _write_approval(base, cycle_id, approval)
            card_path = out_dir / "card.json"
            if card_path.exists():
                try:
                    raw = json.loads(card_path.read_text(encoding="utf-8"))
                except Exception:
                    raw = card
            else:
                raw = card
            raw.update({
                "state": "rejected", "status": "rejected", "state_label": STATE_LABELS["rejected"],
                "decided_at": ts, "decided_by": who, "approval_decision": "reject",
                "rejected_at": res.get("ts"), "reject_reason": reason,
                "review_after": res.get("review_after"),
            })
            card_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
            _audit_decision(base, dict(approval, ts=ts))
            fresh = decorate_card(base, _load_card_raw(base, cycle_id, cfg), cfg)
            return {"ok": True, "cycle_id": cycle_id, "decision": "reject",
                    "state": "rejected", "card": fresh, "review_after": res.get("review_after"),
                    "idempotent": False, "message": "已拒绝；复核日期 %s" % res.get("review_after")}

        # ---------------- C 自定义：生成修订候选 → 重新回归 → 再次推送 ----------------
        if not text:
            return {"ok": False, "cycle_id": cycle_id,
                    "error": "自定义反馈不能为空；请填写你的修改建议"}
        rev = _create_revision(base, cycle_id, text, who, src, cfg,
                               call_fn=call_fn, validate_fn=validate_fn)
        if not rev.get("ok"):
            _audit_decision(base, {
                "ts": ts, "who": who, "decision": "custom", "reason": reason,
                "feedback_text": text, "cycle_id": cycle_id, "patch_version": version,
                "source": src, "decided_via": decided_via, "idempotency_key": idempotency_key,
                "outcome": "error", "error": rev.get("error"),
            })
            return {"ok": False, "cycle_id": cycle_id, "state": card.get("state"),
                    "error": rev.get("error") or "修订失败"}
        new_id = rev["revision_cycle_id"]
        approval = {
            "cycle_id": cycle_id, "decision": "custom", "who": who, "decided_at": ts,
            "reason": reason, "feedback_text": text, "patch_version": version,
            "source": src, "decided_via": decided_via, "idempotency_key": idempotency_key,
            "outcome": "revision_created" if rev.get("validation_ok") else "revision_validation_failed",
            "revision_cycle_id": new_id, "revision_validation_ok": bool(rev.get("validation_ok")),
            "revision_status": rev.get("status"),
        }
        _write_approval(base, cycle_id, approval)
        _audit_decision(base, dict(approval, ts=ts))
        fresh_old = decorate_card(base, _load_card_raw(base, cycle_id, cfg), cfg)
        msg = ("已按自定义反馈生成修订候选 %s 并通过回归，已再次推送待审批" % new_id
               if rev.get("validation_ok") else
               "已生成修订候选 %s，但离线验证未通过（未推送待审批）" % new_id)
        return {"ok": True, "cycle_id": cycle_id, "decision": "custom", "state": "custom_feedback",
                "card": fresh_old, "revision_cycle_id": new_id,
                "revision_status": rev.get("status"), "revision_validation_ok": bool(rev.get("validation_ok")),
                "revision_card": rev.get("card"), "idempotent": False, "message": msg}


# --------------------------------------------------------------------------- #
# 自动运行主流程
# --------------------------------------------------------------------------- #

def _credits_from_response(model_response: Dict[str, Any], estimated: float) -> float:
    usage = (model_response or {}).get("usage") or {}
    for key in ("credit", "original_credit"):
        try:
            v = float(usage.get(key) or 0)
            if v > 0:
                return v
        except Exception:
            pass
    return float(estimated)


def _write_run_files(base: Path, run: Dict[str, Any]) -> None:
    adir = _automation_dir(base)
    try:
        (adir / "last_run.json").write_text(
            json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    lines = [
        "# P9 改进自动化运行报告",
        "",
        "- run_id：`%s`" % run.get("run_id"),
        "- 时间：%s；触发通道：%s" % (run.get("ts"), ", ".join(
            "%s(%s)" % (c.get("channel"), "已运行" if c.get("ran") else "未运行")
            for c in (run.get("channels") or [])) or "-"),
        "- 模型：%s；预算：调用 %s/%s，credits %.4f/%.2f %s" % (
            run.get("model"),
            (run.get("budget") or {}).get("calls_used"),
            (run.get("budget") or {}).get("max_model_calls"),
            float((run.get("budget") or {}).get("credits_used") or 0.0),
            float((run.get("budget") or {}).get("max_credit") or 0.0),
            (run.get("budget") or {}).get("currency") or "USD"),
        "- 到期观察项：自动评估 %s 个" % run.get("due_observations"),
        "",
        "## 通道扫描",
    ]
    for c in run.get("channels") or []:
        lines.append("- %s：%s" % (c.get("channel"), json.dumps(c, ensure_ascii=False)))
    lines += ["", "## 本轮决策（按排序依次处理）"]
    if not run.get("decisions"):
        lines.append("- 无触发簇")
    for d in run.get("decisions") or []:
        lines.append("- `%s` %s/%s → %s%s：%s" % (
            d.get("cluster_id"), d.get("tool"), d.get("error_code"), d.get("decision"),
            ("（%s）" % d.get("cycle_id")) if d.get("cycle_id") else "",
            d.get("reason") or ""))
        reasons = d.get("trigger_reasons") or []
        if reasons:
            lines.append("  - 触发原因：%s" % "；".join(r.get("text") or r.get("code") or "" for r in reasons))
        if d.get("ranking"):
            lines.append("  - 排序分：%s" % json.dumps(d.get("ranking"), ensure_ascii=False))
    lines += ["", "## 已推送待审批卡片"]
    if not run.get("created"):
        lines.append("- 无")
    for c in run.get("created") or []:
        lines.append("- `%s`：%s / %s，状态 %s，验证=%s" % (
            c.get("cycle_id"), c.get("tool"), c.get("error_code"),
            c.get("state"), c.get("validation_ok")))
    lines += ["", "## 排队（预算不足，下一周期优先）"]
    if not run.get("queued"):
        lines.append("- 无")
    for q in run.get("queued") or []:
        lines.append("- `%s` %s/%s（score=%s，原因：%s）" % (
            q.get("cluster_id"), q.get("tool"), q.get("error_code"), q.get("score"), q.get("reason")))
    lines.append("")
    try:
        (adir / "last_report.md").write_text("\n".join(lines), encoding="utf-8")
    except Exception:
        pass


def run_automation(root: Optional[Path] = None, source: str = "auto",
                   force_event: bool = False, force_timer: bool = False,
                   model: Optional[str] = None,
                   call_fn: Optional[Callable[[str, List[Dict[str, str]]], Dict[str, Any]]] = None,
                   validate_fn: Optional[Callable[[], Dict[str, Any]]] = None,
                   now: Optional[float] = None) -> Dict[str, Any]:
    """执行一次自动周期。

    source: auto（事件监听+定时兜底）/ event（强制扫描事件通道）/ timer（定时兜底）/
            manual（接口手动触发，等同 auto 但审计标注 manual）。
    """
    base = _base_dir(root)
    cfg = load_config(base)
    now_f = _now(now)
    if not cfg.get("enabled"):
        return {"ok": True, "disabled": True, "run_id": "", "ts": _iso(now_f),
                "message": "自动改进闭环已禁用（config/improve_automation.json enabled=false）"}
    src = str(source or "auto").strip().lower()
    if src not in ("auto", "event", "timer", "manual"):
        src = "auto"

    with _lock(base):
        state = load_state(base)
        first_init = not bool(state.get("initialized_at"))
        if first_init:
            state["initialized_at"] = _iso(now_f)
            if not state.get("last_timer_run_at"):
                # 首次启动不立即触发定时兜底；下一次到期在 interval_days 之后
                state["last_timer_run_at"] = _iso(now_f)

        # 1) 到期观察项自动出报告（不调模型、不花钱）
        due_obs: List[Any] = []
        try:
            due_obs = ic.evaluate_due_observations(root=base, now=now_f)
        except Exception as exc:
            logger.warning("[automation] 到期观察评估失败: %s", exc)

        ledger = _ledger_rows(base)
        failures = ic.collect_failures(base)
        clusters = ic.cluster_failures(failures, now=now_f)
        existing = existing_cluster_cycles(base)
        sig = ledger_signature(base)

        run_id = "auto-%s-%s" % (
            time.strftime("%Y%m%d-%H%M%S", time.localtime(now_f)), uuid.uuid4().hex[:4])
        channels: List[Dict[str, Any]] = []
        triggers: List[Dict[str, Any]] = []

        event_due = False
        if cfg["event"].get("enabled"):
            if src in ("event", "manual"):
                event_due = True
            elif src == "timer":
                event_due = bool(force_event)
            else:  # auto
                event_due = bool(force_event) or (sig != str(state.get("last_ledger_sig") or ""))
        timer_enabled = bool(cfg["timer"].get("enabled"))
        timer_due = False
        if timer_enabled:
            if src == "timer":
                timer_due = bool(force_timer) or _timer_due(state, cfg, now_f)
            elif src == "manual":
                timer_due = bool(force_timer) or _timer_due(state, cfg, now_f)
            elif src == "auto":
                timer_due = bool(force_timer) or _timer_due(state, cfg, now_f)
            else:
                timer_due = bool(force_timer)

        seen_cluster_ids = set()

        if cfg["event"].get("enabled") and event_due:
            ev_triggers = detect_event_triggers(root=base, cfg=cfg, now=now_f,
                                                ledger=ledger, clusters=clusters)
            channels.append({
                "channel": "event", "ran": True, "triggered": len(ev_triggers),
                "window_calls": cfg["event"]["window_calls"],
                "min_failures": cfg["event"]["min_failures"],
                "failure_rate_threshold": cfg["event"]["failure_rate_threshold"],
                "zscore_threshold": cfg["event"]["zscore_threshold"],
                "ewma_delta_threshold": cfg["event"]["ewma_delta_threshold"],
            })
            for t in ev_triggers:
                # 去掉完整 cluster 里的 samples 之外的重复项无妨；直接保留
                cid = t["cluster"]["cluster_id"]
                if cid not in seen_cluster_ids:
                    triggers.append(t)
                    seen_cluster_ids.add(cid)
            state["last_ledger_sig"] = sig
            state["last_event_scan_at"] = _iso(now_f)
        elif cfg["event"].get("enabled"):
            channels.append({"channel": "event", "ran": False, "reason": "账本未变化（事件监听等待新调用）"})
        else:
            channels.append({"channel": "event", "ran": False, "reason": "event.enabled=false"})

        if timer_enabled and timer_due:
            tm_triggers = detect_timer_triggers(root=base, cfg=cfg, now=now_f,
                                                ledger=ledger, clusters=clusters)
            channels.append({
                "channel": "timer", "ran": True, "scanned": len(clusters),
                "triggered": len(tm_triggers),
                "interval_days": cfg["timer"]["interval_days"],
            })
            for t in tm_triggers:
                cid = t["cluster"]["cluster_id"]
                if cid not in seen_cluster_ids:
                    triggers.append(t)
                    seen_cluster_ids.add(cid)
                else:
                    for x in triggers:
                        if x["cluster"]["cluster_id"] == cid:
                            x.setdefault("also_channels", []).append("timer")
            state["last_timer_run_at"] = _iso(now_f)
        elif timer_enabled:
            last_ts = _parse_ts(state.get("last_timer_run_at"))
            next_due = _iso(last_ts + float(cfg["timer"]["interval_days"]) * 86400.0) if last_ts else ""
            channels.append({"channel": "timer", "ran": False, "reason": "未到定时兜底时间",
                             "next_due_at": next_due})
        else:
            channels.append({"channel": "timer", "ran": False, "reason": "timer.enabled=false"})

        # 上一周期预算不足排队的簇，本轮优先补跑
        queued_prev = state.get("queue") or []
        cluster_by_id = {c["cluster_id"]: c for c in clusters}
        if queued_prev:
            queued_ids = set()
            for q in queued_prev:
                cid = str(q.get("cluster_id") or "")
                if not cid or cid in seen_cluster_ids or cid in queued_ids:
                    continue
                cluster = cluster_by_id.get(cid)
                if cluster is None:
                    continue
                # 重新计算统计，但保留原触发通道与原因
                old = copy.deepcopy(q)
                old["cluster"] = cluster
                old["queued_from"] = q.get("queued_from") or "previous_run"
                old["stats"] = _cluster_stats(ledger, cluster, cfg,
                                              mode="timer" if old.get("source") == "timer" else "event")
                old["source"] = old.get("source") or "event"
                old["score"] = old.get("score") or old["stats"]["score"]
                old["ranking"] = old.get("ranking") or {
                    "failure_frequency": old["stats"]["frequency"],
                    "impact": old["stats"]["impact"],
                    "confidence": old["stats"]["confidence"],
                    "score": old["stats"]["score"],
                }
                triggers.append(old)
                seen_cluster_ids.add(cid)
                queued_ids.add(cid)
        state["queue"] = []

        bcfg = cfg.get("budget") or {}
        max_calls = int(bcfg.get("max_model_calls_per_cycle") or 0)
        max_credit = float(bcfg.get("max_credit_per_cycle") or 0.0)
        est_credit = float(bcfg.get("estimated_credits_per_call") or 0.0)
        calls_used = 0
        credits_used = 0.0
        created: List[Dict[str, Any]] = []
        decisions: List[Dict[str, Any]] = []
        queued_out: List[Dict[str, Any]] = []
        audit_records: List[Dict[str, Any]] = []
        model_name = str(model or cfg.get("model") or "")

        def _audit_decision_line(trigger: Dict[str, Any], decision: str, reason: str,
                                 cycle_id: str = "", extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            cluster = trigger.get("cluster") or {}
            rec = {
                "ts": _iso(now_f), "run_id": run_id, "channel": trigger.get("source") or "events",
                "trigger_source": trigger.get("source") or "events",
                "source": trigger.get("source") or "events",
                "cluster_id": cluster.get("cluster_id"),
                "tool": cluster.get("tool"),
                "error_code": cluster.get("error_code"),
                "trigger_reasons": trigger.get("trigger_reasons") or [],
                "trigger_value": trigger.get("trigger_value") or {},
                "trigger_reason_text": "；".join(
                    str(r.get("text") or r.get("code") or "") for r in (trigger.get("trigger_reasons") or [])),
                "ranking": trigger.get("ranking") or {},
                "decision": decision, "reason": reason, "cycle_id": cycle_id,
                "budget": {
                    "calls_used": calls_used, "max_model_calls": max_calls,
                    "credits_used": round(credits_used, 6), "max_credit": max_credit,
                    "currency": bcfg.get("currency") or "USD",
                },
                "queued_from": trigger.get("queued_from") or "",
            }
            if extra:
                rec.update(extra)
            audit_records.append(rec)
            return rec

        def _queue_trigger(trigger: Dict[str, Any], reason: str) -> None:
            q = copy.deepcopy(trigger)
            q["cluster"] = {k: v for k, v in (q.get("cluster") or {}).items() if k != "samples"}
            q["queued_from"] = run_id
            q["queued_reason"] = reason
            queued_out.append(q)
            decisions.append({
                "cluster_id": q["cluster"].get("cluster_id"), "tool": q["cluster"].get("tool"),
                "error_code": q["cluster"].get("error_code"), "decision": "budget_exhausted",
                "reason": reason, "cycle_id": "", "trigger_reasons": q.get("trigger_reasons"),
                "ranking": q.get("ranking"),
            })
            _audit_decision_line(q, "budget_exhausted", reason)

        # 先剔除被“活跃轮次 / 未到复核日 / 冷却期”阻塞的簇，再按排序取 Top-K；
        # 否则已实施/已拒绝的高分簇会把真正可处理的簇挤出 Top-K。
        eligible: List[Dict[str, Any]] = []
        for t in triggers:
            cid = str((t.get("cluster") or {}).get("cluster_id") or "")
            blocked, breason = _is_blocked(cid, base, cfg, state, now_f, existing)
            if blocked:
                decisions.append({
                    "cluster_id": cid, "tool": (t.get("cluster") or {}).get("tool"),
                    "error_code": (t.get("cluster") or {}).get("error_code"),
                    "decision": "skipped_blocked", "reason": breason, "cycle_id": "",
                    "trigger_reasons": t.get("trigger_reasons"), "ranking": t.get("ranking"),
                })
                _audit_decision_line(t, "skipped_blocked", breason)
                continue
            eligible.append(t)

        eligible.sort(key=lambda t: (-float(t.get("score") or 0),
                                     -int(t["cluster"].get("count") or 0),
                                     str(t["cluster"].get("tool") or "")))
        top_k = int(cfg.get("top_k") or 3)
        selected = eligible[:top_k]
        overflow = eligible[top_k:]

        # Top-K 之外的合格触发簇进入排队（不调模型），下一周期优先
        for t in overflow:
            _queue_trigger(t, "超过 top_k=%s，排队到下一周期" % top_k)

        for trigger in selected:
            cluster = trigger.get("cluster") or {}
            cid = str(cluster.get("cluster_id") or "")
            tool = str(cluster.get("tool") or "")
            code = str(cluster.get("error_code") or "")
            if calls_used >= max_calls or (max_credit <= 0.0) or (
                    credits_used + est_credit > max_credit + 1e-9):
                reason = "预算不足：calls %d/%d，credits %.4f+%.4f>%.4f" % (
                    calls_used, max_calls, credits_used, est_credit, max_credit)
                _queue_trigger(trigger, reason)
                continue

            cycle = ic.run_cycle(root=base, cluster_id=cid, model=model_name,
                                 call_fn=call_fn, validate_fn=validate_fn)
            calls_used += 1
            credits = _credits_from_response(cycle.get("model_response") or {}, est_credit)
            credits_used = round(credits_used + credits, 6)
            if cycle.get("ok"):
                card = build_card(base, cycle, trigger, cfg)
                out_dir = Path(cycle["report_dir"])
                card["trigger"]["run_id"] = run_id
                card["trigger"]["channel"] = trigger.get("source") or "event"
                (out_dir / "card.json").write_text(
                    json.dumps(card, ensure_ascii=False, indent=2), encoding="utf-8")
                # 冷却期
                cooldown_until = _iso(now_f + float(cfg["cooldown_minutes"]) * 60.0)
                state.setdefault("cooldowns", {})[cid] = cooldown_until
                existing.setdefault(cid, []).append({
                    "cycle_id": cycle["cycle_id"], "status": cycle.get("status"),
                    "review_after": "", "rejected_at": "",
                })
                status = cycle.get("status")
                decision_name = "candidate_created" if status == "pending_approval" else "validation_failed"
                created_item = {
                    "cycle_id": cycle["cycle_id"], "tool": tool, "error_code": code,
                    "state": status, "validation_ok": bool((cycle.get("validation") or {}).get("ok")),
                    "score": trigger.get("score"), "card": card,
                    "report_dir": str(out_dir),
                }
                created.append(created_item)
                reason = ("已生成候选并通过离线验证，推送待审批卡片；冷却至 %s" % cooldown_until
                          if status == "pending_approval" else "候选生成但离线验证未通过，未推送待审批")
                decisions.append({
                    "cluster_id": cid, "tool": tool, "error_code": code,
                    "decision": decision_name, "reason": reason, "cycle_id": cycle["cycle_id"],
                    "trigger_reasons": trigger.get("trigger_reasons"), "ranking": trigger.get("ranking"),
                })
                _audit_decision_line(trigger, decision_name, reason, cycle_id=cycle["cycle_id"], extra={
                    "validation_ok": bool((cycle.get("validation") or {}).get("ok")),
                    "usage": ((cycle.get("model_response") or {}).get("usage") or {}),
                    "credits": credits, "cooldown_until": cooldown_until,
                })
            else:
                cooldown_until = _iso(now_f + float(cfg["cooldown_minutes"]) * 60.0)
                state.setdefault("cooldowns", {})[cid] = cooldown_until
                err = str(cycle.get("error") or "模型调用/解析失败")
                decisions.append({
                    "cluster_id": cid, "tool": tool, "error_code": code,
                    "decision": "model_failed", "reason": err, "cycle_id": "",
                    "trigger_reasons": trigger.get("trigger_reasons"), "ranking": trigger.get("ranking"),
                })
                _audit_decision_line(trigger, "model_failed", err, extra={
                    "usage": ((cycle.get("model_response") or {}).get("usage") or {}),
                    "credits": credits, "cooldown_until": cooldown_until,
                })

        state["queue"] = queued_out
        state["last_check_at"] = _iso(now_f)
        budget_summary = {
            "calls_used": calls_used, "max_model_calls": max_calls,
            "credits_used": round(credits_used, 6), "max_credit": max_credit,
            "estimated_credits_per_call": est_credit,
            "currency": bcfg.get("currency") or "USD",
        }
        run = {
            "ok": True, "run_id": run_id, "ts": _iso(now_f), "source": src,
            "model": model_name, "channels": channels, "budget": budget_summary,
            "due_observations": len(due_obs or []),
            "created": [{
                "cycle_id": c["cycle_id"], "tool": c["tool"], "error_code": c["error_code"],
                "state": c["state"], "validation_ok": c["validation_ok"],
                "score": c["score"], "pushed_at": c["card"].get("pushed_at"),
                "candidate_summary": c["card"].get("candidate_summary"),
            } for c in created],
            "queued": [{
                "cluster_id": q["cluster"].get("cluster_id"), "tool": q["cluster"].get("tool"),
                "error_code": q["cluster"].get("error_code"), "score": q.get("score"),
                "reason": q.get("queued_reason"), "source": q.get("source"),
            } for q in queued_out],
            "decisions": decisions,
            "audit_count": len(audit_records),
        }
        state["last_run"] = run
        save_state(state, base)
        for rec in audit_records:
            _append_jsonl(_automation_audit_path(base), rec)
        _write_run_files(base, run)
        return run


# --------------------------------------------------------------------------- #
# 状态 / 审计查询
# --------------------------------------------------------------------------- #

def automation_status(root: Optional[Path] = None) -> Dict[str, Any]:
    base = _base_dir(root)
    cfg = load_config(base)
    state = load_state(base)
    cards = list_cards(base, limit=500)
    pending = [c for c in cards if c.get("state") == "pending_approval"]
    task = _worker_task
    worker_running = bool(task is not None and not task.done())
    last_timer = state.get("last_timer_run_at")
    last_ts = _parse_ts(last_timer)
    next_timer = _iso(last_ts + float(cfg["timer"]["interval_days"]) * 86400.0) if last_ts else ""
    return {
        "ok": True,
        "ts": _iso(),
        "enabled": bool(cfg.get("enabled")),
        "model": cfg.get("model"),
        "worker_running": worker_running,
        "pending_count": len(pending),
        "total_cards": len(cards),
        "config": cfg,
        "state": {
            "initialized_at": state.get("initialized_at"),
            "last_check_at": state.get("last_check_at"),
            "last_event_scan_at": state.get("last_event_scan_at"),
            "last_timer_run_at": last_timer,
            "next_timer_due_at": next_timer,
            "cooldowns": state.get("cooldowns") or {},
            "queue_size": len(state.get("queue") or []),
            "queue": [{
                "cluster_id": q.get("cluster", {}).get("cluster_id"),
                "tool": q.get("cluster", {}).get("tool"),
                "error_code": q.get("cluster", {}).get("error_code"),
                "source": q.get("source"),
            } for q in (state.get("queue") or [])],
        },
        "budget": cfg.get("budget"),
        "last_run": state.get("last_run") or {},
        "audit_tail": _read_jsonl(_automation_audit_path(base))[-10:],
        "approval_tail": _read_jsonl(_approval_audit_path(base))[-10:],
    }


def audit_tail(root: Optional[Path] = None, limit: int = 50) -> Dict[str, Any]:
    base = _base_dir(root)
    try:
        limit = max(1, min(int(limit), 500))
    except Exception:
        limit = 50
    auto_rows = _read_jsonl(_automation_audit_path(base))[-limit:]
    approval_rows = _read_jsonl(_approval_audit_path(base))[-limit:]
    return {"ok": True, "ts": _iso(), "limit": limit,
            "automation": auto_rows, "approvals": approval_rows}


# --------------------------------------------------------------------------- #
# 后台循环（由 dz.py 启动）
# --------------------------------------------------------------------------- #

def start_background_loop(loop=None):
    """在 dz.py 的启动钩子里调用一次：文件账本变化即事件扫描 + 定时兜底。"""
    global _worker_task
    try:
        import asyncio
    except Exception:
        return None
    if _worker_task is not None and not _worker_task.done():
        return _worker_task
    try:
        loop = loop or asyncio.get_running_loop()
    except RuntimeError:
        return None

    async def _runner():
        logger.info("[automation] P9 自动改进循环已启动")
        while True:
            try:
                cfg = load_config()
                interval = max(5, int((cfg.get("event") or {}).get("event_check_seconds") or 15))
                if cfg.get("enabled"):
                    try:
                        await asyncio.to_thread(run_automation, None, "auto", False, False,
                                                None, None, None)
                    except Exception as exc:  # noqa: BLE001
                        logger.error("[automation] 自动周期异常: %s", exc, exc_info=True)
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.error("[automation] 循环异常: %s", exc, exc_info=True)
                await asyncio.sleep(30)

    _worker_task = loop.create_task(_runner())
    return _worker_task


def stop_background_loop() -> None:
    global _worker_task
    try:
        if _worker_task is not None and not _worker_task.done():
            _worker_task.cancel()
    except Exception:
        pass
    _worker_task = None