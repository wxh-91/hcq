# -*- coding: utf-8 -*-
"""持久证据上的最小持续服务目标（SLO）评估与告警事件。

样本不足时明确返回 insufficient_samples，不能当作“健康/已治理”。
告警写入同一证据账本（kind=alert），可选通过 HCQ_ALERT_WEBHOOK 派发最小 JSON。
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from .evidence import append_event, governance_dir, tail

DEFAULT_SLO = {
    "enabled": True,
    "window": 300,
    "min_samples": 20,
    "tool_success_rate_min": 0.90,
    "p95_latency_ms_max": 30000.0,
    "gate_deny_rate_max": 0.25,
    "alert_cooldown_seconds": 300,
}


def load_slo_config(root: Optional[Any] = None) -> Dict[str, Any]:
    cfg = dict(DEFAULT_SLO)
    base = Path(root) if root is not None else Path(os.environ.get("PROJECT_ROOT") or Path(__file__).resolve().parent.parent)
    try:
        data = json.loads((base / "config" / "governance.json").read_text(encoding="utf-8"))
        slo = data.get("slo") if isinstance(data, dict) else None
        if isinstance(slo, dict):
            for k in DEFAULT_SLO:
                if k in slo:
                    cfg[k] = slo[k]
    except Exception:
        pass
    return cfg


def _p95(values: List[float]) -> float:
    if not values:
        return 0.0
    vals = sorted(values)
    idx = max(0, min(len(vals) - 1, int(round(0.95 * (len(vals) - 1)))))
    return float(vals[idx])


def _maybe_alert(record: Dict[str, Any], cfg: Dict[str, Any], root: Optional[Any]) -> bool:
    state_path = governance_dir(root) / "slo_alert_state.json"
    now = time.time()
    try:
        last = float((json.loads(state_path.read_text(encoding="utf-8")) or {}).get("last_alert_epoch") or 0)
    except Exception:
        last = 0.0
    if now - last < float(cfg.get("alert_cooldown_seconds") or 300):
        return False
    ev = append_event(kind="alert", action="slo_breach", actor="slo_evaluator",
                      capability="platform:runtime", decision="alert",
                      reason="; ".join(record.get("breaches") or []),
                      meta=record, root=root)
    try:
        state_path.write_text(json.dumps({"last_alert_epoch": now, "evidence_seq": ev.get("seq")},
                                         ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    webhook = str(os.environ.get("HCQ_ALERT_WEBHOOK") or "").strip()
    if webhook.startswith(("http://", "https://")):
        try:
            req = urllib.request.Request(
                webhook, data=json.dumps({"kind": "hcq_slo_alert", "record": record},
                                         ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=3) as resp:  # noqa: S310 (显式配置的 webhook)
                resp.read(1024)
        except Exception:
            pass
    return True


def evaluate_slo(root: Optional[Any] = None) -> Dict[str, Any]:
    cfg = load_slo_config(root)
    window = max(1, min(int(cfg.get("window") or 300), 1000))
    min_samples = max(1, int(cfg.get("min_samples") or 20))
    records = tail(1000, root=root)
    outcomes = [r for r in records if r.get("kind") == "outcome"][-window:]
    gates = [r for r in records if r.get("kind") == "gate_decision"][-window:]
    statuses = [str((r.get("meta") or {}).get("status") or r.get("decision") or "") for r in outcomes]
    latencies = []
    for r in outcomes:
        try:
            latencies.append(float((r.get("meta") or {}).get("elapsed_ms") or 0.0))
        except Exception:
            pass
    success_rate = (sum(1 for s in statuses if s == "success") / len(statuses)) if statuses else None
    p95 = _p95(latencies)
    deny_rate = (sum(1 for r in gates if r.get("decision") == "deny") / len(gates)) if gates else None
    result: Dict[str, Any] = {
        "ok": True,
        "config": cfg,
        "samples": {"outcomes": len(outcomes), "gate_decisions": len(gates), "min_required": min_samples},
        "metrics": {"tool_success_rate": round(success_rate, 4) if success_rate is not None else None,
                    "p95_latency_ms": round(p95, 2) if outcomes else None,
                    "gate_deny_rate": round(deny_rate, 4) if deny_rate is not None else None},
        "status": "evaluated",
        "breaches": [],
        "sample_sufficient": len(outcomes) >= min_samples,
    }
    if len(outcomes) < min_samples:
        result["status"] = "insufficient_samples"
        result["note"] = "样本不足，不能当作有效结论，也不触发告警"
        return result
    breaches = []
    if success_rate is not None and success_rate < float(cfg.get("tool_success_rate_min") or 0):
        breaches.append("tool_success_rate %.3f < %.3f" % (success_rate, float(cfg["tool_success_rate_min"])))
    if p95 > float(cfg.get("p95_latency_ms_max") or 0):
        breaches.append("p95_latency_ms %.1f > %.1f" % (p95, float(cfg["p95_latency_ms_max"])))
    if deny_rate is not None and deny_rate > float(cfg.get("gate_deny_rate_max") or 0):
        breaches.append("gate_deny_rate %.3f > %.3f" % (deny_rate, float(cfg["gate_deny_rate_max"])))
    result["breaches"] = breaches
    result["status"] = "breach" if breaches else "ok"
    if breaches:
        result["alert_emitted"] = _maybe_alert(result, cfg, root)
    return result