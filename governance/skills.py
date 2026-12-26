# -*- coding: utf-8 -*-
"""Skill 清单层：声明式任务策略/操作手册，不是代码扩展。

规则：
- Skill 只引用能力（scope.capabilities），不授予权限、不携带可执行入口；
- 自动沉淀只写入候选，不能自动成为正式规范；
- 默认 advisory（建议权）；binding（约束权）必须经过人工批准并写明适用范围；
- binding Skill 不能扩权、不能绕过工具契约/审批/安全边界，也不能自我修订。
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import CONTRACT_API_VERSION
from .contract import version_in_range
from .evidence import append_event, governance_dir

SKILL_API_VERSION = "1.0"
ACTIVE_MODES = ("advisory", "binding")
STATUSES = ("candidate", "active", "retired")
_FORBIDDEN_KEYS = frozenset({
    "permissions", "grants", "grant", "roles", "tools", "allow_tools", "deny_tools",
    "bypass", "bypass_contract", "bypass_approval", "safety_boundary", "entrypoint",
    "code", "hooks", "commands", "exec", "shell",
})
_ALLOWED_TOP = frozenset({
    "api_version", "id", "version", "title", "summary", "mode", "status", "owner",
    "scope", "principles", "steps", "acceptance", "failure_branches", "references",
    "approved_by", "approved_at", "approval_ref", "compatibility", "source", "tags",
    "review_after_days",
})
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")


def skills_root(root: Optional[Any] = None) -> Path:
    base = Path(root) if root is not None else Path(os.environ.get("PROJECT_ROOT") or Path(__file__).resolve().parent.parent)
    return base / "skills"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _issues_for_keys(obj: Any, path: str = "$") -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in _FORBIDDEN_KEYS:
                out.append({"code": "SKILL_FORBIDDEN_FIELD", "field": "%s.%s" % (path, k),
                            "message": "Skill 不能声明权限/工具授予/绕过/可执行入口字段: %s" % k})
            out.extend(_issues_for_keys(v, "%s.%s" % (path, k)))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out.extend(_issues_for_keys(v, "%s[%d]" % (path, i)))
    return out


def validate_skill(manifest: Any) -> List[Dict[str, str]]:
    issues: List[Dict[str, str]] = []
    if not isinstance(manifest, dict):
        return [{"code": "SKILL_INVALID", "field": "$", "message": "Skill 清单必须是 JSON 对象"}]
    for key in manifest:
        if key not in _ALLOWED_TOP:
            issues.append({"code": "SKILL_UNKNOWN_FIELD", "field": key,
                           "message": "未知顶层字段: %s" % key})
    issues.extend(_issues_for_keys(manifest))
    for key in ("api_version", "id", "version", "title", "summary", "mode", "status", "owner",
                "scope", "principles", "steps", "acceptance", "failure_branches", "compatibility"):
        if key not in manifest or manifest.get(key) in (None, "", []):
            issues.append({"code": "SKILL_FIELD_MISSING", "field": key,
                           "message": "缺少字段 %s" % key})
    if manifest.get("api_version") != SKILL_API_VERSION:
        issues.append({"code": "SKILL_API_UNSUPPORTED", "field": "api_version",
                       "message": "Skill API 版本必须是 %s" % SKILL_API_VERSION})
    if not _ID_RE.fullmatch(str(manifest.get("id") or "")):
        issues.append({"code": "SKILL_INVALID", "field": "id", "message": "id 必须是小写字母数字连字符"})
    if manifest.get("mode") not in ACTIVE_MODES:
        issues.append({"code": "SKILL_INVALID", "field": "mode", "message": "mode 必须是 advisory 或 binding"})
    if manifest.get("status") not in STATUSES:
        issues.append({"code": "SKILL_INVALID", "field": "status", "message": "status 取值非法"})
    compat = manifest.get("compatibility") if isinstance(manifest.get("compatibility"), dict) else {}
    if not version_in_range(SKILL_API_VERSION, compat.get("skill_api")):
        issues.append({"code": "SKILL_INCOMPATIBLE", "field": "compatibility.skill_api",
                       "message": "Skill API 兼容范围不包含当前宿主 %s" % SKILL_API_VERSION})
    scope = manifest.get("scope") if isinstance(manifest.get("scope"), dict) else {}
    caps = scope.get("capabilities")
    if not isinstance(caps, list) or not caps or not all(isinstance(x, str) and x.strip() for x in caps):
        issues.append({"code": "SKILL_INVALID", "field": "scope.capabilities",
                       "message": "scope.capabilities 必须是非空字符串列表（引用能力，不授予权限）"})
    for field in ("principles", "steps", "acceptance", "failure_branches"):
        val = manifest.get(field)
        if not isinstance(val, list) or not val or not all(isinstance(x, str) and x.strip() for x in val):
            issues.append({"code": "SKILL_INVALID", "field": field, "message": "%s 必须是非空字符串列表" % field})
    if manifest.get("mode") == "binding":
        if manifest.get("status") != "active":
            issues.append({"code": "SKILL_BINDING_NOT_APPROVED", "field": "status",
                           "message": "约束型 Skill 必须是 active"})
        if not manifest.get("approved_by") or not manifest.get("approval_ref") or not manifest.get("approved_at"):
            issues.append({"code": "SKILL_BINDING_NOT_APPROVED", "field": "approval_ref",
                           "message": "约束型 Skill 必须有人工批准来源"})
        if isinstance(caps, list) and (not caps or "*" in caps):
            issues.append({"code": "SKILL_BINDING_SCOPE_TOO_WIDE", "field": "scope.capabilities",
                           "message": "约束型 Skill 不能使用通配能力范围"})
    return issues


def _read_manifest(path: Path) -> Tuple[Optional[dict], List[Dict[str, str]]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return None, [{"code": "SKILL_INVALID_JSON", "field": str(path),
                       "message": "无法解析 Skill 清单: %s" % str(exc)[:120]}]
    return data, validate_skill(data)


def list_skills(root: Optional[Any] = None) -> List[Dict[str, Any]]:
    base = skills_root(root)
    out: List[Dict[str, Any]] = []
    if not base.is_dir():
        return out
    for child in sorted(base.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_", "candidates")):
            continue
        manifest_path = child / "skill.json"
        if not manifest_path.exists():
            continue
        data, issues = _read_manifest(manifest_path)
        out.append({
            "id": str((data or {}).get("id") or child.name),
            "path": str(manifest_path),
            "valid": not issues,
            "issues": issues,
            "manifest": data or {},
        })
    return out


def active_skills(root: Optional[Any] = None) -> List[Dict[str, Any]]:
    out = []
    for item in list_skills(root):
        m = item.get("manifest") or {}
        if item["valid"] and m.get("status") == "active":
            out.append(item)
    return out


def _score_skill(manifest: dict, goal: str, capability: str, text: str) -> int:
    scope = manifest.get("scope") or {}
    caps = [str(x) for x in (scope.get("capabilities") or [])]
    score = 0
    if capability and (capability in caps or "*" in caps):
        score += 5
    low = (str(goal or "") + "\n" + str(text or "")).lower()
    for kw in scope.get("keywords") or []:
        kw = str(kw).strip().lower()
        if kw and kw in low:
            score += 4
    if str(goal or "").strip() and not score:
        # 文本弱匹配：标题/摘要里的词命中
        for token in re.findall(r"[A-Za-z0-9_]{3,}|[\u4e00-\u9fff]{2,6}", str(goal or "")):
            t = token.lower()
            if t and (t in str(manifest.get("title") or "").lower()
                      or t in str(manifest.get("summary") or "").lower()):
                score += 1
    return score


def select_skills(root: Optional[Any] = None, *, goal: str = "", capability: str = "",
                  text: str = "", limit: int = 3) -> List[Dict[str, Any]]:
    if capability == "auto":
        capability = ""
    scored = []
    for item in active_skills(root):
        m = item["manifest"]
        score = _score_skill(m, goal, capability, text)
        if score > 0:
            scored.append((0 if m.get("mode") == "binding" else 1, -score, m.get("id"), m))
    scored.sort(key=lambda x: (x[0], x[1], x[2]))
    return [x[3] for x in scored[:max(1, min(int(limit), 6))]]


def render_prompt(skills: List[Dict[str, Any]]) -> str:
    if not skills:
        return ""
    blocks = []
    for m in skills:
        label = "约束（已人工批准，仅限声明范围）" if m.get("mode") == "binding" else "建议（无强制力）"
        scope = m.get("scope") or {}
        lines = [
            "【Skill｜%s｜%s｜v%s】%s" % (m.get("id"), label, m.get("version"), m.get("title") or ""),
            "适用能力：%s；关键词：%s" % (", ".join(scope.get("capabilities") or []),
                                       ", ".join(scope.get("keywords") or []) or "无"),
            "步骤原则：",
        ]
        lines.extend("  %d. %s" % (i, s) for i, s in enumerate(m.get("steps") or [], 1))
        lines.append("验收标准：" + "；".join(m.get("acceptance") or []))
        lines.append("失败分支：" + "；".join(m.get("failure_branches") or []))
        if m.get("mode") == "binding":
            lines.append("批准来源：%s（%s）" % (m.get("approved_by"), m.get("approval_ref")))
        lines.append("边界：Skill 不授予新权限、不绕过工具契约、审批或安全边界。")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def candidate_log(root: Optional[Any] = None) -> Path:
    return governance_dir(root) / "skill_candidates.jsonl"


def _append_candidate_record(record: dict, root: Optional[Any] = None) -> None:
    path = candidate_log(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def submit_candidate(*, title: str, summary: str, scope: Dict[str, Any],
                     principles: List[str], steps: List[str], acceptance: List[str],
                     failure_branches: List[str], source_trace: str = "", actor: str = "system",
                     root: Optional[Any] = None) -> Dict[str, Any]:
    """只写候选，不产生正式 Skill，也不给建议权之外的任何权力。"""
    now = _now()
    cid = "cand-%s-%s" % (time.strftime("%Y%m%d%H%M%S"), uuid.uuid4().hex[:6])
    manifest = {
        "api_version": SKILL_API_VERSION,
        "id": cid,
        "version": "0.1.0",
        "title": str(title or "")[:120],
        "summary": str(summary or "")[:600],
        "mode": "advisory",
        "status": "candidate",
        "owner": str(actor or "system")[:64],
        "scope": scope or {},
        "principles": principles or [],
        "steps": steps or [],
        "acceptance": acceptance or [],
        "failure_branches": failure_branches or [],
        "compatibility": {"skill_api": ">=1.0,<2.0"},
        "source": {"type": "experience_candidate", "trace": str(source_trace or "")[:240]},
    }
    issues = validate_skill(manifest)
    if issues:
        return {"ok": False, "error": "SKILL_CANDIDATE_INVALID", "issues": issues}
    record = {"candidate_id": cid, "ts": now, "status": "candidate", "manifest": manifest,
              "source_trace": str(source_trace or "")[:240], "created_by": actor}
    _append_candidate_record(record, root)
    ev = append_event(kind="skill_candidate", action="submit", actor=actor, capability="skill:%s" % cid,
                      decision="candidate", reason=str(title or "")[:120], meta={"candidate_id": cid,
                      "source_trace": source_trace}, root=root)
    return {"ok": True, "candidate_id": cid, "status": "candidate", "evidence_seq": ev.get("seq")}


def submit_candidate_from_sop(prompt: str, chain: list, sop_id: Any = None,
                              root: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """经验库自动蒸馏出 SOP 时同步登记 Skill 候选（不自动晋升）。"""
    try:
        tools = [str(c.get("tool") or "") for c in (chain or []) if isinstance(c, dict) and c.get("tool")]
        if not prompt or not tools:
            return None
        caps = ["tool:%s" % t for t in dict.fromkeys(tools)]
        keywords = [w for w in re.findall(r"[A-Za-z0-9_]{3,}|[\u4e00-\u9fff]{2,6}", str(prompt))][:8]
        steps = []
        for i, c in enumerate(chain or [], 1):
            if not isinstance(c, dict):
                continue
            note = str(c.get("note") or "").strip()
            steps.append("%d) 参考能力 %s%s" % (i, c.get("tool"), ("：" + note) if note else ""))
        if not steps:
            return None
        return submit_candidate(
            title=str(prompt)[:80], summary="从成功经验轨迹自动沉淀的候选（未批准，仅候选）",
            scope={"capabilities": caps, "keywords": keywords}, principles=[
                "只按已验证的成功步骤复用；执行前核对当前参数、权限与工具契约。",
                "任一步失败按失败分支停下并核实，不能盲重试。",
            ], steps=steps, acceptance=["工具回执与任务目标一致，且验收证据真实出现。"],
            failure_branches=["参数或环境不一致时放弃复用并按正常排错流程处理。"],
            source_trace="experience_db:sop:%s" % (sop_id if sop_id is not None else "?"),
            actor="experience_bank", root=root,
        )
    except Exception:
        return None


def list_candidates(root: Optional[Any] = None) -> List[Dict[str, Any]]:
    path = candidate_log(root)
    if not path.exists():
        return []
    latest: Dict[str, Dict[str, Any]] = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("record_type") == "decision":
                    cid = str(rec.get("candidate_id") or "")
                    if cid and cid in latest:
                        latest[cid]["status"] = rec.get("status") or latest[cid]["status"]
                        latest[cid]["decision"] = rec
                else:
                    cid = str(rec.get("candidate_id") or "")
                    if cid:
                        latest[cid] = dict(rec)
    except OSError:
        return []
    return list(latest.values())


def _slug_title(manifest: dict, candidate_id: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", str(manifest.get("id") or "").lower()).strip("-")
    if base.startswith("cand-") or not base:
        base = "skill-%s" % candidate_id.split("-")[-1]
    if not _ID_RE.fullmatch(base):
        base = "skill-%s" % candidate_id.split("-")[-1]
    return base


def approve_candidate(candidate_id: str, *, principal: Any, approval_ref: str,
                      target_mode: str = "advisory", skill_id: str = "",
                      scope_override: Optional[Dict[str, Any]] = None,
                      root: Optional[Any] = None) -> Dict[str, Any]:
    """人工批准候选 -> 写入正式 skills/<id>/skill.json。binding 只在此处产生。"""
    if not getattr(principal, "authenticated", False) or getattr(principal, "role", "") != "admin":
        return {"ok": False, "error": "FORBIDDEN", "message": "只有已认证管理员可以批准 Skill"}
    if not str(approval_ref or "").strip():
        return {"ok": False, "error": "APPROVAL_REF_REQUIRED", "message": "必须提供人工批准凭据"}
    if target_mode not in ACTIVE_MODES:
        return {"ok": False, "error": "INVALID_MODE", "message": "target_mode 必须是 advisory 或 binding"}
    cands = {c.get("candidate_id"): c for c in list_candidates(root)}
    cand = cands.get(str(candidate_id or ""))
    if not cand:
        return {"ok": False, "error": "CANDIDATE_NOT_FOUND", "message": "候选不存在"}
    if cand.get("status") not in ("candidate", "rejected"):
        return {"ok": False, "error": "CANDIDATE_NOT_PENDING", "message": "候选状态不是待审批"}
    raw = dict(cand.get("manifest") or {})
    sid = str(skill_id or "").strip() or _slug_title(raw, str(candidate_id))
    if not _ID_RE.fullmatch(sid):
        return {"ok": False, "error": "INVALID_SKILL_ID", "message": "skill_id 不合法"}
    if scope_override is not None:
        raw["scope"] = scope_override
    now = _now()
    manifest = {
        "api_version": SKILL_API_VERSION,
        "id": sid,
        "version": "1.0.0",
        "title": raw.get("title") or sid,
        "summary": raw.get("summary") or "",
        "mode": target_mode,
        "status": "active",
        "owner": str(getattr(principal, "user_id", "") or "local-admin"),
        "scope": raw.get("scope") or {},
        "principles": raw.get("principles") or [],
        "steps": raw.get("steps") or [],
        "acceptance": raw.get("acceptance") or [],
        "failure_branches": raw.get("failure_branches") or [],
        "references": raw.get("references") or [],
        "approved_by": str(getattr(principal, "user_id", "")),
        "approved_at": now,
        "approval_ref": str(approval_ref)[:160],
        "compatibility": {"skill_api": ">=1.0,<2.0"},
        "source": raw.get("source") or {"type": "approved_candidate", "candidate_id": candidate_id},
        "tags": raw.get("tags") or [],
    }
    issues = validate_skill(manifest)
    if issues:
        return {"ok": False, "error": "SKILL_INVALID", "issues": issues}
    dest_dir = skills_root(root) / sid
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "skill.json"
    if dest.exists():
        hist = dest_dir / "history"
        hist.mkdir(exist_ok=True)
        old = hist / ("skill-%s.json" % time.strftime("%Y%m%d%H%M%S"))
        old.write_text(dest.read_text(encoding="utf-8"), encoding="utf-8")
    dest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _append_candidate_record({
        "record_type": "decision", "candidate_id": candidate_id, "ts": now,
        "status": "approved", "skill_id": sid, "mode": target_mode,
        "decided_by": str(getattr(principal, "user_id", "")), "approval_ref": approval_ref,
    }, root)
    ev = append_event(kind="skill_approval", action="promote", actor=str(getattr(principal, "user_id", "")),
                      capability="skill:%s" % sid, decision="approved",
                      reason="candidate=%s mode=%s" % (candidate_id, target_mode),
                      meta={"candidate_id": candidate_id, "skill_id": sid, "mode": target_mode,
                            "approval_ref": approval_ref, "scope": manifest.get("scope")}, root=root)
    return {"ok": True, "skill_id": sid, "mode": target_mode, "status": "active",
            "path": str(dest), "evidence_seq": ev.get("seq")}


def retire_skill(skill_id: str, *, principal: Any, reason: str = "", root: Optional[Any] = None) -> Dict[str, Any]:
    if not getattr(principal, "authenticated", False) or getattr(principal, "role", "") != "admin":
        return {"ok": False, "error": "FORBIDDEN"}
    path = skills_root(root) / str(skill_id) / "skill.json"
    if not path.exists():
        return {"ok": False, "error": "NOT_FOUND"}
    data = json.loads(path.read_text(encoding="utf-8"))
    hist = path.parent / "history"
    hist.mkdir(exist_ok=True)
    (hist / ("retired-%s.json" % time.strftime("%Y%m%d%H%M%S"))).write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    data["status"] = "retired"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ev = append_event(kind="skill_lifecycle", action="retire", actor=str(principal.user_id),
                      capability="skill:%s" % skill_id, decision="retired", reason=reason[:200], root=root)
    return {"ok": True, "skill_id": skill_id, "status": "retired", "evidence_seq": ev.get("seq")}
