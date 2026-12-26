# -*- coding: utf-8 -*-
"""身份透传守卫（P1）。

设计：
- 身份只来自可信入口（请求头/会话/任务上下文），沿 dz.py -> engine -> hcq_toolhost.py
  透传；绝不从模型输出或工具参数中读取 user_id。
- 工具侧路径白名单：data/public_uploads/ + data/users/<当前 user_id>/；
  无身份时只允许 public_uploads，其余返回 IDENTITY_REQUIRED。
- 路径判定用 realpath + 前缀匹配，天然拦截 .. 与符号链接逃逸。
- 迁移模式：
    shadow （默认）：不改变任何现有执行行为，只记录“如果注入身份会 allow 还是 deny”；
    enforce：真正把身份写入 trust 请求上下文后执行；
    off    ：完全关闭守卫记录与注入。
- 审计日志：user_id / tool / path / decision / mode。

用到的文件：
    config/identity_passthrough.json         模式开关（默认 shadow）
    workspace/identity_shadow.jsonl          shadow 判定流水
    workspace/identity_audit.jsonl           审计流水
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

_USER_ID_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
VALID_MODES = ("off", "shadow", "enforce")
PATH_GUARDED_TOOLS = ("lc_file_extract", "lc_pdf_extract")
DEFAULT_CONFIG = {
    "mode": "shadow",
    "shadow_log": "workspace/identity_shadow.jsonl",
    "audit_log": "workspace/identity_audit.jsonl",
}


def root_dir(root: Optional[Path] = None) -> Path:
    if root is not None:
        return Path(root)
    return Path(os.environ.get("PROJECT_ROOT") or Path(__file__).resolve().parent)


def get_config(root: Optional[Path] = None) -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    path = root_dir(root) / "config" / "identity_passthrough.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            cfg.update({k: v for k, v in data.items() if v is not None})
    except Exception:
        pass
    return cfg


def get_mode(root: Optional[Path] = None) -> str:
    env = str(os.environ.get("HCQ_IDENTITY_MODE") or "").strip().lower()
    if env in VALID_MODES:
        return env
    mode = str(get_config(root).get("mode") or "shadow").strip().lower()
    return mode if mode in VALID_MODES else "shadow"


def set_mode(mode: str, root: Optional[Path] = None) -> bool:
    mode = str(mode or "").strip().lower()
    if mode not in VALID_MODES:
        return False
    path = root_dir(root) / "config" / "identity_passthrough.json"
    cfg = get_config(root)
    cfg["mode"] = mode
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return True


def normalize_user_id(raw: Any) -> str:
    uid = str(raw or "").strip()
    return uid if _USER_ID_RE.fullmatch(uid) else ""


def _under(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:
        return False


def classify_path(root: Optional[Path], tool: str, args: Any, user_id: Any) -> Optional[Dict[str, Any]]:
    """只对路径白名单工具做判定；返回 allow/deny/identity_required 与原因。"""
    if tool not in PATH_GUARDED_TOOLS:
        return None
    raw_path = ""
    if isinstance(args, dict):
        raw_path = str(args.get("path") or "").strip()
    elif isinstance(args, str):
        raw_path = args.strip()
    if not raw_path:
        return {"path": "", "decision": "deny", "reason": "invalid_path",
                "current_decision": "deny", "would_change": False}
    base = root_dir(root)
    real = os.path.realpath(os.path.expanduser(raw_path))
    public_root = os.path.realpath(str(base / "data" / "public_uploads"))
    users_root = os.path.realpath(str(base / "data" / "users"))
    uid = normalize_user_id(user_id)
    in_public = _under(real, public_root)
    in_user = bool(uid) and _under(real, os.path.realpath(str(base / "data" / "users" / uid)))
    current = "allow" if in_public else "deny"
    if in_public or in_user:
        decision, reason = "allow", ("public" if in_public else "user_dir")
    elif not uid:
        decision, reason = "identity_required", "no_identity"
    elif _under(real, users_root):
        decision, reason = "deny", "other_user_dir"
    else:
        decision, reason = "deny", "outside_allowed_roots"
    return {
        "path": raw_path[:240],
        "decision": decision,
        "reason": reason,
        "current_decision": current,
        # 只比较 allow/deny 结论；identity_required 仍属拒绝，不算行为变化
        "would_change": bool((decision == "allow") != (current == "allow")),
    }


def _append_jsonl(root: Optional[Path], rel_path: str, record: Dict[str, Any]) -> None:
    path = root_dir(root) / rel_path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _base_record(tool: str, user_id: str, source: str = "", turn_id: str = "",
                 session_id: str = "") -> Dict[str, Any]:
    return {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "tool": tool,
        "user_id": user_id,
        "identity_present": bool(user_id),
        "source": source,
        "turn_id": turn_id,
        "session_id": session_id,
    }


def record_shadow(root: Optional[Path], tool: str, cls: Dict[str, Any], user_id: str,
                  source: str = "", turn_id: str = "", session_id: str = "",
                  shadow_turn: bool = False) -> None:
    cfg = get_config(root)
    rec = _base_record(tool, user_id, source, turn_id, session_id)
    rec.update({
        "mode": "shadow",
        "path": cls.get("path", ""),
        "decision": cls.get("decision"),
        "current_decision": cls.get("current_decision"),
        "would_change": cls.get("would_change"),
        "reason": cls.get("reason"),
        "shadow_turn": bool(shadow_turn),
    })
    _append_jsonl(root, str(cfg.get("shadow_log") or DEFAULT_CONFIG["shadow_log"]), rec)


def record_audit(root: Optional[Path], mode: str, tool: str, cls: Optional[Dict[str, Any]],
                 user_id: str, result_status: str = "", source: str = "",
                 turn_id: str = "", session_id: str = "") -> None:
    cfg = get_config(root)
    rec = _base_record(tool, user_id, source, turn_id, session_id)
    rec.update({
        "mode": mode,
        "path": (cls or {}).get("path", ""),
        "decision": (cls or {}).get("decision", "not_path_guarded"),
        "reason": (cls or {}).get("reason", ""),
        "current_decision": (cls or {}).get("current_decision", ""),
        "would_change": (cls or {}).get("would_change", False),
        "result_status": result_status,
    })
    _append_jsonl(root, str(cfg.get("audit_log") or DEFAULT_CONFIG["audit_log"]), rec)