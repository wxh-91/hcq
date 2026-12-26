# -*- coding: utf-8 -*-
"""Butler autonomy policy skeleton (L0-L3).

The engine is deliberately deterministic: the model proposes a tool call, this
module decides how much friction it gets.  Default mode is ``audit`` — every
decision is logged, risky calls get one short warning, and nothing is blocked.
``shadow`` exists for silent observation; ``enforce`` is opt-in for the day the
owner wants hard blocks again.
"""
from __future__ import annotations

import json
import logging
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[3]
CONFIG_PATH = Path(os.getenv("HCQ_AUTONOMY_CONFIG") or (ROOT / "config" / "autonomy.json"))

DEFAULT_CONFIG: Dict[str, Any] = {
    "version": 1,              # 规则配置版本，随审计日志记录
    "mode": "audit",           # audit | shadow | enforce
    "block_level": 3,          # 仅 enforce：>= 该等级直接拦截
    "warn_level": 2,           # audit/enforce：>= 该等级附一句提醒
    "overrides": {},           # {"tool_name": {"level": 2, "reversible": false}}
    "extra_catastrophic": [],  # 追加正则
}

READ_ONLY_TOOLS = {
    "read_file", "list_dir", "list_files", "search_files", "grep", "find",
    "web_search", "lc_web_search", "search_and_read", "read_webpage",
    "query_knowledge", "recall_conversation", "get_current_time",
    "download_task_status", "list_scheduled_tasks", "list_models",
    "ffprobe", "inspect_image", "ocr_image",
}

READ_ONLY_PREFIXES = (
    "read_", "list_", "get_", "search_", "query_", "recall_", "inspect_",
    "show_", "check_", "status_", "download_task_status",
)

WRITE_PREFIXES = (
    "write_", "append_", "replace_", "insert_", "delete_line", "mkdir",
    "copy_", "move_", "rename_", "download_", "extract_", "convert_",
    "save_", "export_", "create_", "upload_",
)

CATASTROPHIC_PATTERNS = [
    r"rm\s+(-[a-zA-Z]*[rf][a-zA-Z]*\s+)+(/|/\*|~|~/\*)(\s|$)",
    r"rm\s+-rf\s+--no-preserve-root",
    r"\bmkfs(\.\w+)?\b",
    r"\bdd\b[^\n]*\bof=/dev/",
    r"\bdiskpart\b",
    r"\bformat\s+[a-zA-Z]:",
    r"\bbcdedit\b",
    r"\bvssadmin\s+delete\b",
    r"\breg\s+delete\s+HKLM",
    r"\b(shutdown|reboot|poweroff|halt)\b",
    r":\(\)\s*\{\s*:\|:&\s*\};:",
    r">\s*/dev/sd[a-z]",
    r"\bdel\s+/[fsq].*[a-zA-Z]:\\",
    r"\bRemove-Item\b[^\n]*-Recurse[^\n]*[a-zA-Z]:\\",
    r"\bchmod\s+-R\s+777\s+/",
]

DESTRUCTIVE_PATTERNS = [
    r"\brm\b", r"\bmv\b", r"\btruncate\b", r"\bshred\b", r"\bwipe\b",
    r"\bkill(all)?\b", r"\bpkill\b", r"\bsystemctl\s+(stop|disable|mask)\b",
    r"\bservice\s+\S+\s+stop\b", r"\biptables\b", r"\bchown\s+-R\b",
    r"\bchmod\s+-R\b", r"\bdd\b",
]

# 工具名兜底：即使注册元数据漏了 is_danger，也不能把删除/停机当可逆写
DANGER_TOOLS = {
    "aup_execute_shell", "execute_shell", "aup_run_bash_script", "win_shell",
    "delete_file", "delete_dir", "move_file", "remove_file", "rename_file",
    "kill_process", "kill_all_processes",
}

_CMD_KEYS = ("cmd", "command", "shell_command", "script", "script_content",
             "code", "cmdline", "shell")

