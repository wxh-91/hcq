# -*- coding: utf-8 -*-
"""会话 Todo List 数据结构与管理器（2026-12-26 从 ai.py 拆出）。

职责：单个会话的待办增删改查，持久化仍复用 Memory（key=todo_<session_id>）。
原 `ai.TodoListManager` / `ai.TodoItem` 由 ai.py re-export，调用方不变。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import List, Literal, Optional

from memory import Memory


@dataclass
class TodoItem:
    id: str
    description: str
    status: Literal["pending", "running", "done", "failed"] = "pending"
    parent_id: Optional[str] = None
    result: str = ""
    assigned_to: str = "main"  # "main" 或 "sub_agent_xxx"


class TodoListManager:
    """管理单个会话的 Todo List，存储在 Memory 中"""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self.memory = Memory()
        self._key = f"todo_{session_id}"

    def load(self) -> List[TodoItem]:
        data = self.memory.get(self._key, [])
        if not data:
            return []
        return [TodoItem(**item) for item in data]

    def save(self, items: List[TodoItem]) -> None:
        self.memory.set(self._key, [item.__dict__ for item in items])

    def add(self, description: str, parent_id: str = None) -> TodoItem:
        items = self.load()
        new_item = TodoItem(
            id=str(uuid.uuid4())[:8],
            description=description,
            parent_id=parent_id
        )
        items.append(new_item)
        self.save(items)
        return new_item

    def get_pending(self) -> Optional[TodoItem]:
        items = self.load()
        for item in items:
            if item.status == "pending":
                return item
        return None

    def mark_running(self, item_id: str) -> bool:
        items = self.load()
        for item in items:
            if item.id == item_id:
                item.status = "running"
                self.save(items)
                return True
        return False

    def mark_done(self, item_id: str, result: str = "") -> bool:
        items = self.load()
        for item in items:
            if item.id == item_id:
                item.status = "done"
                item.result = result
                self.save(items)
                return True
        return False

    def mark_failed(self, item_id: str, result: str = "") -> bool:
        items = self.load()
        for item in items:
            if item.id == item_id:
                item.status = "failed"
                item.result = result
                self.save(items)
                return True
        return False

    def list_items(self) -> str:
        items = self.load()
        if not items:
            return "任务清单为空"
        lines = ["任务清单："]
        for item in items:
            status_map = {
                "pending": "待执行",
                "running": "执行中",
                "done": "已完成",
                "failed": "失败"
            }
            status_text = status_map.get(item.status, item.status)
            parent_info = f" (子任务 of {item.parent_id})" if item.parent_id else ""
            result_preview = f" → {item.result[:50]}..." if item.result else ""
            lines.append(f"  [{item.id}] {item.description} {status_text}{parent_info}{result_preview}")
        return "\n".join(lines)