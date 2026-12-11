# -*- coding: utf-8 -*-
"""Model client built from the existing models.json (no duplicated config)."""
import json
import os
from pathlib import Path

from . import config as _config

ROOT = Path(os.environ.get("HCQ_ROOT") or "/home/wxh/robot")
MODELS_FILE = ROOT / "models.json"


def load_model_config(name: str | None = None) -> tuple[str, dict]:
    data = json.loads(MODELS_FILE.read_text(encoding="utf-8"))
    models = data.get("models") or {}
    if not name:
        name = str(_config.get("ENGINE_MODEL", "deepseek-flash-official"))
    if name not in models:
        aliases = data.get("role_aliases") or {}
        name = aliases.get(name, name)
    cfg = models.get(name)
    if not cfg:
        raise KeyError("models.json 中找不到模型: %s" % name)
    return name, cfg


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
