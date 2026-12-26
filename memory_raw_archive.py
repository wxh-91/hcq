# -*- coding: utf-8 -*-
"""主记忆原始入站归档（不丢原始、可回溯底线，2026-12-26）。

设计目标：
- 主人 / 工作会话的每一次记忆写入尝试（包括低价值过滤、精确/语义去重合并、
  人格叙事转现状）都先在本模块落一条不可变原文记录，再进入统一处理与主记忆。
- ``raw_text`` 保存提交原文；处理结果通过 ``archive_id`` / ``memory_id`` /
  ``target_memory_id`` 与 ``memory.json`` 中的记录双向关联。
- 群聊他人、非主人私聊在 ``memory_policy`` 入口即被拒绝，不进入本归档，
  避免其他用户内容进入主人主记忆数据面。
- 归档数据库位于 ``<root>/workspace/memory_raw/memory_raw.sqlite3``，
  目录 0700、文件 0600，随主记忆一起备份与清理。

CLI 查询（只读）：
    python3 memory_raw_archive.py --summary
    python3 memory_raw_archive.py --memory-id m_xxx
    python3 memory_raw_archive.py --archive-id raw_xxx
    python3 memory_raw_archive.py --status skipped --limit 20
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

ARCHIVE_VERSION = 1
ARCHIVE_STATUSES = ("received", "applied", "merged", "skipped", "error")
_DB_REL = Path("workspace") / "memory_raw" / "memory_raw.sqlite3"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_intake (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    archive_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    raw_text TEXT NOT NULL,
    raw_sha256 TEXT NOT NULL,
    normalized_text TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    classification TEXT NOT NULL DEFAULT '',
    entry TEXT NOT NULL DEFAULT '',
    kind_input TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'received',
    reason TEXT NOT NULL DEFAULT '',
    operation TEXT NOT NULL DEFAULT '',
    stored_kind TEXT NOT NULL DEFAULT '',
    stored_content TEXT NOT NULL DEFAULT '',
    state_text TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL DEFAULT '',
    memory_id TEXT NOT NULL DEFAULT '',
    target_memory_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_raw_intake_memory_id ON raw_intake(memory_id);
CREATE INDEX IF NOT EXISTS idx_raw_intake_target_memory_id ON raw_intake(target_memory_id);
CREATE INDEX IF NOT EXISTS idx_raw_intake_status ON raw_intake(status);
CREATE INDEX IF NOT EXISTS idx_raw_intake_fingerprint ON raw_intake(fingerprint);
CREATE INDEX IF NOT EXISTS idx_raw_intake_created_at ON raw_intake(created_at);
"""


def _root(root: Optional[Any] = None) -> Path:
    if root is not None:
        return Path(root)
    env = str(os.environ.get("PROJECT_ROOT") or "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parent


def archive_path(root: Optional[Any] = None) -> Path:
    base = _root(root)
    directory = (base / "workspace" / "memory_raw").resolve()
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    path = base / _DB_REL
    return path


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _connect(root: Optional[Any] = None) -> sqlite3.Connection:
    path = archive_path(root)
    existed = path.exists()
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.executescript(_SCHEMA)
        if not existed:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    except Exception:
        conn.close()
        raise
    return conn


def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    data = dict(row)
    try:
        data["meta"] = json.loads(data.get("meta_json") or "{}")
    except Exception:
        data["meta"] = {}
    data.pop("meta_json", None)
    return data


def _get_with_conn(conn: sqlite3.Connection, archive_id: str) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        "SELECT * FROM raw_intake WHERE archive_id = ?", (str(archive_id),)
    ).fetchone()
    return _row_to_dict(row) if row else None


