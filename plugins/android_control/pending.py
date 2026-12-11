# -*- coding: utf-8 -*-
"""Persistent pending confirmations for package write tools.

Two-step flow:
1. android_pkg_plan writes a token bound to (serial, package, action, mode)
2. android_pkg_disable consumes it once; expired or mismatched tokens are rejected.

This is deliberately file-backed so it survives a backend restart; it is not a UI.
"""
from __future__ import annotations

import json
import os
import time
import uuid

DEFAULT_PATH = "/home/wxh/robot/workspace/android_bridge/pending.json"


def _path() -> str:
    return os.getenv("ANDROID_PENDING_PATH", DEFAULT_PATH)


def _load() -> dict:
    try:
        with open(_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    path = _path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def _cleanup(data: dict) -> dict:
    now = time.time()
    return {k: v for k, v in data.items()
            if isinstance(v, dict) and float(v.get("expires_at") or 0) > now}


def issue(serial: str, package: str, action: str, mode: str,
          ttl_seconds: int = 900, policy_version: str = "",
          evidence_hash: str = "") -> tuple:
    data = _cleanup(_load())
    token = "pkg-" + uuid.uuid4().hex[:12]
    expires = time.time() + max(60, ttl_seconds)
    data[token] = {
        "serial": serial,
        "package": package,
        "action": action,
        "mode": mode,
        "scope": {
            "serial": serial,
            "package": package,
            "action": action,
            "mode": mode,
        },
        "policy_version": policy_version,
        "evidence_hash": evidence_hash,
        "strength": "explicit",
        "created_at": time.time(),
        "expires_at": expires,
    }
    _save(data)
    return token, int(expires)


def consume(token: str, serial: str, package: str, action: str,
            policy_version: str = None) -> dict:
    data = _cleanup(_load())
    rec = data.get(token or "")
    if not rec:
        raise ValueError("confirmation_id 不存在或已过期")
    if rec.get("serial") != serial or rec.get("package") != package:
        raise ValueError("confirmation_id 与 serial/package 不匹配")
    if rec.get("action") != action:
        raise ValueError("confirmation_id 与 action 不匹配")
    if policy_version is not None and rec.get("policy_version") != policy_version:
        del data[token]
        _save(data)
        raise ValueError("策略版本已变更，confirmation_id 失效；请重新 plan")
    del data[token]
    _save(data)
    return rec
