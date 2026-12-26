# -*- coding: utf-8 -*-
"""Model client built from the unified models.yaml source (legacy models.json compatible)."""
import os
from pathlib import Path

from . import config as _config

ROOT = Path(os.environ.get("HCQ_ROOT") or "/home/wxh/robot")


def _models_path() -> Path:
    env_path = os.environ.get("HCQ_MODELS_FILE", "").strip()
    if env_path:
        return Path(env_path)
    for name in ("models.yaml", "models.yml", "models.json"):
        candidate = ROOT / name
        if candidate.is_file():
            return candidate
    return ROOT / "models.yaml"


def load_model_config(name: str | None = None) -> tuple[str, dict]:
    """加载模型配置；name 为空时按 config_center 的 ENGINE_MODEL（若配置了）-> default_model。"""
    from models_store import load_models_doc, resolve_model_in_doc

    doc = load_models_doc(_models_path())
    requested = str(name or _config.get("ENGINE_MODEL") or "").strip() or str(doc.get("default_model") or "")
    canonical = resolve_model_in_doc(doc, requested)
    if not canonical:
        raise KeyError("models.yaml 中找不到模型: %s" % requested)
    cfg = dict((doc.get("models") or {})[canonical])
    return canonical, cfg


def build_client(name: str | None = None, temperature: float = 0.3):
    from langchain_openai import ChatOpenAI

    name, cfg = load_model_config(name)
    keys = cfg.get("api_keys") or []
    api_key = keys[0] if keys else os.environ.get("DEEPSEEK_API_KEY", "")
    client = ChatOpenAI(
        model=cfg.get("model") or name,
        base_url=cfg.get("base_url"),
        api_key=api_key,
        timeout=cfg.get("timeout", 600),
        temperature=temperature,
        max_retries=1,
    )
    return name, client