def archive_submission(
    raw_text: Any,
    *,
    session_id: Any = "",
    classification: str = "",
    entry: str = "",
    kind_input: str = "",
    source: str = "",
    channel: str = "",
    meta: Optional[Dict[str, Any]] = None,
    root: Optional[Any] = None,
) -> Dict[str, Any]:
    """在任何过滤/去重/改写之前保存原文；失败时抛异常，调用方不得继续写主记忆。"""
    text = str(raw_text if raw_text is not None else "")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    archive_id = "raw_" + time.strftime("%Y%m%d%H%M%S") + "_" + uuid.uuid4().hex[:12]
    ts = _now()
    meta_json = json.dumps(meta or {}, ensure_ascii=False, sort_keys=True)
    conn = _connect(root)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO raw_intake (
                    archive_id, created_at, updated_at, raw_text, raw_sha256,
                    normalized_text, session_id, classification, entry,
                    kind_input, source, channel, meta_json, status
                ) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, 'received')
                """,
                (
                    archive_id, ts, ts, text, digest,
                    str(session_id or ""), str(classification or ""),
                    str(entry or ""), str(kind_input or ""),
                    str(source or ""), str(channel or ""), meta_json,
                ),
            )
        return _get_with_conn(conn, archive_id) or {}
    finally:
        conn.close()


def finalize_submission(
    archive_id: str,
    *,
    status: str,
    reason: str = "",
    operation: str = "",
    normalized_text: str = "",
    stored_kind: str = "",
    stored_content: str = "",
    state_text: str = "",
    fingerprint: str = "",
    memory_id: str = "",
    target_memory_id: str = "",
    root: Optional[Any] = None,
) -> Dict[str, Any]:
    """写回归档处理结果；同一 archive_id 只更新状态与关联字段，raw_text 永不覆盖。"""
    status_norm = str(status or "").strip().lower()
    if status_norm not in ARCHIVE_STATUSES:
        raise ValueError("未知归档状态: " + status_norm)
    conn = _connect(root)
    try:
        with conn:
            cur = conn.execute(
                """
                UPDATE raw_intake
                   SET updated_at = ?, status = ?, reason = ?, operation = ?,
                       normalized_text = ?, stored_kind = ?, stored_content = ?,
                       state_text = ?, fingerprint = ?, memory_id = ?,
                       target_memory_id = ?
                 WHERE archive_id = ?
                """,
                (
                    _now(), status_norm, str(reason or ""), str(operation or ""),
                    str(normalized_text or ""), str(stored_kind or ""),
                    str(stored_content or ""), str(state_text or ""),
                    str(fingerprint or ""), str(memory_id or ""),
                    str(target_memory_id or ""), str(archive_id),
                ),
            )
            if cur.rowcount != 1:
                raise KeyError("归档记录不存在: " + str(archive_id))
        return _get_with_conn(conn, archive_id) or {}
    finally:
        conn.close()


def get_record(archive_id: str, root: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    conn = _connect(root)
    try:
        return _get_with_conn(conn, archive_id)
    finally:
        conn.close()


def list_records(
    *,
    root: Optional[Any] = None,
    memory_id: str = "",
    archive_id: str = "",
    status: str = "",
    reason: str = "",
    operation: str = "",
    session_id: str = "",
    fingerprint: str = "",
    limit: int = 100,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    args: List[Any] = []
    if archive_id:
        clauses.append("archive_id = ?")
        args.append(str(archive_id))
    if memory_id:
        clauses.append("(memory_id = ? OR target_memory_id = ?)")
        args.extend([str(memory_id), str(memory_id)])
    if status:
        clauses.append("status = ?")
        args.append(str(status).lower())
    if reason:
        clauses.append("reason = ?")
        args.append(str(reason))
    if operation:
        clauses.append("operation = ?")
        args.append(str(operation))
    if session_id:
        clauses.append("session_id = ?")
        args.append(str(session_id))
    if fingerprint:
        clauses.append("fingerprint = ?")
        args.append(str(fingerprint))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    lim = max(1, min(int(limit or 100), 1000))
    off = max(0, int(offset or 0))
    sql = "SELECT * FROM raw_intake" + where + " ORDER BY id DESC LIMIT ? OFFSET ?"
    conn = _connect(root)
    try:
        rows = conn.execute(sql, args + [lim, off]).fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def trace_memory(memory_id: str, root: Optional[Any] = None) -> Dict[str, Any]:
    """按主记忆记录 id 回溯全部原始入站（含精确/语义合并进来的原文）。"""
    rows = list_records(memory_id=str(memory_id or ""), limit=1000, root=root)
    return {
        "memory_id": str(memory_id or ""),
        "count": len(rows),
        "records": rows,
        "raw_texts": [r.get("raw_text", "") for r in rows],
    }


def archive_summary(root: Optional[Any] = None) -> Dict[str, Any]:
    conn = _connect(root)
    try:
        total = conn.execute("SELECT COUNT(*) FROM raw_intake").fetchone()[0]
        by_status = {
            str(r["status"]): int(r["n"])
            for r in conn.execute(
                "SELECT status, COUNT(*) AS n FROM raw_intake GROUP BY status ORDER BY status"
            ).fetchall()
        }
        by_reason = {
            str(r["reason"] or "(none)"): int(r["n"])
            for r in conn.execute(
                "SELECT reason, COUNT(*) AS n FROM raw_intake GROUP BY reason ORDER BY reason"
            ).fetchall()
        }
        by_operation = {
            str(r["operation"] or "(none)"): int(r["n"])
            for r in conn.execute(
                "SELECT operation, COUNT(*) AS n FROM raw_intake GROUP BY operation ORDER BY operation"
            ).fetchall()
        }
        linked = conn.execute(
            "SELECT COUNT(*) FROM raw_intake WHERE memory_id != '' OR target_memory_id != ''"
        ).fetchone()[0]
        return {
            "enabled": True,
            "version": ARCHIVE_VERSION,
            "db": str(archive_path(root)),
            "total": int(total),
            "linked_to_memory": int(linked),
            "by_status": by_status,
            "by_reason": by_reason,
            "by_operation": by_operation,
            "lossless": True,
        }
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="查看 HCQ 主记忆原始入站归档（只读）")
    parser.add_argument("--root", default="", help="项目根目录（默认 PROJECT_ROOT 或模块目录）")
    parser.add_argument("--summary", action="store_true", help="输出归档统计")
    parser.add_argument("--memory-id", default="", help="按主记忆记录 id 回溯原始入站")
    parser.add_argument("--archive-id", default="", help="按归档 id 查看单条")
    parser.add_argument("--status", default="", help="按状态过滤")
    parser.add_argument("--reason", default="", help="按原因过滤")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--json", action="store_true", help="输出 JSON（默认即 JSON）")
    args = parser.parse_args()
    root = args.root or None
    if args.summary:
        out: Dict[str, Any] = {"ok": True, "summary": archive_summary(root)}
    elif args.memory_id:
        out = {"ok": True, "trace": trace_memory(args.memory_id, root)}
    elif args.archive_id:
        rec = get_record(args.archive_id, root)
        out = {"ok": rec is not None, "record": rec}
    else:
        rows = list_records(root=root, status=args.status, reason=args.reason, limit=args.limit)
        out = {"ok": True, "count": len(rows), "records": rows}
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()