LEVEL_LABELS = {0: "L0 只读", 1: "L1 可逆写", 2: "L2 不可逆", 3: "L3 灾难性"}


@dataclass
class RiskAssessment:
    tool: str
    level: int
    label: str
    reversible: bool
    reason: str
    command: str = ""
    matched: str = ""


@dataclass
class Decision:
    tool: str
    level: int
    label: str
    mode: str
    blocked: bool = False
    warning: str = ""
    reason: str = ""
    would_block: bool = False
    decision_id: str = ""
    policy_version: Any = 1

    def as_dict(self) -> Dict[str, Any]:
        return {
            "tool": self.tool, "level": self.level, "label": self.label,
            "mode": self.mode, "blocked": self.blocked, "warning": self.warning,
            "reason": self.reason, "would_block": self.would_block,
            "decision_id": self.decision_id, "policy_version": self.policy_version,
        }


_cfg_cache: Dict[str, Any] = {"mtime": None, "data": None}


def load_config() -> Dict[str, Any]:
    if not CONFIG_PATH.exists():
        return dict(DEFAULT_CONFIG)
    try:
        mtime = CONFIG_PATH.stat().st_mtime
    except OSError:
        return dict(DEFAULT_CONFIG)
    if _cfg_cache["mtime"] == mtime and _cfg_cache["data"] is not None:
        return dict(_cfg_cache["data"])
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(data or {})
    except Exception as exc:
        logger.warning("[butler.policy] 配置读取失败，使用默认值: %s", exc)
        cfg = dict(DEFAULT_CONFIG)
    _cfg_cache["mtime"] = mtime
    _cfg_cache["data"] = cfg
    return dict(cfg)


def _extract_command(args: Dict[str, Any]) -> str:
    for key in _CMD_KEYS:
        value = (args or {}).get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _match(patterns: List[str], text: str) -> str:
    for pattern in patterns:
        try:
            if re.search(pattern, text, flags=re.IGNORECASE):
                return pattern
        except re.error:
            continue
    return ""


