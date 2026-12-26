# -*- coding: utf-8 -*-
"""旧 KnowledgeDB（SQLite 知识库）从 memory.py 拆出（2026-12-26）。

职责：user_preferences / solution_history / conversation_summary 三张表。
`memory.py` 仍 re-export KnowledgeDB 并创建单例 `knowledge_db`，旧测试与调用方兼容。
"""
import logging
import sqlite3

logger = logging.getLogger("knowledge_db")


class KnowledgeDB:
    _instance = None
    _db_path = "knowledge.db"

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._init_db()
        return cls._instance

    def _init_db(self):
        """初始化数据库，创建三张表"""
        with sqlite3.connect(self._db_path) as conn:
            cursor = conn.cursor()

            # 表1：用户偏好
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS user_preferences (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key TEXT UNIQUE NOT NULL,
                    value TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            # 表2：解决方案历史
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS solution_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    problem TEXT NOT NULL,
                    solution TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            # 表3：对话摘要
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS conversation_summary (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            conn.commit()
            logger.info("知识库数据库初始化完成")

    def upsert_preference(self, key: str, value: str) -> None:
        """插入或更新用户偏好"""
        with sqlite3.connect(self._db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO user_preferences (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
            ''', (key, value))
            conn.commit()

    def get_preference(self, key: str) -> str | None:
        """获取用户偏好"""
        with sqlite3.connect(self._db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT value FROM user_preferences WHERE key = ?', (key,))
            row = cursor.fetchone()
            return row[0] if row else None

    def add_solution(self, problem: str, solution: str) -> None:
        """添加解决方案"""
        with sqlite3.connect(self._db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO solution_history (problem, solution, created_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
            ''', (problem, solution))
            conn.commit()

    def search_solutions(self, keyword: str, limit: int = 5) -> list[dict]:
        """搜索历史解决方案（关键词匹配）"""
        with sqlite3.connect(self._db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT problem, solution, created_at
                FROM solution_history
                WHERE problem LIKE ? OR solution LIKE ?
                ORDER BY created_at DESC
                LIMIT ?
            ''', (f'%{keyword}%', f'%{keyword}%', limit))
            rows = cursor.fetchall()
            return [{"problem": r[0], "solution": r[1], "created_at": r[2]} for r in rows]

    def save_conversation_summary(self, session_id: str, summary: str) -> None:
        """追加一条滚动会话摘要；原文仍在 conversations，不互相替代。"""
        with sqlite3.connect(self._db_path) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO conversation_summary (session_id, summary, created_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
            ''', (session_id, summary))
            conn.commit()

    def search_conversation_summaries(self, keyword: str, session_id: str = "",
                                      limit: int = 5) -> list[dict]:
        """检索历史滚动摘要，可按会话收窄。"""
        sql = '''SELECT session_id, summary, created_at FROM conversation_summary
                 WHERE summary LIKE ?'''
        args = [f'%{keyword}%']
        if session_id:
            sql += ' AND session_id = ?'
            args.append(session_id)
        sql += ' ORDER BY created_at DESC, id DESC LIMIT ?'
        args.append(max(1, min(int(limit or 5), 20)))
        with sqlite3.connect(self._db_path) as conn:
            rows = conn.execute(sql, args).fetchall()
        return [{"session_id": r[0], "summary": r[1], "created_at": r[2]} for r in rows]

    def latest_conversation_summary(self, session_id: str) -> dict | None:
        """读取某会话最近一次滚动摘要，供进程重启后恢复活跃上下文。"""
        with sqlite3.connect(self._db_path) as conn:
            row = conn.execute('''
                SELECT session_id, summary, created_at FROM conversation_summary
                WHERE session_id = ? ORDER BY created_at DESC, id DESC LIMIT 1
            ''', (session_id,)).fetchone()
        return ({"session_id": row[0], "summary": row[1], "created_at": row[2]}
                if row else None)
