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
  evidence TEXT DEFAULT '',
  on_fail TEXT DEFAULT '',
  status TEXT,
  worker_id TEXT DEFAULT '',
  output TEXT DEFAULT '',
  error TEXT DEFAULT '',
  started_at TEXT DEFAULT '',
  finished_at TEXT DEFAULT '',
  error_type TEXT NOT NULL DEFAULT '',
  checkpoint_json TEXT NOT NULL DEFAULT '{}',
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
CREATE TABLE IF NOT EXISTS task_controls (
  task_id TEXT PRIMARY KEY,
  desired TEXT NOT NULL DEFAULT 'run',
  effective TEXT NOT NULL DEFAULT 'running',
  requested_by TEXT DEFAULT '',
  reason TEXT DEFAULT '',
  requested_at TEXT DEFAULT '',
  takeover_note TEXT DEFAULT '',
  updated_at TEXT DEFAULT ''
);
"""


def init() -> None:
    conn = _connect()
    try:
        conn.executescript(_SCHEMA)
        # 轻量迁移：老库的 subtasks 表补上验收证据/失败退路两列
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(subtasks)")}
        for name in ("evidence", "on_fail"):
            if name not in cols:
                conn.execute("ALTER TABLE subtasks ADD COLUMN %s TEXT DEFAULT ''" % name)
        # P2：失败分类 + 检查点列（老库平滑迁移）
        if "error_type" not in cols:
            conn.execute("ALTER TABLE subtasks ADD COLUMN error_type TEXT NOT NULL DEFAULT ''")
        if "checkpoint_json" not in cols:
            conn.execute("ALTER TABLE subtasks ADD COLUMN checkpoint_json TEXT NOT NULL DEFAULT '{}'")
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
                "INSERT OR REPLACE INTO subtasks(task_id,sub_id,seq,title,goal,capability,depends_on,evidence,on_fail,status)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (task_id, str(st["id"]), idx, str(st.get("title") or ""), str(st.get("goal") or ""),
                 str(st.get("capability") or "auto"),
                 json.dumps(st.get("depends_on") or [], ensure_ascii=False),
                 str(st.get("evidence") or ""), str(st.get("on_fail") or ""), "pending"),
            )
        conn.commit()
    finally:
        conn.close()


def update_subtask(task_id: str, sub_id: str, **fields: Any) -> None:
    if not fields:
        return
    allowed = {"status", "worker_id", "output", "error", "started_at", "finished_at",
               "evidence", "on_fail", "error_type", "checkpoint_json"}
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



def find_active_task(session_id: str) -> Optional[dict]:
    """同会话正在 planning/running 的任务（并发互斥用）。"""
    if not session_id:
        return None
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM tasks WHERE session_id=? AND status IN ('planning','running')"
            " ORDER BY created_at DESC LIMIT 1", (session_id,),
        ).fetchone()
        return _row(row, ("meta",))
    finally:
        conn.close()


def resumable_tasks(limit: int = 8) -> List[dict]:
    """可恢复任务：中断/失败/部分完成，且仍有未完成子任务。"""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE status IN ('interrupted','failed','partial','running','planning')"
            " ORDER BY updated_at DESC, created_at DESC LIMIT ?",
            (max(1, min(int(limit), 30)),),
        ).fetchall()
    finally:
        conn.close()
    out: List[dict] = []
    for row in rows:
        item = _row(row, ("meta",)) or {}
        subs = get_subtasks(item["task_id"])
        unfinished = [s for s in subs if s.get("status") not in ("success", "partial")]
        if not unfinished and item.get("status") == "partial":
            # 有 partial 子任务时允许恢复（重新尝试未达成子任务）
            unfinished = [s for s in subs if s.get("status") != "success"]
        if not unfinished:
            continue
        item["subtasks"] = subs
        item["unfinished"] = len(unfinished)
        out.append(item)
    return out


def state(task_id: str) -> dict:
    task = get_task(task_id)
    if not task:
        return {}
    subs = get_subtasks(task_id)
    task["subtasks"] = subs
    task["events"] = get_events(task_id, limit=200)
    task["control"] = get_control(task_id)
    return task


# ---------------------------------------------------------------- 长任务控制
_CONTROL_ACTIONS = ("run", "pause", "cancel", "takeover")
_CONTROL_EFFECTIVE = ("running", "paused", "cancelling", "cancelled", "awaiting_human")


def _default_control(task_id: str) -> dict:
    return {"task_id": task_id, "desired": "run", "effective": "running",
            "requested_by": "", "reason": "", "requested_at": "",
            "takeover_note": "", "updated_at": ""}


def get_control(task_id: str) -> dict:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM task_controls WHERE task_id=?", (task_id,)).fetchone()
        return dict(row) if row else _default_control(task_id)
    finally:
        conn.close()


def request_control(task_id: str, action: str, *, requested_by: str = "", reason: str = "",
                    note: str = "") -> Optional[dict]:
    """登记期望状态；真正切换 effective 由执行流在安全边界确认。"""
    action = str(action or "").strip().lower()
    if action not in _CONTROL_ACTIONS:
        raise ValueError("unsupported control action: %s" % action)
    if not get_task(task_id):
        return None
    now = _now()
    conn = _connect()
    try:
        conn.execute("INSERT OR IGNORE INTO task_controls(task_id,updated_at) VALUES(?,?)", (task_id, now))
        if action == "takeover":
            conn.execute(
                "UPDATE task_controls SET desired=?, requested_by=?, reason=?, takeover_note=?, "
                "requested_at=?, updated_at=? WHERE task_id=?",
                (action, str(requested_by or ""), str(reason or ""), str(note or reason or ""),
                 now, now, task_id))
        else:
            conn.execute(
                "UPDATE task_controls SET desired=?, requested_by=?, reason=?, requested_at=?, "
                "updated_at=? WHERE task_id=?",
                (action, str(requested_by or ""), str(reason or ""), now, now, task_id))
        conn.commit()
    finally:
        conn.close()
    return get_control(task_id)


def set_control_effective(task_id: str, effective: str, *, desired: Optional[str] = None,
                          note: Optional[str] = None) -> dict:
    effective = str(effective or "").strip().lower()
    if effective not in _CONTROL_EFFECTIVE:
        raise ValueError("unsupported effective state: %s" % effective)
    now = _now()
    conn = _connect()
    try:
        conn.execute("INSERT OR IGNORE INTO task_controls(task_id,updated_at) VALUES(?,?)", (task_id, now))
        sets = ["effective=?", "updated_at=?"]
        params: List[Any] = [effective, now]
        if desired is not None:
            sets.append("desired=?")
            params.append(str(desired))
        if note is not None:
            sets.append("takeover_note=?")
            params.append(str(note))
        params.append(task_id)
        conn.execute("UPDATE task_controls SET %s WHERE task_id=?" % ",".join(sets), params)
        conn.commit()
    finally:
        conn.close()
    return get_control(task_id)


def reset_control_for_resume(task_id: str) -> dict:
    """人工恢复/接管释放时使用：清掉旧的接管说明并回到 run。"""
    now = _now()
    conn = _connect()
    try:
        conn.execute("INSERT OR IGNORE INTO task_controls(task_id,updated_at) VALUES(?,?)", (task_id, now))
        conn.execute("UPDATE task_controls SET desired='run', effective='running', takeover_note='', "
                     "updated_at=? WHERE task_id=?", (now, task_id))
        conn.commit()
    finally:
        conn.close()
    return get_control(task_id)
