# -*- coding: utf-8 -*-
"""HCQ 模型配置统一加载器（唯一读取入口，后端/网关/脚本共用）。

设计目标
--------
1. 唯一可编辑源：``/home/wxh/robot/models.yaml``（带注释、权限 0600，内含密钥）。
   若没有 YAML，则兼容读取旧 ``models.json``。可用环境变量 ``HCQ_MODELS_FILE`` 覆盖路径。
2. 配置里 ``providers``（中转站/官方站 + 密钥 + base_url）与 ``models``（真实模型名）
   分离；加载时把 provider 的默认字段合并进每个模型，旧消费者（ai.py / gateway.py）
   仍能拿到扁平的 ``base_url`` / ``api_keys`` / ``model`` / ``supports_tools`` 等字段。
3. 校验失败时抛出 ``ModelsConfigError``，由调用方决定保留上一份有效配置并告警，
   绝不静默使用硬编码默认值。

注意：本文件只负责“读 + 校验 + 归一化”，不写文件、不发起网络请求。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

try:
    import yaml  # PyYAML 6.x（系统 Python 与 /home/wxh/robot/venv310 均已安装）
except Exception:  # pragma: no cover - 仅在 PyYAML 缺失时触发
    yaml = None

ROOT = Path(__file__).resolve().parent


class ModelsConfigError(ValueError):
    """模型配置格式/引用错误（带可读中文原因）。"""


def _candidate_paths():
    env_path = os.environ.get("HCQ_MODELS_FILE", "").strip()
    if env_path:
        yield Path(env_path).expanduser()
    yield ROOT / "models.yaml"
    yield ROOT / "models.yml"
    yield ROOT / "models.json"


def find_models_file() -> Optional[Path]:
    """按优先级寻找当前生效的模型配置文件；找不到返回 None。"""
    for candidate in _candidate_paths():
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def models_file_mtime_key(path: Optional[Path] = None):
    """返回 (绝对路径, mtime_ns)，用于热更新判断；读不到返回 None。"""
    target = Path(path) if path is not None else find_models_file()
    if target is None:
        return None
    try:
        stat = target.stat()
        return (str(target.resolve()), stat.st_mtime_ns)
    except OSError:
        return None


def _read_raw(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ModelsConfigError(f"无法读取模型配置文件 {path}: {exc}") from exc
    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            data = json.loads(text)
        except Exception as exc:
            raise ModelsConfigError(f"JSON 语法错误: {exc}") from exc
    else:
        # .yaml / .yml / 其他临时文件：按 YAML 解析（YAML 是 JSON 的超集，可兼容 JSON 内容）
        if yaml is None:
            raise ModelsConfigError("缺少 PyYAML，无法读取 YAML 模型配置")
        try:
            data = yaml.safe_load(text)
        except Exception as exc:
            raise ModelsConfigError(f"YAML 语法错误: {exc}") from exc
    if not isinstance(data, dict):
        raise ModelsConfigError("模型配置文件顶层必须是对象（mapping）")
    return data


def _norm_keys(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        s = str(item or "").strip()
        if s:
            out.append(s)
    return out


def _merge_provider(cfg: dict, provider_cfg: dict, provider_ref: str) -> tuple[dict, str]:
    merged = dict(cfg)
    for key in (
        "base_url", "api_keys", "timeout", "supports_tools", "supports_vision", "rate_limit_rpm", "no_key_cooldown",
        "kind", "headers", "extra_headers", "context_window", "max_tokens",
    ):
        if key not in merged and key in provider_cfg:
            merged[key] = provider_cfg[key]
    if "supports_tools" not in merged and "tools" in provider_cfg:
        merged["supports_tools"] = provider_cfg["tools"]
    display = (
        provider_cfg.get("display_name")
        or provider_cfg.get("provider")
        or provider_cfg.get("name")
        or provider_ref
    )
    merged["provider_id"] = str(provider_ref)
    merged["provider"] = str(display)
    return merged, str(display)


def _normalize(raw: dict, source: Path) -> dict:
    providers = raw.get("providers") or {}
    if not isinstance(providers, dict):
        raise ModelsConfigError("providers 必须是对象（中转站/官方站 -> 配置）")

    models_in = raw.get("models") or {}
    if not isinstance(models_in, dict):
        raise ModelsConfigError("models 必须是对象（真实模型名 -> 配置）")

    normalized_models: dict[str, dict] = {}
    for model_id, raw_cfg in models_in.items():
        mid = str(model_id or "").strip()
        if not mid:
            raise ModelsConfigError("models 中存在空模型名")
        if raw_cfg is None:
            raw_cfg = {}
        if not isinstance(raw_cfg, dict):
            raise ModelsConfigError(f"模型 {mid} 的配置必须是对象")
        if raw_cfg.get("enabled") is False:
            continue
        cfg = dict(raw_cfg)
        provider_ref = cfg.get("provider")
        if isinstance(provider_ref, str) and provider_ref in providers:
            pcfg = providers.get(provider_ref) or {}
            if not isinstance(pcfg, dict):
                raise ModelsConfigError(f"provider {provider_ref} 的配置必须是对象")
            cfg, _ = _merge_provider(cfg, pcfg, provider_ref)
        elif isinstance(provider_ref, dict):
            # 兼容：允许在单个模型里内联一个 provider 对象
            pcfg = dict(provider_ref)
            cfg.pop("provider", None)
            cfg, _ = _merge_provider(cfg, pcfg, str(pcfg.get("display_name") or pcfg.get("base_url") or "inline"))
            cfg.pop("provider_id", None)
        else:
            cfg["provider"] = str(provider_ref or "passthrough")

        cfg["id"] = mid
        cfg["model"] = str(cfg.get("model") or mid)
        if "supports_tools" not in cfg and "tools" in cfg:
            cfg["supports_tools"] = cfg["tools"]
        cfg["supports_tools"] = bool(cfg.get("supports_tools", False))
        cfg["api_keys"] = _norm_keys(cfg.get("api_keys"))
        cfg.setdefault("timeout", 240)
        cfg["comment"] = str(cfg.get("comment") or cfg.get("description") or "")
        cfg["description"] = str(cfg.get("description") or cfg.get("comment") or "")

        kind = str(cfg.get("kind") or "").strip().lower()
        if kind != "c-end-web":
            if not str(cfg.get("base_url") or "").strip():
                raise ModelsConfigError(f"模型 {mid} 缺少 base_url（请检查 provider: {provider_ref}）")
            if not cfg["api_keys"]:
                raise ModelsConfigError(f"模型 {mid} 缺少 api_keys（请检查 provider: {provider_ref}）")
        normalized_models[mid] = cfg

    if not normalized_models:
        raise ModelsConfigError("models 为空：至少需要配置一个启用的模型")

    aliases_raw = raw.get("role_aliases")
    if aliases_raw is None:
        aliases_raw = raw.get("aliases") or {}
    if not isinstance(aliases_raw, dict):
        raise ModelsConfigError("role_aliases 必须是对象（别名 -> 真实模型名）")
    aliases = {
        str(k).strip(): str(v).strip()
        for k, v in aliases_raw.items()
        if str(k).strip() and str(v).strip()
    }

    lower_models = {name.lower(): name for name in normalized_models}
    lower_aliases = {name.lower(): target for name, target in aliases.items()}

    def resolve_target(name: str, seen: list) -> Optional[str]:
        key = str(name or "").strip()
        if not key:
            return None
        if key in normalized_models:
            return key
        if key.lower() in lower_models:
            return lower_models[key.lower()]
        lk = key.lower()
        if lk in lower_aliases:
            if lk in seen:
                chain = " -> ".join(seen + [lk])
                raise ModelsConfigError(f"role_aliases 存在循环引用: {chain}")
            return resolve_target(lower_aliases[lk], seen + [lk])
        return None

    for alias, target in aliases.items():
        if resolve_target(target, [alias.lower()]) is None:
            raise ModelsConfigError(f"role_aliases[{alias}] 指向未知模型: {target}")
    for alias in aliases:
        resolve_target(alias, [])

    default_raw = str(raw.get("default_model") or "").strip()
    if not default_raw:
        raise ModelsConfigError("缺少 default_model（必须指向 models 中一个启用的真实模型名）")
    default_resolved = resolve_target(default_raw, [])
    if default_resolved is None:
        allowed = ", ".join(normalized_models.keys())
        raise ModelsConfigError(
            f"default_model={default_raw!r} 不在 models 中（也不被 role_aliases 解析到已有模型）。"
            f"当前允许的模型: [{allowed}]"
        )

    out = dict(raw)
    out["schema_version"] = int(raw.get("schema_version") or 2)
    out["models"] = normalized_models
    out["role_aliases"] = aliases
    out["default_model"] = default_resolved
    out["_source_path"] = str(source)
    return out


def load_models_doc(path: Optional[Path] = None) -> dict:
    """读取并归一化模型配置；出错抛出 ModelsConfigError。"""
    target = Path(path) if path is not None else find_models_file()
    if target is None:
        raise ModelsConfigError(
            f"找不到模型配置文件（查找顺序：HCQ_MODELS_FILE、{ROOT / 'models.yaml'}、{ROOT / 'models.json'}）"
        )
    raw = _read_raw(target)
    return _normalize(raw, target)


def resolve_model_in_doc(doc: dict, name: str) -> Optional[str]:
    """在已归一化 doc 内解析模型名/别名，返回真实模型名（canonical id）或 None。"""
    if not doc or not name:
        return None
    models = doc.get("models") or {}
    key = str(name).strip()
    if key in models:
        return key
    lower_models = {m.lower(): m for m in models}
    if key.lower() in lower_models:
        return lower_models[key.lower()]
    aliases = {str(k).lower(): str(v) for k, v in (doc.get("role_aliases") or {}).items()}
    seen = set()
    current = key
    while current.lower() in aliases:
        lk = current.lower()
        if lk in seen:
            return None
        seen.add(lk)
        current = aliases[lk]
        if current in models:
            return current
        if current.lower() in lower_models:
            return lower_models[current.lower()]
    return None


def models_public_list(doc: dict) -> list:
    """把归一化 doc 转成 OpenAI /v1/models 风格的公开列表（不含密钥）。"""
    models = (doc or {}).get("models") or {}
    default_model = str((doc or {}).get("default_model") or "")
    out = []
    for model_id, cfg in models.items():
        out.append({
            "id": model_id,
            "object": "model",
            "owned_by": "hcq",
            "name": model_id,
            "provider": str(cfg.get("provider") or ""),
            "description": str(cfg.get("description") or cfg.get("comment") or ""),
            "supports_tools": bool(cfg.get("supports_tools")),
            "default": model_id == default_model,
        })
    return out