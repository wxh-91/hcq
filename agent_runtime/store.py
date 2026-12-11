# -*- coding: utf-8 -*-
"""Persistent task/subtask/event store for the HCQ agent runtime.

SQLite is used only for orchestration state and the user-visible work log.
Tool execution still flows through ``admin.execute_tool_directly``; this
module never calls a tool by itself.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional

ROOT = os.environ.get("PROJECT_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_DIR = os.path.join(ROOT, "workspace", "agent_runtime")
DB_PATH = os.path.join(DB_DIR, "agent.db")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _connect() -> sqlite3.Connection:
    os.makedirs(DB_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  task_id TEXT PRIMARY KEY,
  session_id TEXT,
  user_id TEXT,
  model TEXT,
  goal TEXT,
  title TEXT,
  status TEXT,
  score REAL DEFAULT 0,
  reasons TEXT DEFAULT '',
  created_at TEXT,
  updated_at TEXT,
  finished_at TEXT,
  summary TEXT DEFAULT '',
  error TEXT DEFAULT '',
  meta TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS subtasks (
  task_id TEXT,
  sub_id TEXT,
  seq INTEGER DEFAULT 0,
  title TEXT,
  goal TEXT,
  capability TEXT,
  depends_on TEXT DEFAULT '[]',
  status TEXT,
  worker_id TEXT DEFAULT '',
  output TEXT DEFAULT '',
  error TEXT DEFAULT '',
  started_at TEXT DEFAULT '',
  finished_at TEXT DEFAULT '',
  PRIMARY KEY (task_id, sub_id)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT,
  sub_id TEXT DEFAULT '',
  kind TEXT,
  level TEXT DEFAULT 'info',
  summary TEXT,
  detail TEXT DEFAULT '',
  tool TEXT DEFAULT '',
  status TEXT DEFAULT '',
  ts TEXT,
  meta TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, id);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, updated_at);
"""


def init() -> None:
    conn = _connect()
    try:
        conn.executescript(_SCHEMA)
        conn.commit()
    finally:
        conn.close()


init()


def _row(row: Optional[sqlite3.Row], json_fields: tuple = ()) -> Optional[dict]:
    if row is None:
        return None
    out = dict(row)
    for key in json_fields:
        try:
            out[key] = json.loads(out.get(key) or "{}" if key == "meta" else out.get(key) or "[]")
        except Exception:
            out[key] = {} if key == "meta" else []
    return out


def create_task(task_id: str, *, session_id: str, user_id: str, model: str, goal: str,
                score: float = 0, reasons: str = "", title: str = "") -> dict:
    now = _now()
    conn = _connect()
    try:
        conn.execute(
            "INSERT INTO tasks(task_id,session_id,user_id,model,goal,title,status,score,reasons,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, session_id, user_id, model, goal, title or "正在理解任务",
             "planning", score, reasons, now, now),
        )
        conn.commit()
        return get_task(task_id) or {}
    finally:
        conn.close()


def update_task(task_id: str, **fields: Any) -> None:
    if not fields:
        return
    allowed = {"session_id", "user_id", "model", "goal", "title", "status", "score",
               "reasons", "finished_at", "summary", "error", "meta"}
    clean = {k: (json.dumps(v, ensure_ascii=False) if k == "meta" and not isinstance(v, str) else v)
             for k, v in fields.items() if k in allowed}
    if not clean:
        return
    clean["updated_at"] = _now()
    sets = ",".join("%s=?" % k for k in clean)
    params = list(clean.values()) + [task_id]
    conn = _connect()
    try:
        conn.execute("UPDATE tasks SET %s WHERE task_id=?" % sets, params)
        conn.commit()
    finally:
        conn.close()


def add_subtasks(task_id: str, subtasks: List[dict]) -> None:
    conn = _connect()
    try:
        for idx, st in enumerate(subtasks, 1):
            conn.execute(
                "INSERT OR REPLACE INTO subtasks(task_id,sub_id,seq,title,goal,capability,depends_on,status)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (task_id, str(st["id"]), idx, str(st.get("title") or ""), str(st.get("goal") or ""),
                 str(st.get("capability") or "auto"),
                 json.dumps(st.get("depends_on") or [], ensure_ascii=False), "pending"),
            )
        conn.commit()
    finally:
        conn.close()


