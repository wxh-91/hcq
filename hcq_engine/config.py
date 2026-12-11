# -*- coding: utf-8 -*-
"""Engine settings: everything tunable lives in config_center/settings.py.

No magic numbers in the engine modules; if a value can be changed by a human,
it belongs to the console. This module only reads it and resolves paths.
"""
import os
from pathlib import Path

from config_center import settings as _S

ROOT = Path(os.environ.get("HCQ_ROOT") or "/home/wxh/robot")


def get(name: str, default=None):
    return getattr(_S, name, default)


def rpath(name: str, default: str) -> Path:
    """相对路径按项目根解析，绝对路径原样返回。"""
    raw = Path(str(get(name, default)))
    return raw if raw.is_absolute() else (ROOT / raw)


def mode() -> str:
    """控制台为默认值；HCQ_ENGINE_MODE 只用于临时试验，优先级更高。"""
    return str(os.environ.get("HCQ_ENGINE_MODE") or get("ENGINE_MODE", "off")).strip().lower()


def deny_set() -> set:
    raw = str(get("ENGINE_TOOL_DENY", "") or "")
    return {item.strip() for item in raw.replace("\n", ",").split(",") if item.strip()}


def pin_set() -> set:
    raw = str(get("ENGINE_TOOL_PIN", "") or "")
    return {item.strip() for item in raw.replace("\n", ",").split(",") if item.strip()}


def as_bool(name: str, default: bool = False) -> bool:
    return bool(get(name, default))
