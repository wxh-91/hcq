# -*- coding: utf-8 -*-
"""追加式证据账本（哈希链）与结果记录。

- 审计/门禁/审批/长任务控制/Skill 升级/插件停用都写入同一账本，可按 trace/turn/task 关联。
- 只追加，不提供删除接口；写入前做键名与文本脱敏，凭证不落明文。
- 旧记录只追加新字段，不改变既有字段语义，保证向后可读。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

try:  # Linux/WSL
    import fcntl  # type: ignore
except Exception:  # pragma: no cover
    fcntl = None

_ROOT_DEFAULT = Path(__file__).resolve().parent.parent
_SECRET_KEY_RE = re.compile(r"(?i)(token|secret|password|passwd|api[_-]?key|authorization|cookie|credential|private[_-]?key)")
_SECRET_TEXT_RE = re.compile(
    r"(?i)(sk-[A-Za-z0-9_-]{8,}|bearer\s+[A-Za-z0-9._~+/=-]{8,}|"
    r"(?:token|secret|password|passwd|api[_-]?key)\s*[:=]\s*[^\s,;\"']{4,})"
)
MAX_TEXT = 800


def _root(root: Optional[Any] = None) -> Path:
    if root is not None:
        return Path(root)
    env = os.environ.get("PROJECT_ROOT")
    return Path(env) if env else _ROOT_DEFAULT


def governance_dir(root: Optional[Any] = None) -> Path:
    path = _root(root) / "workspace" / "governance"
    path.mkdir(parents=True, exist_ok=True)
    return path


def evidence_path(root: Optional[Any] = None) -> Path:
    return governance_dir(root) / "evidence.jsonl"


def redact(value: Any, *, depth: int = 0) -> Any:
    if depth > 4:
        return "…"
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if _SECRET_KEY_RE.search(str(k)):
                out[str(k)] = "***"
            else:
                out[str(k)] = redact(v, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(v, depth=depth + 1) for v in list(value)[:40]]
    if isinstance(value, str):
        text = _SECRET_TEXT_RE.sub("***", value)
        return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "…"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:MAX_TEXT]


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _last_record(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            back = min(size, 128 * 1024)
            fh.seek(size - back)
            chunk = fh.read().decode("utf-8", errors="replace")
        lines = [ln for ln in chunk.splitlines() if ln.strip()]
        for ln in reversed(lines):
            try:
                rec = json.loads(ln)
                if isinstance(rec, dict) and rec.get("hash"):
                    return rec
            except Exception:
                continue
    except Exception:
        return None
    return None


def append_event(*, kind: str, action: str, actor: str = "", capability: str = "",
                 decision: str = "", reason: str = "", task_id: str = "", turn_id: str = "",
                 meta: Optional[Dict[str, Any]] = None, root: Optional[Any] = None) -> Dict[str, Any]:
    """追加一条证据并返回完整记录。seq 连续，prev_hash 串联。"""
    path = evidence_path(root)
    lock_path = path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        if fcntl is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            last = _last_record(path)
            seq = int((last or {}).get("seq") or 0) + 1
            prev_hash = str((last or {}).get("hash") or "GENESIS")
            record: Dict[str, Any] = {
                "seq": seq,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "ts_epoch": round(time.time(), 3),
                "kind": str(kind or "event"),
                "action": str(action or ""),
                "actor": str(actor or "")[:128],
                "capability": str(capability or "")[:160],
                "decision": str(decision or "")[:64],
                "reason": str(reason or "")[:400],
                "task_id": str(task_id or "")[:128],
                "turn_id": str(turn_id or "")[:128],
                "meta": redact(meta or {}),
                "prev_hash": prev_hash,
            }
            body = _canonical(record)
            record["hash"] = hashlib.sha256((prev_hash + "|" + body).encode("utf-8")).hexdigest()
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            return record
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass


def tail(limit: int = 50, root: Optional[Any] = None, *, kind: str = "") -> List[Dict[str, Any]]:
    path = evidence_path(root)
    if not path.exists():
        return []
    rows: List[dict] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if kind and rec.get("kind") != kind:
                    continue
                rows.append(rec)
    except OSError:
        return []
    limit = max(1, min(int(limit or 50), 1000))
    return rows[-limit:]


def verify_chain(root: Optional[Any] = None) -> Dict[str, Any]:
    path = evidence_path(root)
    if not path.exists():
        return {"ok": True, "count": 0, "broken_at": None}
    prev = "GENESIS"
    count = 0
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                count += 1
                try:
                    rec = json.loads(line)
                except Exception:
                    return {"ok": False, "count": count, "broken_at": count, "error": "invalid_json"}
                if rec.get("seq") != count or rec.get("prev_hash") != prev:
                    return {"ok": False, "count": count, "broken_at": count, "error": "chain_mismatch"}
                claimed = rec.pop("hash", None)
                body = _canonical(rec)
                expect = hashlib.sha256((prev + "|" + body).encode("utf-8")).hexdigest()
                if claimed != expect:
                    return {"ok": False, "count": count, "broken_at": count, "error": "hash_mismatch"}
                prev = str(claimed)
    except OSError as exc:
        return {"ok": False, "count": count, "broken_at": count, "error": str(exc)[:120]}
    return {"ok": True, "count": count, "broken_at": None}


def record_outcome(*, tool_name: str, status: str, elapsed_ms: float, error_code: str = "",
                   actor: str = "", task_id: str = "", turn_id: str = "",
                   root: Optional[Any] = None) -> Dict[str, Any]:
    return append_event(
        kind="outcome", action="tool_execute", actor=actor, capability="tool:%s" % tool_name,
        decision=str(status or "")[:16], reason=str(error_code or "")[:120], task_id=task_id,
        turn_id=turn_id, meta={"status": str(status or ""), "elapsed_ms": round(float(elapsed_ms), 2),
                              "error_code": str(error_code or "")[:80]}, root=root,
    )