def update_subtask(task_id: str, sub_id: str, **fields: Any) -> None:
    if not fields:
        return
    allowed = {"status", "worker_id", "output", "error", "started_at", "finished_at"}
    clean = {k: v for k, v in fields.items() if k in allowed}
    if not clean:
        return
    sets = ",".join("%s=?" % k for k in clean)
    params = list(clean.values()) + [task_id, str(sub_id)]
    conn = _connect()
    try:
        conn.execute("UPDATE subtasks SET %s WHERE task_id=? AND sub_id=?" % sets, params)
        conn.commit()
    finally:
        conn.close()


def get_task(task_id: str) -> Optional[dict]:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        return _row(row, ("meta",))
    finally:
        conn.close()


def get_subtasks(task_id: str) -> List[dict]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM subtasks WHERE task_id=? ORDER BY seq, sub_id", (task_id,)
        ).fetchall()
        return [_row(r, ("depends_on",)) for r in rows]
    finally:
        conn.close()


def append_event(task_id: str, *, sub_id: str = "", kind: str, level: str = "info",
                 summary: str, detail: str = "", tool: str = "", status: str = "",
                 meta: Optional[dict] = None) -> dict:
    now = _now()
    conn = _connect()
    try:
        cur = conn.execute(
            "INSERT INTO events(task_id,sub_id,kind,level,summary,detail,tool,status,ts,meta)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (task_id, sub_id, kind, level, summary, detail, tool, status, now,
             json.dumps(meta or {}, ensure_ascii=False)),
        )
        conn.commit()
        return {"id": cur.lastrowid, "task_id": task_id, "sub_id": sub_id, "kind": kind,
                "level": level, "summary": summary, "detail": detail, "tool": tool,
                "status": status, "ts": now, "meta": meta or {}}
    finally:
        conn.close()


def get_events(task_id: str, limit: int = 100) -> List[dict]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM events WHERE task_id=? ORDER BY id DESC LIMIT ?",
            (task_id, max(1, min(int(limit), 500))),
        ).fetchall()
        out = [_row(r, ("meta",)) for r in rows]
        return list(reversed(out))
    finally:
        conn.close()


def recent_events(limit: int = 40) -> List[dict]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM events ORDER BY id DESC LIMIT ?", (max(1, min(int(limit), 200)),)
        ).fetchall()
        out = [_row(r, ("meta",)) for r in rows]
        return list(reversed(out))
    finally:
        conn.close()


def recent_tasks(limit: int = 8) -> List[dict]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM tasks ORDER BY updated_at DESC, created_at DESC LIMIT ?",
            (max(1, min(int(limit), 30)),),
        ).fetchall()
        out = []
        for row in rows:
            item = _row(row, ("meta",)) or {}
            subs = get_subtasks(item["task_id"])
            item["subtasks_total"] = len(subs)
            item["subtasks_done"] = sum(1 for s in subs if s.get("status") in ("success", "failed", "skipped"))
            item["subtasks"] = subs
            out.append(item)
        return out
    finally:
        conn.close()


def latest_task(active_only: bool = False) -> Optional[dict]:
    tasks = recent_tasks(limit=12)
    if active_only:
        tasks = [t for t in tasks if t.get("status") in ("planning", "running")]
    if not tasks:
        return None
    return tasks[0]


def mark_orphans() -> int:
    """On process start, running tasks cannot be resumed automatically: mark them interrupted."""
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE tasks SET status='interrupted', updated_at=?, "
            "error=CASE WHEN error='' THEN '进程重启，任务未自动恢复' ELSE error END "
            "WHERE status IN ('planning','running')",
            (_now(),),
        )
        conn.commit()
        return int(cur.rowcount or 0)
    finally:
        conn.close()


def state(task_id: str) -> dict:
    task = get_task(task_id)
    if not task:
        return {}
    subs = get_subtasks(task_id)
    task["subtasks"] = subs
    task["events"] = get_events(task_id, limit=200)
    return task
