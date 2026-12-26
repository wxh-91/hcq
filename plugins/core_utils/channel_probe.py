# -*- coding: utf-8 -*-
"""渠道探针：识别同一个模型名后面是否挂着「被商家包了一层系统前缀」的渠道。

背景（2026-12-15 实测）：
    同一个 gpt-6.2-sol 模型，短提示词 "ping" 的 prompt_tokens 会在
    111 / 443 / 448 / 497 之间跳。111 与本地估算吻合；443+ 则是上游被注入了
    约 300~450 token 的隐藏系统前缀，且几乎全部命中缓存（cached_tokens≈prompt）。

判定只看 usage 与本地估算的差值，不依赖任何厂商私有字段：
    overhead = prompt_tokens - est_prompt_tokens
    - overhead >= 300                      -> wrapped（包装渠道）
    - -80 <= overhead < 300                -> raw（裸渠道）
    - 其它                                  -> unknown

统计结果写到 workspace/channel_stats.json，供网关 /v1/models 挂到模型条目上，
也方便蒸馏采样时直接把 wrapped 样本剔掉。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_ROOT = Path(os.environ.get("PROJECT_ROOT") or Path(__file__).resolve().parents[2])
STATS_PATH = Path(os.environ.get("HCQ_CHANNEL_STATS") or (_ROOT / "workspace" / "channel_stats.json"))

WRAPPED_OVERHEAD = 300      # 超过这么多 token 的差额，判定被注入前缀
RAW_TOLERANCE = 80          # 估算误差容忍带

_LOCK = threading.Lock()
_CACHE: Dict[str, Any] = {"mtime": None, "data": {}}


def _as_int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def classify(usage: Optional[dict], est_prompt: int) -> Dict[str, Any]:
    """根据一次真实响应的 usage 判定渠道类型。"""
    usage = usage if isinstance(usage, dict) else {}
    prompt = _as_int(usage.get("prompt_tokens"))
    cached = _as_int((usage.get("prompt_tokens_details") or {}).get("cached_tokens"))
    est = max(_as_int(est_prompt), 0)
    if prompt <= 0:
        return {"kind": "unknown", "prompt": 0, "cached": 0, "est": est, "overhead": 0}

    overhead = prompt - est
    if overhead >= WRAPPED_OVERHEAD:
        kind = "wrapped"
    elif overhead >= -RAW_TOLERANCE:
        kind = "raw"
    else:
        # prompt 明显小于本地估算：多半是上游用了不同的分词器，不硬判
        kind = "unknown"
    return {
        "kind": kind,
        "prompt": prompt,
        "cached": cached,
        "est": est,
        "overhead": overhead,
        "cached_ratio": round(cached / prompt, 3) if prompt else 0.0,
    }


def _read() -> dict:
    try:
        return json.loads(STATS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write(data: dict) -> None:
    try:
        STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATS_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, STATS_PATH)
    except Exception as exc:  # 统计失败不能影响主链路
        logger.debug("[channel] 写入统计失败: %s", exc)


def record(model_id: str, upstream_model: str, usage: Optional[dict], est_prompt: int) -> Optional[dict]:
    """记录一次渠道探针结果（线程安全、失败静默）。"""
    try:
        info = classify(usage, est_prompt)
        kind = info["kind"]
        with _LOCK:
            data = _read()
            entry = data.get(model_id) or {"wrapped": 0, "raw": 0, "unknown": 0}
            entry[kind] = _as_int(entry.get(kind)) + 1
            entry.update({
                "last": kind,
                "last_prompt": info["prompt"],
                "last_est": info["est"],
                "last_cached": info["cached"],
                "last_overhead": info["overhead"],
                "upstream": upstream_model,
                "updated": int(time.time()),
            })
            data[model_id] = entry
            _write(data)
            _CACHE["mtime"] = None
        logger.info(
            "[channel] model=%s upstream=%s kind=%s prompt=%d est=%d overhead=%d cached=%d",
            model_id, upstream_model, kind, info["prompt"], info["est"], info["overhead"], info["cached"],
        )
        return info
    except Exception as exc:
        logger.debug("[channel] 探针异常: %s", exc)
        return None


def snapshot() -> Dict[str, dict]:
    """读取全部模型的渠道统计（带 mtime 缓存）。"""
    try:
        mtime = STATS_PATH.stat().st_mtime_ns
    except OSError:
        return {}
    if _CACHE.get("mtime") == mtime and _CACHE.get("data"):
        return _CACHE["data"]
    data = _read()
    if not isinstance(data, dict):
        return {}
    _CACHE["mtime"] = mtime
    _CACHE["data"] = data
    return data


def note_for(model_id: str) -> str:
    """给前端用的一句话标签：包3裸2（包装样本/裸渠道样本）；无样本返回空串。"""
    entry = (snapshot().get(model_id) or {})
    wrapped = _as_int(entry.get("wrapped"))
    raw = _as_int(entry.get("raw"))
    if wrapped == 0 and raw == 0:
        return ""
    return f"包{wrapped}裸{raw}"