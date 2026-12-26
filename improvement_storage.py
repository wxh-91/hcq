# -*- coding: utf-8 -*-
"""P9 自动改进引擎存储/配置基础层（2026-12-26 从 improvement_automation.py 拆出）。

职责：路径与时间工具、配置类型转换、跨进程文件锁、状态读写、JSONL 审计与账本签名。
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import improvement_center as ic

_source_lock = threading.RLock()


def _root(root: Optional[Path] = None) -> Path:
    return Path(root).resolve() if root is not None else Path(__file__).resolve().parent


def _base_dir(root: Optional[Path] = None) -> Path:
    return _root(root)


def _improvements(base: Path) -> Path:
    return ic.improvements_dir(base)


def _automation_dir(base: Path) -> Path:
    p = _improvements(base) / "automation"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _config_path(base: Path) -> Path:
    return base / "config" / "improve_automation.json"


def _now(now: Optional[float] = None) -> float:
    return float(now) if now is not None else time.time()


def _iso(now: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(_now(now)))


def _fmt_minute(ts: Any) -> str:
    s = str(ts or "").strip()
    if not s:
        return _iso()[:16].replace("T", " ")
    s = s.replace("T", " ")
    return s[:16]


def _parse_ts(value: Any) -> float:
    s = str(value or "").strip()
    if not s:
        return 0.0
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    if not isinstance(patch, dict):
        return out
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _as_bool(v: Any, default: bool) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _as_int(v: Any, default: int, minimum: int = 0) -> int:
    try:
        x = int(v)
    except Exception:
        x = default
    return max(minimum, x)


def _as_float(v: Any, default: float, minimum: float = 0.0) -> float:
    try:
        x = float(v)
    except Exception:
        x = default
    return max(minimum, x)


@contextmanager
def _lock(base: Path):
    """进程内 + 跨进程（CLI/后台）互斥，避免同一轮被并发触发两次。"""
    with _source_lock:
        fh = None
        try:
            lock_path = _improvements(base) / ".automation.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(lock_path, "a+", encoding="utf-8")
            try:
                import fcntl  # type: ignore
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            except Exception:
                pass
            yield
        finally:
            if fh is not None:
                try:
                    import fcntl  # type: ignore
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                fh.close()


def _state_path(base: Path) -> Path:
    return _automation_dir(base) / "state.json"


def load_state(root: Optional[Path] = None) -> Dict[str, Any]:
    base = _base_dir(root)
    defaults: Dict[str, Any] = {
        "version": 1,
        "initialized_at": "",
        "last_ledger_sig": "",
        "last_check_at": "",
        "last_event_scan_at": "",
        "last_timer_run_at": "",
        "cooldowns": {},
        "queue": [],
        "last_run": {},
    }
    path = _state_path(base)
    try:
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                defaults.update(raw)
    except Exception:
        pass
    if not isinstance(defaults.get("cooldowns"), dict):
        defaults["cooldowns"] = {}
    if not isinstance(defaults.get("queue"), list):
        defaults["queue"] = []
    return defaults


def save_state(state: Dict[str, Any], root: Optional[Path] = None) -> None:
    base = _base_dir(root)
    path = _state_path(base)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    return ic.load_jsonl(path)


def _automation_audit_path(base: Path) -> Path:
    return _automation_dir(base) / "audit.jsonl"


def _approval_audit_path(base: Path) -> Path:
    return _improvements(base) / "approval_audit.jsonl"


def ledger_signature(root: Optional[Path] = None) -> str:
    base = _base_dir(root)
    path = base / "workspace" / "tool_ledger.jsonl"
    try:
        st = path.stat()
        return "%d:%d" % (int(st.st_size), int(st.st_mtime_ns))
    except OSError:
        return "missing"


def _ledger_rows(base: Path) -> List[Dict[str, Any]]:
    return ic.load_jsonl(base / "workspace" / "tool_ledger.jsonl")
