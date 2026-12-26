# -*- coding: utf-8 -*-
"""长任务控制：暂停、取消、人工接管的安全边界语义。

- 暂停：在下一个安全边界生效（模型调用前、工具调用前、子任务派发前），不假装冻结正在执行中的命令。
- 取消：安全边界生效并落库；正在执行的不可逆外部动作不中途硬杀，避免重复/不确定副作用。
- 人工接管：停止自动执行，保留子任务检查点与事件流；解除接管必须人工显式释放。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, Optional

from . import events, store


class TaskControlStop(Exception):
    """控制流需要跳出 DAG/worker 的基类，不应被普通异常处理吞掉。"""


class TaskCancelled(TaskControlStop):
    def __init__(self, reason: str = ""):
        super().__init__(reason or "任务已取消")
        self.reason = reason or "任务已取消"


class TaskTakeover(TaskControlStop):
    def __init__(self, reason: str = ""):
        super().__init__(reason or "已转人工接管")
        self.reason = reason or "已转人工接管"


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _append_evidence(**kwargs: Any) -> None:
    try:
        from governance.evidence import append_event
        append_event(**kwargs)
    except Exception:
        pass


async def control_boundary(task_id: str, sub_id: str = "", *, allow_pause_wait: bool = True) -> None:
    """在安全边界检查控制状态；暂停时阻塞等待，取消/接管抛出控制停止信号。"""
    while True:
        ctrl = store.get_control(task_id)
        desired = str(ctrl.get("desired") or "run")
        if desired == "cancel":
            task = store.get_task(task_id) or {}
            if str(task.get("status") or "") not in ("cancelled", "done", "failed", "partial"):
                store.set_control_effective(task_id, "cancelled", desired="cancel")
                store.update_task(task_id, status="cancelled", error=str(ctrl.get("reason") or "用户取消")[:300],
                                  finished_at=_now())
                events.bus.publish(task_id, "control", "任务已取消（安全边界）",
                                   sub_id=sub_id, level="warn", status="cancelled",
                                   detail=str(ctrl.get("reason") or "已停止后续步骤，保留已产生的现场。"))
            else:
                store.set_control_effective(task_id, "cancelled", desired="cancel")
            raise TaskCancelled(str(ctrl.get("reason") or "用户取消"))
        if desired == "takeover":
            task = store.get_task(task_id) or {}
            note = str(ctrl.get("takeover_note") or ctrl.get("reason") or "人工接管")
            if str(task.get("status") or "") != "awaiting_human":
                store.set_control_effective(task_id, "awaiting_human", desired="takeover", note=note)
                store.update_task(task_id, status="awaiting_human", error="已转人工接管：%s" % note[:240])
                events.bus.publish(task_id, "control", "已转人工接管（安全边界）",
                                   sub_id=sub_id, level="warn", status="awaiting_human",
                                   detail="自动执行已停止，检查点与现场已保留；需要人工释放后才能恢复。")
            raise TaskTakeover(note)
        if desired == "pause":
            if str(ctrl.get("effective") or "") != "paused":
                store.set_control_effective(task_id, "paused", desired="pause")
                task = store.get_task(task_id) or {}
                if str(task.get("status") or "") not in ("done", "failed", "partial", "cancelled"):
                    store.update_task(task_id, status="paused")
                    events.bus.publish(task_id, "control", "任务已暂停（安全边界）",
                                       sub_id=sub_id, level="info", status="paused",
                                       detail="已完成步骤保留；恢复后从下一个安全边界继续。")
            if not allow_pause_wait:
                return
            await asyncio.sleep(0.2)
            continue
        # desired == run
        if str(ctrl.get("effective") or "") in ("paused", "awaiting_human", "cancelling"):
            store.set_control_effective(task_id, "running", desired="run")
            task = store.get_task(task_id) or {}
            if str(task.get("status") or "") in ("paused", "awaiting_human", "cancelling"):
                store.update_task(task_id, status="running", error="")
                events.bus.publish(task_id, "control", "任务恢复执行",
                                   sub_id=sub_id, level="info", status="running",
                                   detail=str(ctrl.get("reason") or "已通过人工恢复，继续执行。"))
        return


def _active_task_ids() -> set:
    try:
        from . import orchestrator
        return set(getattr(orchestrator, "_ACTIVE_TASK_IDS", set()) or set())
    except Exception:
        return set()


async def request_task_control(task_id: str, action: str, *, requested_by: str = "",
                               reason: str = "", note: str = "") -> Dict[str, Any]:
    """API 层调用：登记暂停/取消/接管请求，并在任务不活跃时直接落终态。"""
    action = str(action or "").strip().lower()
    if action not in ("pause", "cancel", "takeover"):
        return {"ok": False, "error": "INVALID_ACTION", "message": "action 必须是 pause/cancel/takeover"}
    task = store.get_task(task_id)
    if not task:
        return {"ok": False, "error": "NOT_FOUND", "message": "任务不存在"}
    ctrl = store.request_control(task_id, action, requested_by=requested_by, reason=reason, note=note)
    active = task_id in _active_task_ids()
    status = str(task.get("status") or "")
    applied = bool(active)
    if not active:
        if action == "cancel":
            if status not in ("done", "failed", "partial", "cancelled"):
                store.set_control_effective(task_id, "cancelled", desired="cancel")
                store.update_task(task_id, status="cancelled", error=reason[:300] or "用户取消",
                                  finished_at=_now())
                events.bus.publish(task_id, "control", "任务已取消",
                                   level="warn", status="cancelled",
                                   detail=reason or "任务未在执行，已直接标记取消。")
                applied = True
            else:
                store.set_control_effective(task_id, "cancelled", desired="cancel")
        elif action == "pause":
            if status in ("planning", "running"):
                store.set_control_effective(task_id, "paused", desired="pause")
                store.update_task(task_id, status="paused")
                events.bus.publish(task_id, "control", "任务已暂停", level="info", status="paused",
                                   detail="任务当前不在执行进程内，已登记暂停；恢复时从检查点继续。")
                applied = True
        elif action == "takeover":
            if status not in ("done", "failed", "partial", "cancelled"):
                store.set_control_effective(task_id, "awaiting_human", desired="takeover",
                                            note=note or reason or "人工接管")
                store.update_task(task_id, status="awaiting_human",
                                  error="已转人工接管：%s" % (note or reason or "人工接管")[:240])
                events.bus.publish(task_id, "control", "已转人工接管", level="warn", status="awaiting_human",
                                   detail="自动执行停在安全边界，检查点已保留；恢复需人工释放。")
                applied = True
    _append_evidence(kind="control", action=action, actor=str(requested_by or ""),
                     capability="task:%s" % task_id, task_id=task_id,
                     decision=("applied" if applied else "requested"),
                     reason=(reason or note or "")[:300],
                     meta={"active": active, "previous_status": status,
                           "desired": ctrl.get("desired"), "effective": store.get_control(task_id).get("effective")})
    return {"ok": True, "task_id": task_id, "action": action, "applied": applied,
            "active": active, "requested": True, "control": store.get_control(task_id),
            "status": (store.get_task(task_id) or {}).get("status")}