# -*- coding: utf-8 -*-
"""能力目录：把多条能力轨道归一化为同一份能力描述。

来源轨道：
  1. 后端工具注册表 tool_center/tool_center.db（含 plugins/*、admin、ai）
  2. 图引擎宿主插件 plugins_v2/*/manifest.toml + 目录哈希信任
  3. 后端插件包 plugins/*（目录级，遗留包无独立 manifest，作为 legacy_adapter 标注）
  4. DSH 网关插件 D:\\dsh-custom\\dsh-plugins\\registry\\registry.json（外部宿主，只读登记）
  5. Skill 清单 skills/*/skill.json

遗留轨道通过适配器补齐基线字段，但都落到同一个契约结构与同一个门禁里；
新轨道若缺少字段则不会得到 legacy 适配器的兜底。
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import CONTRACT_API_VERSION
from .contract import KNOWN_DANGER_TOOLS, descriptor_digest, validate_descriptor

try:  # Python 3.11+
    import tomllib  # type: ignore
except Exception:  # pragma: no cover
    try:
        import tomli as tomllib  # type: ignore
    except Exception:
        tomllib = None

_TIMEOUT_OVERRIDES = {
    "backup_project": 300.0, "download_m3u8": 300.0, "download_audio_mp3": 180.0,
    "crawl_custom_by_id": 180.0, "crawl_video_link": 180.0, "download_video_by_url": 180.0,
    "render_python_code": 180.0, "summarize_large_file": 300.0, "win_shell": 600.0,
}
_DSH_REGISTRY_DEFAULT = Path("/mnt/d/dsh-custom/dsh-plugins/registry/registry.json")


def _root(root: Optional[Any] = None) -> Path:
    if root is not None:
        return Path(root)
    return Path(os.environ.get("PROJECT_ROOT") or Path(__file__).resolve().parent.parent)


def _parse_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw or "")
    except Exception:
        return default


def _parse_roles(raw: Any) -> List[str]:
    vals = _parse_json(raw, None)
    if isinstance(vals, list):
        return [str(x) for x in vals if str(x).strip()]
    text = str(raw or "")
    return [r for r in ("admin", "member") if r in text]


def package_id_for_module(module_path: str) -> str:
    parts = [p for p in str(module_path or "").split(".") if p]
    if len(parts) >= 2 and parts[0] == "plugins":
        return "package:%s" % parts[1]
    return "package:core_runtime"


def legacy_tool_descriptor(info: Dict[str, Any], *, active: Optional[bool] = None) -> Dict[str, Any]:
    """把注册表行（或 admin.TOOLS 的 tool_info）归一化为统一契约描述。"""
    name = str(info.get("name") or "")
    raw_contract = _parse_json(info.get("contract_json") or info.get("contract"), {})
    if not isinstance(raw_contract, dict):
        raw_contract = {}
    raw_impact = str(raw_contract.get("impact") or "").strip().lower()
    impact = raw_impact if raw_impact in ("none", "read", "write", "external", "destructive", "privileged") else "write"
    is_danger = bool(info.get("is_danger"))
    need_confirm = bool(info.get("need_confirm"))
    reversible = raw_contract.get("reversible")
    if not isinstance(reversible, bool):
        reversible = impact in ("none", "read")
    idempotent = bool(raw_contract.get("idempotent", False))
    category = str(info.get("category") or "")
    module_path = str(info.get("module_path") or "")
    roles = _parse_roles(info.get("roles_json") if "roles_json" in info else info.get("roles"))
    if not roles:
        roles = ["admin", "member"] if not is_danger and not need_confirm else ["admin"]
    egress = "external" if (raw_impact == "external" or category in ("network", "delivery", "shopping")) else "none"
    private = category in ("file", "document", "admin", "android", "shopping", "info_retrieval")
    raw_cost = str(raw_contract.get("cost") or "mid").strip().lower()
    cost_class = raw_cost if raw_cost in ("low", "mid", "high") else "mid"
    budget = {"low": 1, "mid": 5, "high": 20}.get(cost_class, 5)
    is_active = bool(info.get("is_active", True)) if active is None else bool(active)
    return {
        "api_version": CONTRACT_API_VERSION,
        "kind": "tool",
        "id": "tool:%s" % name,
        "version": "1.0.0",
        "title": name or "unnamed",
        "description": str(info.get("description") or "")[:500],
        "owner": "hcq-core",
        "source": "tool_registry",
        "trust": "trusted_internal",
        "declaration_source": "legacy_adapter",
        "effect": {
            "impact": impact,
            "reversible": bool(reversible),
            "idempotent": idempotent,
            "verification": "tool_ledger_receipt",
            "compensation": "snapshot_or_rollback_where_available" if reversible else "not_guaranteed",
        },
        "authorization": {
            "roles": roles,
            "identity_required": bool(egress != "none"),
            "approval": "action" if need_confirm else "automatic",
        },
        "execution": {
            "timeout_seconds": float(_TIMEOUT_OVERRIDES.get(name, 120.0)),
            "isolation": "process" if module_path.startswith("plugins.") else "in_process",
        },
        "failure": {
            "error_semantics": ["AUP_ERROR", "TOOL_ERROR", "TIMEOUT", "CONTRACT_BLOCKED"],
            "retry": "idempotent_only" if idempotent else "none",
            "recovery": "compensate_or_retry" if reversible else "manual_takeover",
        },
        "cost": {"class": cost_class, "budget_units": budget},
        "data": {
            "classification": "local_private" if private else "internal",
            "egress": egress,
            "secret_in_output": False,
        },
        "compatibility": {"contract": ">=1.0,<2.0", "host": ">=1.0,<2.0"},
        "lifecycle": {"status": "active" if is_active else "inactive", "kill_switch": "tool:%s" % name},
        "metadata": {
            "runtime": {
                "tool_name": name,
                "is_danger": is_danger,
                "need_confirm": need_confirm,
                "roles": roles,
                "category": category,
                "module_path": module_path,
                "package_id": package_id_for_module(module_path),
            },
            "raw_contract": raw_contract,
            "package_id": package_id_for_module(module_path),
            "legacy_danger_registry_miss": name in KNOWN_DANGER_TOOLS and not is_danger,
        },
    }


def _dir_hash(path: Path) -> str:
    try:
        from hcq_plugins.trust import dir_hash
        return dir_hash(path)
    except Exception:
        import hashlib
        digest = hashlib.sha256()
        for item in sorted(path.rglob("*")):
            if item.is_dir() or "__pycache__" in item.parts:
                continue
            digest.update(item.relative_to(path).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(item.read_bytes())
            digest.update(b"\0")
        return digest.hexdigest()


def _trust_record(name: str, root: Path) -> Optional[dict]:
    path = root / "workspace" / "engine" / "plugin_trust.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rec = data.get(name)
        return rec if isinstance(rec, dict) else None
    except Exception:
        return None


def engine_plugin_descriptor(name: str, *, root: Optional[Any] = None) -> Optional[tuple]:
    base = _root(root)
    if tomllib is None:
        return None
    plugin_dir = base / "plugins_v2" / name
    manifest = plugin_dir / "manifest.toml"
    if not manifest.exists():
        return None
    try:
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
    except Exception:
        return None
    meta = data.get("metadata") or {}
    cap = data.get("capability") or {}
    life = data.get("lifecycle") or {}
    pname = str(meta.get("name") or name)
    author = str(meta.get("author") or "unknown")
    trust_rec = _trust_record(pname, base)
    trusted = bool(trust_rec) and trust_rec.get("hash") == _dir_hash(plugin_dir)
    state = "active" if (data.get("plugin") or {}).get("enabled", True) is not False else "inactive"
    extra: List[Dict[str, str]] = []
    if not trusted and (base / "config_center" / "settings.py").exists():
        state = "quarantined"
        extra.append({"code": "PLUGIN_TRUST_MISMATCH", "field": "trust",
                      "message": "插件目录哈希未登记或与登记不一致"})
    dist = str(cap.get("distribution") or "internal")
    trust = "trusted_internal" if author == "hcq" and dist == "internal" else "external_unreviewed"
    if dist == "reviewed":
        trust = "trusted_reviewed"
    compat_host = str(cap.get("compat_host") or ">=1.0,<2.0")
    impact = str(cap.get("impact") or "write")
    if impact not in ("none", "read", "write", "external", "destructive", "privileged"):
        impact = "write"
    try:
        timeout = float(cap.get("timeout_seconds", 30))
    except Exception:
        timeout = 30.0
    desc = {
        "api_version": CONTRACT_API_VERSION,
        "kind": "plugin",
        "id": "plugin:%s" % pname,
        "version": str(meta.get("version") or "0.0.0"),
        "title": pname,
        "description": str(meta.get("description") or "")[:500],
        "owner": author,
        "source": "engine_plugin:plugins_v2",
        "trust": trust,
        "declaration_source": "plugin_manifest",
        "effect": {
            "impact": impact,
            "reversible": bool(cap.get("reversible", True)),
            "idempotent": bool(cap.get("idempotent", True)),
            "verification": str(cap.get("verification") or "plugin_tool_receipt"),
            "compensation": str(cap.get("compensation") or "trust_revoke_and_reload"),
        },
        "authorization": {
            "roles": list(cap.get("roles") or ["admin", "member"]),
            "identity_required": bool(cap.get("identity_required", False)),
            "approval": "task" if cap.get("approval") == "task" else "automatic",
        },
        "execution": {"timeout_seconds": timeout, "isolation": "process"},
        "failure": {
            "error_semantics": ["PLUGIN_ERROR", "PLUGIN_DISABLED", "PLUGIN_TRUST_MISMATCH"],
            "retry": "idempotent_only" if cap.get("idempotent", True) else "none",
            "recovery": "compensate_or_retry" if cap.get("reversible", True) else "manual_takeover",
        },
        "cost": {"class": "low", "budget_units": 1},
        "data": {
            "classification": str(cap.get("classification") or "internal"),
            "egress": str(cap.get("egress") or "none"),
            "secret_in_output": False,
        },
        "compatibility": {"contract": ">=1.0,<2.0", "host": compat_host},
        "lifecycle": {
            "status": state if cap.get("lifecycle") not in ("disabled", "retired") else str(cap.get("lifecycle")),
            "kill_switch": "plugin:%s" % pname,
            "rollout": str(life.get("rollout") or "full") if isinstance(life, dict) else "full",
            "grayscale": str(life.get("grayscale") or "") if isinstance(life, dict) else "",
            "rollback": str(life.get("rollback") or "revoke trust + reload") if isinstance(life, dict) else "revoke trust + reload",
        },
        "metadata": {"plugin_name": pname, "path": str(plugin_dir), "trusted_hash_ok": trusted,
                     "author": author, "package_id": "plugin:%s" % pname},
    }
    return desc, extra


def _backend_package_descriptors(root: Path, tools: List[dict]) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    plugins_dir = root / "plugins"
    if not plugins_dir.is_dir():
        return out
    for d in sorted(plugins_dir.iterdir()):
        if not d.is_dir() or not (d / "__init__.py").exists():
            continue
        pid = "package:%s" % d.name
        members = [t["id"] for t in tools if (t.get("metadata") or {}).get("package_id") == pid]
        out[pid] = {
            "api_version": CONTRACT_API_VERSION,
            "kind": "package",
            "id": pid,
            "version": "1.0.0",
            "title": d.name,
            "description": "后端插件包 %s（%d 个工具）" % (d.name, len(members)),
            "owner": "hcq-core",
            "source": "backend_plugins_dir",
            "trust": "trusted_internal",
            "declaration_source": "legacy_adapter",
            "effect": {"impact": "none", "reversible": True, "idempotent": True,
                       "verification": "package_tool_contracts", "compensation": "disable_package"},
            "authorization": {"roles": ["admin"], "identity_required": False, "approval": "automatic"},
            "execution": {"timeout_seconds": 30.0, "isolation": "process"},
            "failure": {"error_semantics": ["PACKAGE_DISABLED", "TOOL_ERROR"],
                        "retry": "none", "recovery": "compensate_or_retry"},
            "cost": {"class": "low", "budget_units": 0},
            "data": {"classification": "internal", "egress": "none", "secret_in_output": False},
            "compatibility": {"contract": ">=1.0,<2.0", "host": ">=1.0,<2.0"},
            "lifecycle": {"status": "active", "kill_switch": pid},
            "metadata": {"package_id": pid, "path": str(d), "tools": members,
                         "manifest_present": bool(list(d.glob("manifest.*")) or list(d.glob("plugin.*")))},
        }
    return out


def _dsh_descriptors() -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    path = Path(os.environ.get("HCQ_DSH_REGISTRY") or _DSH_REGISTRY_DEFAULT)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return out
    for item in (data.get("plugins") or []):
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = str(item.get("name"))
        out["dsh_plugin:%s" % name] = {
            "api_version": CONTRACT_API_VERSION,
            "kind": "plugin",
            "id": "dsh_plugin:%s" % name,
            "version": str(item.get("version") or "0.0.0"),
            "title": name,
            "description": "DSH 网关插件（来源 %s）" % (item.get("source") or "unknown"),
            "owner": str(item.get("owner") or "unknown"),
            "source": "dsh_gateway",
            "trust": "external_unreviewed",
            "declaration_source": "dsh_registry",
            "effect": {"impact": "write", "reversible": True, "idempotent": False,
                       "verification": "dsh_plugin_checks", "compensation": "uninstall_and_restart"},
            "authorization": {"roles": ["admin"], "identity_required": False, "approval": "automatic"},
            "execution": {"timeout_seconds": 30.0, "isolation": "process"},
            "failure": {"error_semantics": ["DSH_PLUGIN_ERROR"], "retry": "none",
                        "recovery": "compensate_or_retry"},
            "cost": {"class": "low", "budget_units": 0},
            "data": {"classification": "internal", "egress": "none", "secret_in_output": False},
            "compatibility": {"contract": ">=1.0,<2.0", "host": ">=1.0,<2.0"},
            "lifecycle": {"status": "review_required", "kill_switch": "dsh_plugin:%s" % name},
            "metadata": {"registry_level": item.get("level"), "requires_restart": bool(item.get("requires_restart")),
                         "external_owner": True, "registry_path": str(path)},
        }
    return out


def _skill_descriptors(skill_rows: List[dict]) -> tuple:
    out: Dict[str, dict] = {}
    issues_map: Dict[str, List[dict]] = {}
    for item in skill_rows:
        m = item.get("manifest") or {}
        sid = str(item.get("id") or "unknown")
        valid = bool(item.get("valid"))
        status = str(m.get("status") or "candidate")
        if not valid:
            state = "quarantined"
        elif status in ("active", "candidate", "retired"):
            state = status
        else:
            state = "review_required"
        out["skill:%s" % sid] = {
            "api_version": CONTRACT_API_VERSION,
            "kind": "skill",
            "id": "skill:%s" % sid,
            "version": str(m.get("version") or "0.0.0"),
            "title": str(m.get("title") or sid),
            "description": str(m.get("summary") or "")[:500],
            "owner": str(m.get("owner") or "unknown"),
            "source": "skills_manifest",
            "trust": "trusted_internal",
            "declaration_source": "skill_manifest",
            "effect": {"impact": "none", "reversible": True, "idempotent": True,
                       "verification": "skill_validation_and_acceptance", "compensation": "retire_skill"},
            "authorization": {"roles": ["admin", "member"], "identity_required": False, "approval": "automatic"},
            "execution": {"timeout_seconds": 5.0, "isolation": "in_process"},
            "failure": {"error_semantics": ["SKILL_INVALID"], "retry": "none", "recovery": "not_guaranteed"},
            "cost": {"class": "low", "budget_units": 0},
            "data": {"classification": "internal", "egress": "none", "secret_in_output": False},
            "compatibility": {"contract": ">=1.0,<2.0", "host": ">=1.0,<2.0"},
            "lifecycle": {"status": state, "kill_switch": "skill:%s" % sid,
                          "mode": str(m.get("mode") or "advisory"),
                          "approved_by": str(m.get("approved_by") or ""),
                          "approval_ref": str(m.get("approval_ref") or "")},
            "metadata": {"path": item.get("path"), "skill_valid": valid},
        }
        issues_map["skill:%s" % sid] = list(item.get("issues") or [])
    return out, issues_map


class Catalog:
    def __init__(self, root: Path):
        self.root = root
        self.items: Dict[str, dict] = {}
        self.issues: Dict[str, List[dict]] = {}
        self.sources: Dict[str, int] = {}
        self.errors: List[str] = []
        self._build()

    def _add(self, desc: dict, extra: Optional[List[dict]] = None, source: str = "") -> None:
        cid = desc["id"]
        self.items[cid] = desc
        self.issues[cid] = list(extra or [])
        src = source or desc.get("source") or "unknown"
        self.sources[src] = self.sources.get(src, 0) + 1

    def _build(self) -> None:
        root = self.root
        db = root / "tool_center" / "tool_center.db"
        tool_descs: List[dict] = []
        if db.exists():
            try:
                conn = sqlite3.connect(str(db), timeout=5)
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT name, description, category, schema_json, is_danger, is_active, "
                    "need_confirm, params_desc_json, module_path, func_name, roles_json, contract_json "
                    "FROM tools ORDER BY name"
                ).fetchall()
                conn.close()
                for row in rows:
                    info = dict(row)
                    info["is_active"] = bool(info.get("is_active"))
                    info["is_danger"] = bool(info.get("is_danger"))
                    info["need_confirm"] = bool(info.get("need_confirm"))
                    tool_descs.append(legacy_tool_descriptor(info))
            except Exception as exc:
                self.errors.append("tool_registry:%s" % str(exc)[:160])
        else:
            self.errors.append("tool_registry:missing")
        plugins_v2 = root / "plugins_v2"
        if plugins_v2.is_dir():
            for manifest in sorted(plugins_v2.glob("*/manifest.toml")):
                try:
                    res = engine_plugin_descriptor(manifest.parent.name, root=root)
                    if res:
                        desc, extra = res
                        self._add(desc, extra)
                except Exception as exc:
                    self.errors.append("engine_plugin:%s:%s" % (manifest.parent.name, str(exc)[:100]))
        for pid, desc in _backend_package_descriptors(root, tool_descs).items():
            extra = []
            if not desc["metadata"].get("manifest_present"):
                extra.append({"code": "PACKAGE_LEGACY_ADAPTER", "field": "manifest",
                              "severity": "warning",
                              "message": "遗留后端插件包无包级 manifest，已由 legacy_adapter 归一化"})
            self._add(desc, extra)
        for desc in tool_descs:
            runtime = desc["metadata"]["runtime"]
            extra = []
            if runtime.get("legacy_danger_registry_miss"):
                extra.append({"code": "LEGACY_DANGER_METADATA_GAP", "field": "is_danger",
                              "severity": "warning",
                              "message": "静态 DANGER_TOOLS 含该工具但注册元数据 is_danger=false，按高风险上归类"})
            self._add(desc, extra, source="tool_registry")
        for did, desc in _dsh_descriptors().items():
            extra = [{"code": "DSH_EXTERNAL_TRUST_REVIEW_REQUIRED", "field": "trust",
                      "severity": "warning",
                      "message": "DSH 第三方插件尚未纳入可信内环签名/审核，登记为 review_required"}]
            self._add(desc, extra)
        try:
            from .skills import list_skills
            sdescs, sissues = _skill_descriptors(list_skills(root))
            for sid, desc in sdescs.items():
                self._add(desc, sissues.get(sid) or [])
        except Exception as exc:
            self.errors.append("skills:%s" % str(exc)[:160])

    def get(self, capability_id: str) -> Optional[dict]:
        return self.items.get(capability_id)

    def get_tool(self, tool_name: str) -> Optional[dict]:
        return self.items.get("tool:%s" % tool_name)

    def get_plugin(self, plugin_name: str) -> Optional[dict]:
        return self.items.get("plugin:%s" % plugin_name)

    def gate_issues(self, capability_id: str) -> List[dict]:
        return list(self.issues.get(capability_id) or [])

    def add_gate_issue(self, capability_id: str, issue: dict) -> None:
        self.issues.setdefault(capability_id, []).append(issue)

    def summary(self) -> Dict[str, Any]:
        kinds: Dict[str, int] = {}
        lifecycle: Dict[str, int] = {}
        for d in self.items.values():
            kinds[d.get("kind", "?")] = kinds.get(d.get("kind", "?"), 0) + 1
            st = str((d.get("lifecycle") or {}).get("status") or "?")
            lifecycle[st] = lifecycle.get(st, 0) + 1
        issue_counts: Dict[str, int] = {}
        for issues in self.issues.values():
            for i in issues:
                code = str(i.get("code") or "?")
                issue_counts[code] = issue_counts.get(code, 0) + 1
        return {
            "root": str(self.root),
            "total": len(self.items),
            "kinds": kinds,
            "sources": dict(self.sources),
            "lifecycle": lifecycle,
            "issue_counts": issue_counts,
            "errors": list(self.errors),
        }

    def list_items(self, kind: str = "", status: str = "", source: str = "") -> List[dict]:
        out = []
        for d in self.items.values():
            if kind and d.get("kind") != kind:
                continue
            if source and d.get("source") != source:
                continue
            if status and str((d.get("lifecycle") or {}).get("status") or "") != status:
                continue
            out.append({
                "id": d.get("id"), "kind": d.get("kind"), "version": d.get("version"),
                "title": d.get("title"), "source": d.get("source"), "trust": d.get("trust"),
                "owner": d.get("owner"), "declaration_source": d.get("declaration_source"),
                "lifecycle": d.get("lifecycle"), "effect": d.get("effect"),
                "authorization": d.get("authorization"), "data": d.get("data"),
                "compatibility": d.get("compatibility"), "issues": self.issues.get(d.get("id"), []),
                "digest": descriptor_digest(d)[:16],
            })
        out.sort(key=lambda x: str(x.get("id")))
        return out

    def compat_matrix(self) -> List[dict]:
        rows = []
        for d in sorted(self.items.values(), key=lambda x: str(x.get("id"))):
            comp = d.get("compatibility") or {}
            issues = validate_descriptor(d)
            compat_issues = [i for i in issues if "INCOMPATIBLE" in i["code"] or "UNSUPPORTED" in i["code"]]
            rows.append({"id": d.get("id"), "kind": d.get("kind"), "version": d.get("version"),
                         "host_range": comp.get("host"), "contract_range": comp.get("contract"),
                         "compatible": not compat_issues,
                         "reasons": [i["message"] for i in compat_issues]})
        return rows


def build_catalog(root: Optional[Any] = None) -> Catalog:
    return Catalog(_root(root))


def plugin_allowed(plugin_name: str, root: Optional[Any] = None) -> tuple:
    """引擎插件运行时准入：禁用/隔离/信任失败/不兼容均拒绝。"""
    from .contract import evaluate_gate
    from .runtime_state import active_bypass, is_plugin_disabled
    res = engine_plugin_descriptor(plugin_name, root=root)
    if not res:
        return False, "插件清单不存在或无法解析"
    desc, extra = res
    disabled = is_plugin_disabled(plugin_name, root=root)
    dec = evaluate_gate(desc, disabled=disabled, bypass=active_bypass(desc["id"], root=root),
                        extra_issues=extra, principal={"authenticated": True, "role": "admin",
                                                      "user_id": "engine-host", "source": "engine_host"})
    if dec["action"] == "deny":
        return False, "%s: %s" % (dec["code"], dec["reason"])
    return True, ""