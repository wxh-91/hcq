# -*- coding: utf-8 -*-
"""工具契约（tool contract）：声明工具的幂等/可逆/影响面/成本/前置条件。

契约结构（固定 5 字段）：
    {"idempotent": bool, "reversible": bool, "impact": "read|write|external|destructive",
     "cost": "low|mid|high", "precondition": "一句话"}

来源优先级：
    1. 工具显式声明：@aup_tool(contract={...}) 或 register_tool(..., contract={...})
    2. 未声明字段按 plugins/core_utils/butler/policy.py 已有 READ_ONLY_TOOLS /
       WRITE_PREFIXES / DANGER_TOOLS / is_danger 推导默认值（83 个存量工具零改动）。

本模块是纯函数 + 对 db_manager 的懒加载查询，避免与 registry_manager/policy 形成导入环。
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

IMPACTS = ("read", "write", "external", "destructive")
COSTS = ("low", "mid", "high")
CONTRACT_KEYS = ("idempotent", "reversible", "impact", "cost", "precondition")
DEFAULT_PRECONDITION = "无特殊前置条件"

# 工具名兜底集（仅用于没有显式 contract 时的推导）
_SHELL_LIKE = {
    "execute_shell", "aup_execute_shell", "run_bash_script", "aup_run_bash_script",
    "win_shell", "gui_shopping_assistant",
}
_DESTRUCTIVE_LIKE = {
    "delete_file", "delete_dir", "remove_file", "rename_file", "move_file",
    "clean_media", "kill_process", "kill_all_processes", "android_pkg_disable",
}
_EXTERNAL_LIKE = {
    "http_request", "auth_http_request", "auth_playwright_fetch", "ping_host",
    "deliver_file", "deliver_image", "checkin", "schedule_task",
    "submit_system_proposal",
}


def _policy_module():
    try:
        from plugins.core_utils.butler import policy as _p  # 延迟导入，避免启动期循环
        return _p
    except Exception:
        return None


def derive_contract(name: str, is_danger: bool = False) -> Dict[str, Any]:
    """按 butler/policy.py 既有常量与 is_danger 推导默认契约。"""
    tool = str(name or "")
    pol = _policy_module()
    read_only = set(getattr(pol, "READ_ONLY_TOOLS", set()) or ()) if pol else set()
    read_prefixes = tuple(getattr(pol, "READ_ONLY_PREFIXES", ()) or ()) if pol else ()
    write_prefixes = tuple(getattr(pol, "WRITE_PREFIXES", ()) or ()) if pol else ()
    danger_tools = set(getattr(pol, "DANGER_TOOLS", set()) or ()) if pol else set()

    if is_danger or tool in danger_tools:
        if tool in _DESTRUCTIVE_LIKE or tool.startswith(("delete_", "remove_", "clean_", "kill_")):
            return {
                "idempotent": False, "reversible": False, "impact": "destructive",
                "cost": "high", "precondition": "确认目标存在且删除/清理范围正确",
            }
        if tool in _SHELL_LIKE or tool.startswith("win_shell"):
            return {
                "idempotent": False, "reversible": False, "impact": "external",
                "cost": "high", "precondition": "确认命令内容与执行范围",
            }
        return {
            "idempotent": False, "reversible": False, "impact": "write",
            "cost": "mid", "precondition": "确认目标路径与副作用范围",
        }

    if tool in read_only or (read_prefixes and tool.startswith(read_prefixes)):
        return {
            "idempotent": True, "reversible": True, "impact": "read",
            "cost": "low", "precondition": DEFAULT_PRECONDITION,
        }
    if tool in _EXTERNAL_LIKE:
        return {
            "idempotent": False, "reversible": True, "impact": "external",
            "cost": "mid", "precondition": "确认目标地址与请求参数",
        }
    if write_prefixes and tool.startswith(write_prefixes):
        return {
            "idempotent": False, "reversible": True, "impact": "write",
            "cost": "low", "precondition": "确认目标路径正确",
        }
    return {
        "idempotent": False, "reversible": True, "impact": "write",
        "cost": "low", "precondition": DEFAULT_PRECONDITION,
    }


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def normalize_contract(raw: Any, name: str = "", is_danger: bool = False) -> Dict[str, Any]:
    """把显式声明与推导默认值合并，输出合法 5 字段契约（非法值回退默认）。"""
    base = derive_contract(name, is_danger)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except Exception:
            raw = {}
    if not isinstance(raw, dict):
        return base
    out = {
        "idempotent": _as_bool(raw.get("idempotent"), base["idempotent"]),
        "reversible": _as_bool(raw.get("reversible"), base["reversible"]),
        "impact": raw.get("impact") if raw.get("impact") in IMPACTS else base["impact"],
        "cost": raw.get("cost") if raw.get("cost") in COSTS else base["cost"],
        "precondition": str(raw.get("precondition") or base["precondition"]).strip()
        or base["precondition"],
    }
    return out


def contract_from_row(row: Optional[dict]) -> Optional[Dict[str, Any]]:
    """从 tool_center 行记录解析契约；未声明字段用推导值补齐。"""
    if not row:
        return None
    raw = row.get("contract_json")
    parsed: Any = None
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
    if isinstance(parsed, dict) and parsed and all(k in parsed for k in CONTRACT_KEYS):
        # 已规范化过的记录直接返回（仍做一次合法性兜底）
        return normalize_contract(parsed, row.get("name", ""), bool(row.get("is_danger")))
    return normalize_contract(parsed, row.get("name", ""), bool(row.get("is_danger")))


def get_contract(name: str) -> Optional[Dict[str, Any]]:
    """按工具名取契约：优先 DB 里的 contract_json，查不到时按名字推导（未入库也返回）。"""
    try:
        from tool_center import db_manager as _db
        row = _db.fetch_by_name(str(name))
    except Exception:
        row = None
    if row:
        return contract_from_row(row)
    return derive_contract(str(name), False)


def contracts_map(active_only: bool = False) -> Dict[str, Dict[str, Any]]:
    """一次性读出全部工具契约（排序/批量展示用，避免逐条查库）。"""
    try:
        from tool_center import db_manager as _db
        rows = _db.fetch_all(active_only=active_only)
    except Exception:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        c = contract_from_row(r)
        if c is not None:
            out[str(r.get("name") or "")] = c
    return out