def classify(tool_name: str, args: Optional[Dict[str, Any]] = None,
             *, is_danger: bool = False, config: Optional[Dict[str, Any]] = None,
             contract: Optional[Dict[str, Any]] = None) -> RiskAssessment:
    cfg = config or load_config()
    tool = str(tool_name or "")
    args = args or {}
    cmd = _extract_command(args)

    override = (cfg.get("overrides") or {}).get(tool) or {}

    # 命令特征优先于工具覆盖：覆盖只能调“默认等级”，不能把 rm -rf / 降成 L2
    if cmd:
        catastrophic = _match(list(CATASTROPHIC_PATTERNS) + list(cfg.get("extra_catastrophic") or []), cmd)
        if catastrophic:
            return RiskAssessment(tool, 3, "L3 灾难性", False,
                                  "命中灾难性命令特征", cmd, catastrophic)
        destructive = _match(DESTRUCTIVE_PATTERNS, cmd)
        if destructive:
            return RiskAssessment(tool, 2, "L2 不可逆", False,
                                  "命中删除/停机/权限类命令特征", cmd, destructive)

    if "level" in override:
        level = max(0, min(int(override.get("level")), 3))
        return RiskAssessment(
            tool=tool, level=level, label=LEVEL_LABELS.get(level, "L%d" % level),
            reversible=bool(override.get("reversible", level <= 1)),
            reason=str(override.get("reason") or "配置覆盖"), command=cmd,
        )

    # P3 工具契约优先：impact/reversible 由声明（或按 policy 既有规则推导的默认值）提供
    if contract is None:
        try:
            from tool_center.registry_manager import get_tool_contract
            contract = get_tool_contract(tool)
        except Exception:
            contract = None
    if isinstance(contract, dict) and contract.get("impact"):
        impact = str(contract.get("impact") or "")
        rev = bool(contract.get("reversible", True))
        if impact == "read":
            return RiskAssessment(tool, 0, "L0 只读", True, "工具契约：只读", cmd)
        if impact == "destructive":
            return RiskAssessment(tool, 2, "L2 不可逆", rev,
                                  "工具契约：破坏性操作", cmd)
        if impact == "write":
            if rev:
                return RiskAssessment(tool, 1, "L1 可逆写", True, "工具契约：可逆写操作", cmd)
            return RiskAssessment(tool, 2, "L2 不可逆", False, "工具契约：不可逆写操作", cmd)
        if impact == "external":
            if rev:
                return RiskAssessment(tool, 1, "L1 外部调用", True, "工具契约：外部调用（可逆）", cmd)
            return RiskAssessment(tool, 2, "L2 不可逆", False, "工具契约：外部调用（不可逆）", cmd)

    if is_danger or tool in DANGER_TOOLS:
        return RiskAssessment(tool, 2, "L2 不可逆", False, "工具声明/登记为高危", cmd)
    if tool in READ_ONLY_TOOLS or tool.startswith(READ_ONLY_PREFIXES):
        return RiskAssessment(tool, 0, "L0 只读", True, "只读工具", cmd)
    if tool.startswith(WRITE_PREFIXES):
        return RiskAssessment(tool, 1, "L1 可逆写", True, "写文件/下载类工具", cmd)
    return RiskAssessment(tool, 1, "L1 可逆写", True, "未知工具按可逆写处理", cmd)


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def evaluate_tool_call(tool_name: str, args: Optional[Dict[str, Any]] = None,
                       sender_id: str = "", *, is_danger: bool = False) -> Decision:
    cfg = load_config()
    assessment = classify(tool_name, args, is_danger=is_danger, config=cfg)
    mode = str(cfg.get("mode") or "audit").lower()
    if mode not in ("audit", "shadow", "enforce"):
        mode = "audit"
    block_level = max(0, min(_as_int(cfg.get("block_level"), 3), 3))
    warn_level = max(0, min(_as_int(cfg.get("warn_level"), 2), 3))

    blocked = mode == "enforce" and assessment.level >= block_level
    warning = ""
    if mode in ("audit", "enforce") and assessment.level >= warn_level and not blocked:
        warning = ("⚠️ 高风险操作（%s）：%s —— 已执行，请留意结果。"
                   % (assessment.label, assessment.tool))
    reason = assessment.reason
    if blocked:
        reason = "自主策略拦截 %s：%s" % (assessment.label, assessment.reason)

    decision = Decision(
        tool=assessment.tool, level=assessment.level, label=assessment.label,
        mode=mode, blocked=blocked, warning=warning, reason=reason,
        would_block=(mode in ("audit", "shadow") and assessment.level >= block_level),
        decision_id="dec-" + uuid.uuid4().hex[:12],
        policy_version=cfg.get("version", DEFAULT_CONFIG["version"]),
    )
    if decision.would_block and mode == "shadow":
        logger.warning("[butler.policy][shadow] %s L%d %s sender=%s | %s | WOULD_BLOCK | %s v%s",
                       assessment.tool, assessment.level, assessment.label,
                       sender_id or "-", assessment.reason,
                       decision.decision_id, decision.policy_version)
    elif mode in ("audit", "enforce") and assessment.level >= warn_level:
        logger.warning("[butler.policy][%s] %s L%d %s sender=%s | %s | %s v%s",
                       mode, assessment.tool, assessment.level, assessment.label,
                       sender_id or "-", assessment.reason,
                       decision.decision_id, decision.policy_version)
    elif assessment.level >= 2:
        # shadow 下的普通 L2 只留痕，不制造告警噪音
        logger.info("[butler.policy][shadow] %s L%d %s sender=%s | %s | %s v%s",
                    assessment.tool, assessment.level, assessment.label,
                    sender_id or "-", assessment.reason,
                    decision.decision_id, decision.policy_version)
    else:
        logger.debug("[butler.policy][%s] %s L%d %s | %s v%s", mode, assessment.tool,
                     assessment.level, assessment.label,
                     decision.decision_id, decision.policy_version)
    return decision
