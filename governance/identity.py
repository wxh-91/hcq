# -*- coding: utf-8 -*-
"""可信入口身份解析。

单用户部署的信任边界：
- 回环直连（本机 UI/工具）视为机主 local-admin；
- 经网关转发的请求必须携带与内部令牌一致的 x-hcq-internal，令牌匹配才信任
  x-user-id / x-user-role / x-auth-source 头；
- 其他来源未认证，不能走审批、长任务控制或管理操作。
不存在“从请求体取身份”或“缺失时静默默认管理员”的路径。
"""
from __future__ import annotations

import hmac
import os
import re
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Dict, Optional

from plugins.core_utils.trust import is_loopback

_USER_ID_RE = re.compile(r"^[A-Za-z0-9_.@:-]{1,64}$")
_ROLES = ("admin", "member")
_SECRET_FILE = Path("/mnt/d/dsh-custom/auth-gateway/secret.env")


@dataclass(frozen=True)
class Principal:
    user_id: str = ""
    role: str = ""
    authenticated: bool = False
    source: str = "anonymous"
    peer: str = ""

    def is_admin(self) -> bool:
        return bool(self.authenticated and self.role == "admin" and self.user_id)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def normalize_user_id(raw: Any) -> str:
    uid = str(raw or "").strip()
    return uid if _USER_ID_RE.fullmatch(uid) else ""


def internal_token() -> str:
    env = str(os.environ.get("HCQ_INTERNAL_TOKEN") or "").strip()
    if env:
        return env
    try:
        for line in _SECRET_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("INTERNAL_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def _headers_get(headers: Any, name: str) -> str:
    if headers is None:
        return ""
    try:
        val = headers.get(name)
        if val is not None:
            return str(val).strip()
    except Exception:
        pass
    target = name.lower()
    try:
        items = headers.items()
    except Exception:
        return ""
    for k, v in items:
        if str(k).lower() == target:
            return str(v).strip()
    return ""


def resolve_http_principal(headers: Any, peer_host: str = "", *,
                           token_value: Optional[str] = None,
                           allow_loopback: bool = True) -> Principal:
    peer = str(peer_host or "").strip().strip("[]")
    presented = _headers_get(headers, "x-hcq-internal")
    expected = internal_token() if token_value is None else str(token_value or "")
    if presented:
        if expected and hmac.compare_digest(presented, expected):
            uid = normalize_user_id(_headers_get(headers, "x-user-id")
                                    or _headers_get(headers, "x-owner-ref")
                                    or _headers_get(headers, "x-hcq-user"))
            role = _headers_get(headers, "x-user-role").lower()
            if not uid or role not in _ROLES:
                return Principal(source="invalid_internal_identity", peer=peer)
            source = _headers_get(headers, "x-auth-source") or "gateway"
            return Principal(user_id=uid, role=role, authenticated=True, source=source[:40], peer=peer)
        # 带了内部令牌但不对：无论来源在哪都按未认证处理，避免伪造头穿透回环。
        return Principal(source="invalid_internal_token", peer=peer)

    if allow_loopback and is_loopback(peer):
        return Principal(user_id="local-admin", role="admin", authenticated=True,
                         source="loopback", peer=peer)
    return Principal(source="unauthenticated", peer=peer)


def require_admin(principal: Optional[Principal]) -> bool:
    return bool(principal and principal.is_admin())
