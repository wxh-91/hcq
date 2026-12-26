# -*- coding: utf-8 -*-
"""运行时治理状态：停用（紧急停用/恢复）、受期限约束的应急旁路。"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .evidence import append_event, governance_dir


def _state_path(root: Optional[Any], name: str) -> Path:
    return governance_dir(root) / name


def _load(path: Path, default: Any) -> Any:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, type(default)) else default
    except Exception:
        return default


def _save(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def disabled_state(root: Optional[Any] = None) -> Dict[str, List[str]]:
    data = _load(_state_path(root, "disabled.json"), {})
    out = {"tools": [], "plugins": [], "packages": [], "skills": []}
    for k in out:
        vals = data.get(k) if isinstance(data, dict) else None
        if isinstance(vals, list):
            out[k] = sorted({str(v) for v in vals if str(v).strip()})
    return out


def set_disabled(kind: str, target: str, disabled: bool, *, actor: str, reason: str = "",
                 root: Optional[Any] = None) -> Dict[str, Any]:
    kind = str(kind or "").strip().lower()
    if kind not in ("tools", "plugins", "packages", "skills"):
        raise ValueError("unsupported kind: %s" % kind)
    target = str(target or "").strip()
    if not target:
        raise ValueError("target is required")
    state = disabled_state(root)
    vals = set(state[kind])
    if disabled:
        vals.add(target)
    else:
        vals.discard(target)
    state[kind] = sorted(vals)
    _save(_state_path(root, "disabled.json"), state)
    rec = append_event(kind="lifecycle", action="disable" if disabled else "enable", actor=actor,
                       capability="%s:%s" % (kind, target), decision="disabled" if disabled else "active",
                       reason=reason, meta={"kind": kind, "target": target}, root=root)
    return {"ok": True, "state": state, "evidence_seq": rec.get("seq")}


def is_tool_disabled(tool_name: str, package_id: str = "", root: Optional[Any] = None) -> bool:
    state = disabled_state(root)
    if tool_name in state["tools"] or "tool:%s" % tool_name in state["tools"]:
        return True
    if package_id and (package_id in state["packages"] or package_id.replace("package:", "") in state["packages"]):
        return True
    return False


def is_plugin_disabled(plugin_name: str, root: Optional[Any] = None) -> bool:
    state = disabled_state(root)
    return plugin_name in state["plugins"] or "plugin:%s" % plugin_name in state["plugins"]


def bypass_state(root: Optional[Any] = None) -> Dict[str, Dict[str, Any]]:
    return _load(_state_path(root, "bypasses.json"), {})


def grant_bypass(capability: str, *, approver: str, reason: str, scope: str,
                 ttl_seconds: int = 300, root: Optional[Any] = None) -> Dict[str, Any]:
    if not capability or not approver or not reason or not scope:
        raise ValueError("capability/approver/reason/scope are required")
    ttl = max(1, min(int(ttl_seconds or 300), 3600))
    data = bypass_state(root)
    rec = {"capability": capability, "approver": approver, "reason": reason[:200],
           "scope": scope[:200], "granted_at": time.time(),
           "expires_at": time.time() + ttl}
    data[capability] = rec
    _save(_state_path(root, "bypasses.json"), data)
    ev = append_event(kind="bypass", action="grant", actor=approver, capability=capability,
                      decision="allow", reason=reason, meta=rec, root=root)
    return {"ok": True, "bypass": rec, "evidence_seq": ev.get("seq")}


def revoke_bypass(capability: str, *, actor: str, root: Optional[Any] = None) -> Dict[str, Any]:
    data = bypass_state(root)
    existed = data.pop(capability, None)
    _save(_state_path(root, "bypasses.json"), data)
    ev = append_event(kind="bypass", action="revoke", actor=actor, capability=capability,
                      decision="revoked", meta={"existed": bool(existed)}, root=root)
    return {"ok": True, "removed": bool(existed), "evidence_seq": ev.get("seq")}


def active_bypass(capability: str, tool_name: str = "", root: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    data = bypass_state(root)
    now = time.time()
    for key in (capability, "tool:%s" % tool_name if tool_name else ""):
        if not key:
            continue
        rec = data.get(key)
        if isinstance(rec, dict) and float(rec.get("expires_at") or 0) > now:
            return rec
    return None
