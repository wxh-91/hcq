# -*- coding: utf-8 -*-
"""Sectioned system prompt: reuse the existing P0-P5 constants, one source of truth."""
from typing import Dict, Tuple

from memory_center import (
    PROMPT_P0_IDENTITY,
    PROMPT_P1_CORE,
    PROMPT_P1_IMAGE,
    PROMPT_P1_SEARCH_BUDGET,
    PROMPT_P1_STYLE,
    PROMPT_P1_SYNC,
    PROMPT_P1_WEB_SECURITY,
    PROMPT_P1_XMKJ,
    PROMPT_P4_SHOPPING_SAFETY,
    PROMPT_P5_DUAL_SYSTEM,
)

# order 小的在前；数值留出空档，插件可在中间插入自己的段。
BASE_SECTIONS: Dict[str, Tuple[str, int]] = {
    "p0_identity": (PROMPT_P0_IDENTITY, 100),
    "p1_core": (PROMPT_P1_CORE, 200),
    "p1_search_budget": (PROMPT_P1_SEARCH_BUDGET, 210),
    "p1_style": (PROMPT_P1_STYLE, 220),
    "p1_image": (PROMPT_P1_IMAGE, 230),
    "p1_xmkj": (PROMPT_P1_XMKJ, 240),
    "p1_web_security": (PROMPT_P1_WEB_SECURITY, 250),
    "p1_sync": (PROMPT_P1_SYNC, 260),
    "p4_shopping": (PROMPT_P4_SHOPPING_SAFETY, 400),
    "p5_dual_system": (PROMPT_P5_DUAL_SYSTEM, 500),
}


def render(sections: Dict[str, Tuple[str, int]] | None) -> str:
    """按 order 升序拼成一条 system 文本。"""
    if not sections:
        return ""
    ordered = sorted(sections.items(), key=lambda kv: (kv[1][1], kv[0]))
    return "\n\n".join(text for _, (text, _) in ordered if text)
