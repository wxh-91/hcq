# -*- coding: utf-8 -*-
"""QQ 群 NapCat + 容器隔离路线策略（固化决策；策略落地不等于部署完成）。

多用户群场景以安全边界优先：
  - 机器人运行在容器内，@ 机器人触发任务进入容器；
  - 容器只挂载受限工作目录，不接触宿主机 Windows/WSL、个人文件、安卓、系统控制、密钥；
  - 高危工具与 Windows 控制只留给主人或容器外审批；
  - 群聊交付只发最终产物，脱敏内部路径、日志、密钥、中间 trace；
  - 每个群、每个用户独立 task_scope，按 TTL 定时清理；
  - 限流/排队/预算数值未定，待调研与用户讨论后决定，当前不作为硬门禁；
  - QQ 号作为身份；群主/管理员/群友一视同仁为普通用户，管理员只来自唯一管理员显式提升；
  - 群聊只记录成员 @ 机器人的聊天；只要 @ 即触发，@ 后符号/空内容不影响触发；
  - 群聊只做聊天/情绪价值，不承载工作流与交付物；工作流与交付物走好友私聊。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

_DEFAULT_POLICY: Dict[str, Any] = {
    "route": "napcat",
    "deployment_status": "policy_only_not_deployed",
    "isolation_evidence_required_before_deployment": True,
    "runtime_isolation": {
        "containerized": True,
        "base_runtime": "napcat",
        "trigger": "group_at_bot_enters_container",
        "mounts": [{"name": "task_workdir", "mode": "rw", "scope": "per_group_user"}],
        "no_host_access": True,
        "forbidden_access": ["windows_host", "wsl_host", "personal_files", "android",
                             "system_control", "keys_and_secrets"],
        "high_risk_tools": "owner_only_or_external_approval",
        "windows_control": "owner_only_outside_container",
        "blocked_tool_categories": ["host", "windows", "android", "system", "key", "secret", "network_admin"],
        "blocked_tool_prefixes": ["win_", "windows_", "android_", "adb_", "shell", "powershell", "host_"],
    },
    "group_delivery": {
        "final_products_only": True,
        "redact_content": True,
        "forbidden_content": ["internal_paths", "logs", "keys_and_secrets", "intermediate_trace"],
    },
    "group_trigger": {
        "mode": "group_at_bot",
        "at_only_triggers": True,
        "trailing_space_or_punctuation_ignored": True,
        "empty_at_responds": True,
        "empty_at_reply_style": "contextual_no_awkward_silence",
        "fixed_templates": False,
    },
    "identity": {
        "user_identity": "qq_number",
        "group_roles_equal": ["owner", "admin", "member"],
        "default_permission": "normal_user",
        "group_role_maps_to_admin": False,
        "admin_source": "unique_admin_explicit_promotion_only",
        "admin_permission": "admin",
    },
    "task_scope": {
        "per_group": True, "per_user": True,
        "key_format": "qq_group:{group_id}:user:{qq_id}",
        "cleanup_ttl_hours": 24, "cleanup_interval_minutes": 60,
    },
    "resource_controls": {
        "status": "pending_research_and_user_discussion", "enforced": False,
        "rate_limit_per_minute": None, "max_queue_per_group": None,
        "daily_token_budget_per_user": None, "daily_token_budget_per_group": None,
        "real_api_cost_guard": "pending",
    },
    "data_boundary": {
        "record_scope": "group_member_at_bot_ai_chat_only",
        "exclude": ["group_settings", "announcements", "member_management",
                    "group_events", "unrelated_group_chatter"],
        "principles": ["least_necessary", "auditable", "refusable"],
    },
    "responsibility_split": {
        "group": {"purpose": ["chat", "emotional_value"], "carries_workflow": False, "carries_deliverables": False},
        "private": {"requires_friend": True, "carries_workflow": True, "carries_deliverables": True},
    },
    "meme_database": {
        "is_qq_test_prerequisite": False,
        "strategy": "stabilize_qq_first_then_add",
        "must_not_bypass_data_boundary_or_approval": True,
    },
    "multi_user_extension_policy": {
        "default_class": "local_only",
        "extension_classes": {},
    },
    "safety_priority": "security_boundary",
}


def _root(root: Optional[Any] = None) -> Path:
    if root is not None:
        return Path(root)
    return Path(os.environ.get("PROJECT_ROOT") or Path(__file__).resolve().parent.parent)


def _merge(base: Any, override: Any) -> Any:
    if isinstance(base, dict) and isinstance(override, dict):
        out = dict(base)
        for k, v in override.items():
            out[k] = _merge(base.get(k), v) if k in base else v
        return out
    return override if override is not None else base


def load_policy(root: Optional[Any] = None) -> Dict[str, Any]:
    path = _root(root) / "config" / "qq_group_policy.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    return _merge(_DEFAULT_POLICY, data if isinstance(data, dict) else {})


def normalize_qq(raw: Any) -> str:
    s = str(raw if raw is not None else "").strip()
    if s.lower().startswith("qq:"):
        s = s[3:].strip()
    return s


def resolve_principal(qq_id: Any, *, group_role: str = "member", unique_admin_qq: Any = "",
                      root: Optional[Any] = None) -> Dict[str, Any]:
    """QQ 群身份解析：群角色不授予管理员，只有唯一管理员显式提升才为 admin。"""
    qq = normalize_qq(qq_id)
    role = str(group_role or "member").strip().lower()
    if role not in ("owner", "admin", "member"):
        role = "member"
    admin_qq = normalize_qq(unique_admin_qq)
    is_admin = bool(admin_qq) and bool(qq) and qq == admin_qq
    policy = load_policy(root)
    ident = policy.get("identity") or {}
    return {
        "user_id": "qq:%s" % qq if qq else "",
        "qq": qq,
        "group_role": role,
        "is_admin": is_admin,
        "permission": str(ident.get("admin_permission") or "admin") if is_admin
                      else str(ident.get("default_permission") or "normal_user"),
        "group_role_grants_admin": False,
        "admin_source": "unique_admin_explicit_promotion" if is_admin else "none",
    }


def task_scope(group_id: Any, qq_id: Any, *, root: Optional[Any] = None) -> str:
    policy = load_policy(root)
    fmt = str((policy.get("task_scope") or {}).get("key_format") or "qq_group:{group_id}:user:{qq_id}")
    return fmt.format(group_id=str(group_id).strip(), qq_id=normalize_qq(qq_id))


def scope_ttl_hours(root: Optional[Any] = None) -> float:
    policy = load_policy(root)
    return float((policy.get("task_scope") or {}).get("cleanup_ttl_hours") or 24)


def expired_scopes(scopes: Dict[str, float], *, now: Optional[float] = None,
                   root: Optional[Any] = None) -> List[str]:
    """给定 {scope: last_active_epoch}，返回已超过 TTL 应清理的 scope。"""
    now = time.time() if now is None else float(now)
    ttl = scope_ttl_hours(root) * 3600.0
    return sorted(k for k, ts in (scopes or {}).items() if now - float(ts or 0) > ttl)


_TRIGGER_PUNCT = " \t\r\n\u3000,，.。!！?？~～、;；:：'\"“”‘’()（）[]【】<>《》…—-"


def _extract_text(event: Dict[str, Any]) -> str:
    segs = event.get("message")
    if isinstance(segs, list):
        parts: List[str] = []
        for seg in segs:
            if isinstance(seg, dict) and seg.get("type") == "text":
                data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                parts.append(str(data.get("text") or ""))
        if parts:
            return "".join(parts)
    if isinstance(segs, str):
        text = segs
    else:
        text = str(event.get("raw_message") or "")
    # 去掉 CQ at 码，只保留真实文本
    text = re.sub(r"\[CQ:at,[^\]]*\]", "", text)
    return text


def parse_group_trigger(event: Any, bot_qq: Any = "", *, root: Optional[Any] = None,
                        bot_name: str = "") -> Dict[str, Any]:
    """解析群 @ 触发：只要有 @ 即触发；@ 后空格/标点/空内容都不影响触发。

    兼容两种形态：
    1) OneBot at 消息段（标准 QQ 选择成员 @）；
    2) 群友手打的纯文本 "@机器人昵称 ..."（QQ 未转成 at 段时仍可触发）。
    """
    result = {"triggered": False, "text": "", "empty_after_at": False, "reason": ""}
    if not isinstance(event, dict):
        result["reason"] = "INVALID_EVENT"
        return result
    if str(event.get("post_type") or "message") != "message":
        result["reason"] = "NOT_MESSAGE_EVENT"
        return result
    if str(event.get("message_type") or "") != "group":
        result["reason"] = "NOT_GROUP_MESSAGE"
        return result
    if str(event.get("sub_type") or "normal") == "notice":
        result["reason"] = "GROUP_NOTICE"
        return result
    bot = normalize_qq(bot_qq or event.get("self_id") or "")
    triggered = bool(event.get("at_bot"))
    segs = event.get("message")
    if not triggered and isinstance(segs, list):
        for seg in segs:
            if isinstance(seg, dict) and seg.get("type") == "at":
                data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                if not bot or normalize_qq(data.get("qq")) == bot:
                    triggered = True
                    break
    raw_all = str(event.get("raw_message") or "")
    if not triggered and isinstance(segs, str):
        raw_all = segs + " " + raw_all
    if not triggered and bot:
        if ("[CQ:at,qq=%s]" % bot) in raw_all or re.search(r"(^|\s)@%s(\s|$)" % re.escape(bot), raw_all):
            triggered = True
    plain_text = ""
    if not triggered:
        plain_text = _extract_text(event).strip()
        names = []
        bn = str(bot_name or "").strip()
        if bn:
            names.append(bn)
        if bot:
            names.append(bot)
        for _name in names:
            for _at in ("@", "＠"):
                _prefix = _at + _name
                if plain_text.startswith(_prefix):
                    _rest = plain_text[len(_prefix):]
                    if _rest == "" or _rest[0] in _TRIGGER_PUNCT or _rest[0].isspace():
                        triggered = True
                        break
            if triggered:
                break
            if triggered:
                break
    if not triggered:
        result["reason"] = "NOT_AT_BOT"
        return result
    if plain_text:
        # 去掉手打 @昵称 前缀，只保留正文
        for _name in ([str(bot_name or "").strip()] if str(bot_name or "").strip() else []) + ([bot] if bot else []):
            for _at in ("@", "＠"):
                _prefix = _at + _name
                if plain_text.startswith(_prefix):
                    plain_text = plain_text[len(_prefix):]
                    break
        text = plain_text.strip(_TRIGGER_PUNCT)
    else:
        text = _extract_text(event).strip(_TRIGGER_PUNCT)
    result["triggered"] = True
    result["text"] = text[:4000]
    result["empty_after_at"] = (text == "")
    result["reason"] = "AT_BOT_TRIGGERED_EMPTY" if not text else "AT_BOT_TRIGGERED"
    return result


def is_recordable_group_message(event: Any, bot_qq: Any = "", *, root: Optional[Any] = None,
                                bot_name: str = "") -> bool:
    """只记录群成员 @ 机器人的聊天；群事件/公告/成员管理/无关群聊一律不记录。"""
    if not isinstance(event, dict):
        return False
    # 注意：NapCat 普通群消息事件本身带 group_name 字段，不能因此拒收；
    # 群名不进入记录，sanitize_group_record 只输出最小白名单字段。
    forbidden_keys = {"announcement", "group_notice", "member_list",
                      "members", "group_settings", "operation", "target_id"}
    if forbidden_keys.intersection(set(event.keys())):
        return False
    return bool(parse_group_trigger(event, bot_qq, root=root, bot_name=bot_name).get("triggered"))


def sanitize_group_record(event: Dict[str, Any], bot_qq: Any = "", *,
                          root: Optional[Any] = None, bot_name: str = "") -> Optional[Dict[str, Any]]:
    """只保留群成员与 AI 对话所需最小字段；不符合边界返回 None。"""
    if not is_recordable_group_message(event, bot_qq, root=root, bot_name=bot_name):
        return None
    parsed = parse_group_trigger(event, bot_qq, root=root, bot_name=bot_name)
    return {
        "surface": "qq_group",
        "group_id": str(event.get("group_id") or ""),
        "user_id": "qq:%s" % normalize_qq(event.get("user_id")),
        "message_id": event.get("message_id"),
        "timestamp": event.get("time"),
        "text": parsed.get("text") or "",
    }


_PATH_RE = re.compile(r"(?:(?:[A-Za-z]:\\|/home/|/mnt/|/root/|/tmp/|/var/|/etc/)[^\s`'\"<>|]+)")
_KEY_RE = re.compile(r"(?i)\b(?:sk-[A-Za-z0-9_-]{8,}|bearer\s+[A-Za-z0-9._-]{8,}|(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S+)")
_TRACE_RE = re.compile(r"(?im)^\s*(?:\[?trace\]?|trace_id|span_id|stack trace|日志|log)\s*[:：].*$")


def sanitize_group_delivery(text: Any, *, root: Optional[Any] = None) -> str:
    """群聊只发最终产物：脱敏内部路径、日志、密钥和中间 trace。"""
    s = str(text or "")
    s = _TRACE_RE.sub("", s)
    s = _PATH_RE.sub("[内部路径已脱敏]", s)
    s = _KEY_RE.sub("[敏感信息已脱敏]", s)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    return s


def classify_request(surface: str, intent: str, *, is_friend: bool = False,
                     root: Optional[Any] = None) -> Dict[str, Any]:
    """群聊仅聊天/情绪价值；工作流与交付物必须好友私聊。"""
    surf = str(surface or "").strip().lower()
    kind = str(intent or "chat").strip().lower()
    workflow = kind in ("workflow", "deliverable", "agent_task", "work")
    if surf == "group":
        if workflow:
            return {"allowed": False, "reason": "GROUP_CHAT_ONLY_CHAT_AND_EMOTION",
                    "redirect": "private", "requires_friend": True,
                    "message": "群聊只提供聊天与情绪价值，工作流和交付物请先加好友后私聊发起"}
        return {"allowed": True, "reason": "GROUP_CHAT_ALLOWED"}
    if surf == "private":
        if workflow and not is_friend:
            return {"allowed": False, "reason": "FRIEND_REQUIRED_FOR_WORKFLOW",
                    "redirect": "friend_request",
                    "message": "请先与 AI 建立好友关系，再在私聊中发起工作流并接收交付物"}
        return {"allowed": True, "reason": "PRIVATE_CHAT_ALLOWED"}
    return {"allowed": False, "reason": "UNKNOWN_SURFACE"}


def tool_allowed_in_group(tool_name: str, *, is_danger: bool = False, category: str = "",
                          is_owner: bool = False, external_approval: bool = False,
                          root: Optional[Any] = None) -> Dict[str, Any]:
    """群容器场景工具准入：高危工具/宿主控制只允许主人或容器外审批。"""
    policy = load_policy(root)
    iso = policy.get("runtime_isolation") or {}
    name = str(tool_name or "").strip().lower()
    cat = str(category or "").strip().lower()
    blocked_cats = set(str(x).lower() for x in (iso.get("blocked_tool_categories") or []))
    blocked_prefixes = tuple(str(x).lower() for x in (iso.get("blocked_tool_prefixes") or []))
    blocked = bool(is_danger) or cat in blocked_cats or (bool(blocked_prefixes) and name.startswith(blocked_prefixes))
    if not blocked:
        return {"allowed": True, "reason": "SAFE_IN_CONTAINER"}
    if is_owner or external_approval:
        return {"allowed": True, "reason": "OWNER_OR_EXTERNAL_APPROVAL",
                "outside_container_required": True}
    return {"allowed": False, "reason": "HIGH_RISK_OWNER_OR_EXTERNAL_APPROVAL_ONLY"}


def resource_controls(root: Optional[Any] = None) -> Dict[str, Any]:
    return dict(load_policy(root).get("resource_controls") or {})


def classify_extension_for_multi_user(capability: str, *, root: Optional[Any] = None) -> Dict[str, Any]:
    """未准入扩展进入多用户场景前的性质分类；未分类默认 local_only（失败关闭）。"""
    policy = load_policy(root)
    mup = policy.get("multi_user_extension_policy") or {}
    classes = mup.get("extension_classes") if isinstance(mup.get("extension_classes"), dict) else {}
    cls = str(classes.get(capability) or mup.get("default_class") or "local_only")
    allowed = cls == "general_under_boundary"
    return {
        "capability": capability,
        "class": cls,
        "allowed_in_multi_user": allowed,
        "within_security_boundary_required": True,
        "old_local_tool_blocked": not allowed,
        "note": ("通用型工具可在安全边界内下放" if allowed
                 else "本地型/未分类旧工具不允许进入多用户场景；多用户场景需新增插件或自写工具"),
    }


def multi_user_extension_report(capabilities: List[str], *, root: Optional[Any] = None) -> Dict[str, Any]:
    items = [classify_extension_for_multi_user(c, root=root) for c in capabilities]
    allowed = [i["capability"] for i in items if i["allowed_in_multi_user"]]
    blocked = [i["capability"] for i in items if not i["allowed_in_multi_user"]]
    return {"items": items, "allowed": allowed, "blocked": blocked,
            "summary": {"total": len(items), "allowed": len(allowed), "blocked": len(blocked)}}


def message_channel_policy(*, root: Optional[Any] = None) -> Dict[str, Any]:
    """唯一消息通道 owner 策略（2026-12-23 用户确认方案）。

    10 号准入前：qq_bridge 是生产唯一消息通道；
    10 号准入后：切换为 dsh-onebot-qq，且必须先完成真实 NapCat/QQ 验收（2026-12-26 已切）；
    dsh-qq-access 始终只能做活人感 sidecar，不得承担消息通道、自动回复或第二主记忆。
    """
    section = load_policy(root).get("message_channel_owner") or {}
    return {
        "decision_date": str(section.get("decision_date") or "2026-12-23"),
        "current_owner": str(section.get("current_owner") or "qq_bridge"),
        "current_owner_kind": str(section.get("current_owner_kind") or "hcq_runtime"),
        "current_owner_status": str(section.get("current_owner_status") or "sole_production_message_channel"),
        "future_owner": str(section.get("future_owner") or "dsh-onebot-qq@0.12.1"),
        "future_owner_switch_condition": str(
            section.get("future_owner_switch_condition")
            or "only_after_10_plugin_admitted_and_real_napcat_qq_verified"
        ),
        "sidecar_only": list(section.get("sidecar_only") or ["dsh-qq-access@1.6.8"]),
        "sidecar_allowed_capabilities": list(section.get("sidecar_allowed_capabilities") or []),
        "sidecar_forbidden_capabilities": list(section.get("sidecar_forbidden_capabilities") or []),
        "single_owner_required": bool(section.get("single_owner_required", True)),
    }


def plugin_role_allowed(plugin_id: str, capability: str, *, root: Optional[Any] = None) -> Dict[str, Any]:
    """判断插件能力是否被唯一通道策略允许（失败关闭）。"""
    policy = message_channel_policy(root=root)
    pid = str(plugin_id or "").strip()
    cap = str(capability or "").strip().lower()

    def _same_plugin(candidate: str, declared: Any) -> bool:
        """只认精确插件名或同包名的 @version 形式，避免前缀伪装成 owner/sidecar。"""
        decl = str(declared or "").strip()
        if not decl:
            return False
        return candidate == decl or candidate.split("@", 1)[0] == decl.split("@", 1)[0]

    sidecars = [str(x) for x in policy.get("sidecar_only") or []]
    is_sidecar = any(_same_plugin(pid, s) for s in sidecars)
    if is_sidecar:
        allowed = cap in set(str(x).lower() for x in policy.get("sidecar_allowed_capabilities") or [])
        return {"allowed": bool(allowed), "role": "sidecar",
                "reason": "SIDECAR_CAPABILITY_ALLOWED" if allowed else "SIDECAR_FORBIDDEN_CAPABILITY"}
    is_owner = _same_plugin(pid, policy.get("current_owner")) or \
        _same_plugin(pid, policy.get("future_owner"))
    if is_owner:
        return {"allowed": True, "role": "owner", "reason": "MESSAGE_CHANNEL_OWNER"}
    return {"allowed": False, "role": "unknown", "reason": "UNKNOWN_PLUGIN_ROLE_FAIL_CLOSED"}