# -*- coding: utf-8 -*-
"""Tool receipt ledger — 工具执行事实的独立账本。

目的：模型看到的自然语言总结可能丢失、被截断或被上下文压缩；工具到底执行了
什么、成功还是失败，必须由代码层单独记录。每个请求有独立 turn_id，收据只
按本轮读取，避免旧动作污染新对话。

账本只写本地 workspace，不放数据库、不进模型上下文全文；summary 只给短摘要。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from typing import Dict, List, Optional

_ROOT = os.environ.get("PROJECT_ROOT") or os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
LEDGER_PATH = os.path.join(_ROOT, "workspace", "tool_ledger.jsonl")
_LOCK = threading.Lock()
_SENSITIVE_KEYS = ("token", "secret", "password", "api_key", "confirmation_id")


def _clip(value, limit: int = 240) -> str:
    text = "" if value is None else str(value)
    return text if len(text) <= limit else text[:limit] + "...(截断)"


def _brief_args(args) -> dict:
    if not isinstance(args, dict):
        return {"_raw": _clip(args, 200)}
    out = {}
    for k, v in args.items():
        if str(k).lower() in _SENSITIVE_KEYS:
            out[k] = "***"
        elif isinstance(v, (dict, list)):
            out[k] = _clip(json.dumps(v, ensure_ascii=False), 240)
        else:
            out[k] = _clip(v, 240)
    return out


def infer_status(result) -> str:
    text = str(result)
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            ec = data.get("error_code")
            if ec not in (None, 0, "0", "", "OK", "ok"):
                return "error"
            if data.get("status") == "error" or data.get("ok") is False:
                return "error"
            _err_text = "%s\n%s" % (data.get("stdout") or "", data.get("stderr") or "")
            _hard_fail = (
                "inaccessible or not found", "cannot run as root",
                "Permission denied", "No such file or directory",
                "not found", "执行失败", "错误", "失败",
            )
            if _err_text.strip() and any(m in _err_text for m in _hard_fail):
                return "error"
            if data.get("status") in ("success", "ok") or data.get("ok") is True:
                return "success"
    except Exception:
        pass
    markers = ('"status": "error"', '"status":"error"', '"ok": false', "执行失败", "执行异常", "超时",
               "inaccessible or not found", "cannot run as root", "Permission denied")
    return "error" if any(m in text for m in markers) else "success"


def record(tool: str, args, result, turn_id: str = "", call_id: str = "",
           session_id: str = "") -> None:
    """追加一条执行收据；失败不能影响主流程。"""
    try:
        os.makedirs(os.path.dirname(LEDGER_PATH), exist_ok=True)
        item = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "receipt_id": "rc-" + uuid.uuid4().hex[:10],
            "turn_id": turn_id or "",
            "session_id": str(session_id or ""),
            "call_id": call_id or "",
            "tool": str(tool),
            "status": infer_status(result),
            "args": _brief_args(args),
            "result": _clip(result, 600),
        }
        # P5：写文件类工具标记 saved（已留快照）；其他工具标 not_reversible
        try:
            from plugins.core_utils import file_snapshot as _fs
            _handle = _fs.consume_last()
            if _handle and _handle.get("status") == "saved" and _handle.get("ids"):
                item["snapshot"] = "saved"
                item["snapshot_ids"] = list(_handle.get("ids") or [])
            elif _fs.is_file_mutation(tool, args):
                item["snapshot"] = "snapshot"
            else:
                item["snapshot"] = "not_reversible"
        except Exception:
            item["snapshot"] = "not_reversible"
        with _LOCK:
            with open(LEDGER_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
    except Exception:
        pass


def tail(limit: int = 20) -> List[Dict]:
    try:
        if not os.path.exists(LEDGER_PATH):
            return []
        with _LOCK:
            with open(LEDGER_PATH, "r", encoding="utf-8") as f:
                lines = f.readlines()[-max(1, int(limit)):]
        return [json.loads(x) for x in lines if x.strip()]
    except Exception:
        return []


def _render(items: List[Dict]) -> str:
    lines = ["[TOOL_RECEIPTS] 代码层执行收据（不是模型推测；以此为准）"]
    for x in items:
        args = json.dumps(x.get("args") or {}, ensure_ascii=False)
        lines.append(
            "%s | %s | %s | %s | %s | %s"
            % (x.get("receipt_id"), x.get("ts"), x.get("tool"), x.get("status"), args, x.get("result"))
        )
    return "\n".join(lines)


def summary_for_turn(turn_id: str, limit: int = 16) -> str:
    if not turn_id:
        return ""
    items = [x for x in tail(max(limit, 40)) if x.get("turn_id") == turn_id]
    if not items:
        return ""
    return _render(items[-limit:])


_RECEIPT_ID_RE = re.compile(r"rc-[0-9a-f]{10}")
_SUCCESS_WORDS = ("已成功", "已完成", "执行成功", "root 成功", "root成功", "获取到 root", "获取到root", "success")


def verify_reply(reply: str, turn_id: str, limit: int = 12) -> str:
    """代码层核对模型最终回复：引用不存在的收据 ID，或有失败收据却宣称成功，都要补真实账本。

    返回空串表示无需纠正；否则返回追加给用户的真实收据块。
    """
    if not reply or not turn_id:
        return ""
    items = [x for x in tail(max(limit, 40)) if x.get("turn_id") == turn_id][-limit:]
    if not items:
        return ""
    actual_ids = {x.get("receipt_id") for x in items}
    cited_ids = set(_RECEIPT_ID_RE.findall(reply))
    unknown = sorted(cited_ids - actual_ids)
    has_error = any(x.get("status") == "error" for x in items)
    claims_success = any(w in reply for w in _SUCCESS_WORDS)
    reasons = []
    if unknown:
        reasons.append("模型引用了本轮账本中不存在的收据 ID：%s" % "、".join(unknown))
    if has_error and claims_success and not cited_ids:
        reasons.append("本轮存在失败收据，但回复宣称成功且未引用任何收据 ID")
    if not reasons:
        return ""
    return "\n\n[TOOL_RECEIPTS 系统核对] " + "；".join(reasons) + "。以下是代码层真实收据：\n" + _render(items)
