# -*- coding: utf-8 -*-
"""P5 文件快照与回滚。

写文件类工具在真正执行前，把目标文件原样复制到
``workspace/snapshots/<turn_id>/<sha>``，并在同目录 ``index.jsonl`` 追加记录：

- ``snapshot``：执行前（tool / args / target / backup / existed / ts）
- ``after``：执行后的文件哈希，用来发现“快照之后用户又改过文件”
- ``restore``：恢复结果（restored / removed / skipped）

回滚按相反顺序恢复，不依赖模型记忆。快照默认保留 7 天，由 ``task_scope``
的回收路径顺带清理。这里只保护经正式工具入口、且能解析出目标文件的写入；
Shell、数据库、外部请求不在回滚范围内。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Dict, List, Optional

FILE_MUTATION_TOOLS = {
    "write_file", "replace_line", "insert_line", "delete_line", "delete_file",
}
TARGET_KEYS = ("filepath", "file_path", "path", "target_path", "file")
GC_DAYS = 7

_LOCK = threading.RLock()
_LAST: ContextVar[Optional[Dict[str, Any]]] = ContextVar("hcq_last_snapshot", default=None)


def project_root() -> Path:
    return Path(os.environ.get("PROJECT_ROOT") or Path(__file__).resolve().parents[2])


def snapshot_root() -> Path:
    raw = os.environ.get("HCQ_SNAPSHOT_DIR")
    return Path(raw) if raw else project_root() / "workspace" / "snapshots"


def safe_turn_id(turn_id: Any) -> str:
    text = re.sub(r"[^0-9A-Za-z_.-]", "_", str(turn_id or ""))[:80]
    if not text or text in (".", ".."):
        return "no-turn"
    return text


def _resolve_target(raw: Any) -> str:
    text = os.path.expanduser(str(raw or "").strip())
    if not text or text.startswith(("http://", "https://")):
        return ""
    if not os.path.isabs(text):
        text = str(project_root() / text)
    try:
        return os.path.realpath(text)
    except OSError:
        return os.path.abspath(text)


def target_paths(tool_name: str, args: Any) -> List[str]:
    """只对已知的写文件工具解析目标路径；其他工具一律不生成快照。"""
    if str(tool_name or "") not in FILE_MUTATION_TOOLS or not isinstance(args, dict):
        return []
    out: List[str] = []
    for key in TARGET_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            resolved = _resolve_target(value)
            if resolved and resolved not in out:
                out.append(resolved)
    return out


def is_file_mutation(tool_name: str, args: Any) -> bool:
    return bool(target_paths(tool_name, args))


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return ""


def _brief_args(args: Any) -> Dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    brief: Dict[str, Any] = {}
    for k, v in args.items():
        if isinstance(v, str) and len(v) > 160:
            brief[k] = v[:160] + "...(截断)"
        else:
            brief[k] = v
    return brief


def _append_index(turn_dir: Path, record: Dict[str, Any]) -> None:
    turn_dir.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        with open(turn_dir / "index.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")


def snapshot_before(tool_name: str, args: Any, turn_id: str = "",
                    contract: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """工具执行前调用：复制原文件并写 index.jsonl。"""
    targets = target_paths(tool_name, args)
    if not targets:
        return {"status": "not_reversible", "ids": [], "targets": [], "entries": []}
    turn = safe_turn_id(turn_id)
    turn_dir = snapshot_root() / turn
    entries: List[Dict[str, str]] = []
    for target in targets:
        try:
            if os.path.isdir(target):
                continue
            entry_id = "snap-" + uuid.uuid4().hex[:12]
            existed = os.path.isfile(target)
            before = _sha256(target) if existed else ""
            backup = ""
            if existed:
                turn_dir.mkdir(parents=True, exist_ok=True)
                backup_name = "%s_%s" % (entry_id, os.path.basename(target) or "file")
                backup_path = turn_dir / backup_name
                shutil.copy2(target, backup_path)
                backup = str(backup_path)
            record = {
                "event": "snapshot",
                "id": entry_id,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "turn_id": turn,
                "tool": str(tool_name),
                "args": _brief_args(args),
                "target": target,
                "backup": backup,
                "existed": existed,
                "before_sha256": before,
            }
            _append_index(turn_dir, record)
            entries.append({"id": entry_id, "target": target})
        except Exception:
            continue
    if not entries:
        return {"status": "not_reversible", "ids": [], "targets": [], "entries": []}
    return {
        "status": "saved", "turn_id": turn,
        "ids": [e["id"] for e in entries], "targets": targets, "entries": entries,
    }


def snapshot_after(handle: Optional[Dict[str, Any]], status: str = "") -> None:
    """工具执行后调用：记录当前哈希，供回滚时识别后续人工修改。"""
    if not handle or handle.get("status") != "saved":
        return
    turn = handle.get("turn_id") or safe_turn_id("")
    turn_dir = snapshot_root() / turn
    for entry in handle.get("entries") or []:
        target = entry.get("target") or ""
        exists = os.path.isfile(target)
        try:
            _append_index(turn_dir, {
                "event": "after",
                "id": entry.get("id"),
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "turn_id": turn,
                "status": status,
                "after_exists": exists,
                "after_sha256": _sha256(target) if exists else "",
            })
        except Exception:
            continue


def set_last(handle: Optional[Dict[str, Any]]) -> None:
    _LAST.set(handle)


def consume_last() -> Optional[Dict[str, Any]]:
    handle = _LAST.get()
    _LAST.set(None)
    return handle


def _read_records(turn_dir: Path) -> List[Dict[str, Any]]:
    path = turn_dir / "index.jsonl"
    records: List[Dict[str, Any]] = []
    if not path.is_file():
        return records
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except Exception:
                    continue
    except OSError:
        pass
    return records


def _after_matches(after: Optional[Dict[str, Any]], current_exists: bool,
                   current_sha: str) -> Optional[bool]:
    """None 表示没有执行后记录（如进程崩溃），无法核对。"""
    if not after:
        return None
    if after.get("after_exists") is False:
        return not current_exists
    return current_exists and current_sha == (after.get("after_sha256") or "")


def rollback_turn(turn_id: str, force: bool = False,
                  snapshot_dir: Optional[Path] = None) -> Dict[str, Any]:
    """按相反顺序恢复某一轮任务快照。"""
    turn = safe_turn_id(turn_id)
    root = Path(snapshot_dir) if snapshot_dir else snapshot_root()
    turn_dir = root / turn
    if not turn_dir.is_dir():
        return {"ok": False, "turn_id": turn, "error": "没有该轮快照",
                "restored": 0, "removed": 0, "skipped": [], "results": []}
    records = _read_records(turn_dir)
    snaps = [r for r in records if r.get("event") == "snapshot"]
    afters = {r.get("id"): r for r in records if r.get("event") == "after"}
    done = {r.get("id") for r in records
            if r.get("event") == "restore" and r.get("mode") in ("restored", "removed", "forced", "forced_removed")}

    restored = 0
    removed = 0
    skipped: List[Dict[str, Any]] = []
    results: List[Dict[str, Any]] = []

    for snap in reversed(snaps):
        sid = snap.get("id")
        target = snap.get("target") or ""
        if sid in done:
            results.append({"id": sid, "target": target, "status": "already"})
            continue
        current_exists = os.path.isfile(target)
        current_sha = _sha256(target) if current_exists else ""
        match = _after_matches(afters.get(sid), current_exists, current_sha)
        if match is False and not force:
            reason = "文件在快照后被修改，未覆盖（确认后可加 --force）"
            item = {"id": sid, "target": target, "status": "skipped", "reason": reason}
            skipped.append(item)
            results.append(item)
            try:
                _append_index(turn_dir, {
                    "event": "restore", "id": sid, "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "turn_id": turn, "mode": "skipped", "target": target, "reason": reason,
                })
            except Exception:
                pass
            continue

        forced = bool(match is False and force)
        try:
            if snap.get("existed"):
                backup = snap.get("backup") or ""
                if not backup or not os.path.isfile(backup):
                    reason = "备份文件不存在，无法恢复"
                    skipped.append({"id": sid, "target": target, "status": "skipped", "reason": reason})
                    results.append({"id": sid, "target": target, "status": "skipped", "reason": reason})
                    continue
                os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
                shutil.copy2(backup, target)
                mode = "forced" if forced else "restored"
                if not forced:
                    restored += 1
                results.append({"id": sid, "target": target, "status": mode})
            else:
                if not current_exists:
                    results.append({"id": sid, "target": target, "status": "already_absent"})
                    mode = None
                else:
                    os.remove(target)
                    mode = "forced_removed" if forced else "removed"
                    if not forced:
                        removed += 1
                    results.append({"id": sid, "target": target, "status": mode})
            if mode:
                try:
                    _append_index(turn_dir, {
                        "event": "restore", "id": sid, "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "turn_id": turn, "mode": mode, "target": target,
                    })
                except Exception:
                    pass
        except OSError as exc:
            reason = "恢复失败：%s" % str(exc)[:200]
            skipped.append({"id": sid, "target": target, "status": "skipped", "reason": reason})
            results.append({"id": sid, "target": target, "status": "skipped", "reason": reason})

    return {
        "ok": True, "turn_id": turn, "restored": restored, "removed": removed,
        "skipped": skipped, "results": results,
    }


def list_turns(snapshot_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    root = Path(snapshot_dir) if snapshot_dir else snapshot_root()
    if not root.is_dir():
        return []
    turns: List[Dict[str, Any]] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        records = _read_records(child)
        snaps = [r for r in records if r.get("event") == "snapshot"]
        if not snaps:
            continue
        restored_ids = {r.get("id") for r in records
                        if r.get("event") == "restore" and r.get("mode") in ("restored", "removed", "forced", "forced_removed")}
        turns.append({
            "turn_id": child.name,
            "snapshots": len(snaps),
            "restored": len(restored_ids),
            "pending": max(0, len(snaps) - len(restored_ids)),
            "tools": sorted({str(r.get("tool") or "") for r in snaps}),
            "targets": [r.get("target") for r in snaps],
            "last_ts": max([str(r.get("ts") or "") for r in records] or [""]),
        })
    return turns


def gc(days: int = GC_DAYS, snapshot_dir: Optional[Path] = None) -> int:
    """删除超过保留期的轮次快照目录，返回删除的轮次数。"""
    root = Path(snapshot_dir) if snapshot_dir else snapshot_root()
    if not root.is_dir():
        return 0
    try:
        ttl = max(0.0, float(days))
    except (TypeError, ValueError):
        ttl = float(GC_DAYS)
    cutoff = time.time() - ttl * 86400
    removed = 0
    for child in list(root.iterdir()):
        if not child.is_dir():
            continue
        try:
            newest = max((p.stat().st_mtime for p in child.rglob("*") if p.is_file()),
                         default=child.stat().st_mtime)
            if newest < cutoff:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed