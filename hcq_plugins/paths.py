# -*- coding: utf-8 -*-
"""路径与配置读取（插件系统内部共用，避免包级循环导入）。"""
import os
from pathlib import Path

from config_center import settings as _settings

ROOT = Path(os.environ.get("HCQ_ROOT") or "/home/wxh/robot")


def get(name: str, default=None):
    return getattr(_settings, name, default)


def plugin_root() -> Path:
    raw = Path(str(get("ENGINE_PLUGIN_DIR", "plugins_v2")))
    return raw if raw.is_absolute() else ROOT / raw


def config_root() -> Path:
    raw = Path(str(get("ENGINE_PLUGIN_CONFIG_DIR", "workspace/plugins")))
    return raw if raw.is_absolute() else ROOT / raw


def trust_file() -> Path:
    raw = Path(str(get("ENGINE_PLUGIN_TRUST_FILE", "workspace/engine/plugin_trust.json")))
    return raw if raw.is_absolute() else ROOT / raw


def trust_enabled() -> bool:
    return str(get("ENGINE_PLUGIN_TRUST", "strict")).strip().lower() != "off"


def disabled_set() -> set:
    raw = str(get("ENGINE_PLUGIN_DISABLED", "") or "")
    return {item.strip() for item in raw.replace("\n", ",").split(",") if item.strip()}
