# -*- coding: utf-8 -*-
"""P8 改进闭环公共层（2026-12-26 从 improvement_center.py 拆出）。

职责：路径解析、JSONL 读取、参数脱敏、失败码/阶段提取、身份缺失类 FORBIDDEN 识别。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

_SENSITIVE_KEYS = ("token", "secret", "password", "api_key", "cookie", "authorization", "session")


def _root(root: Optional[Path] = None) -> Path:
    if root is not None:
        return Path(root)
    return Path(os.environ.get("PROJECT_ROOT") or Path(__file__).resolve().parent)


def improvements_dir(root: Optional[Path] = None) -> Path:
    return _root(root) / "workspace" / "improvements"


# --------------------------------------------------------------------------- #
# 数据读取与失败包
# --------------------------------------------------------------------------- #

def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        rows.append(item)
                except Exception:
                    continue
    except OSError:
        pass
    return rows


def _clip(value: Any, limit: int = 240) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\n", " ").strip()
    return text if len(text) <= limit else text[:limit] + "...(截断)"


def sanitize_args(args: Any) -> Dict[str, Any]:
    if not isinstance(args, dict):
        return {"_raw": _clip(args, 160)}
    out: Dict[str, Any] = {}
    for k, v in args.items():
        if any(marker in str(k).lower() for marker in _SENSITIVE_KEYS):
            out[k] = "***"
        elif isinstance(v, (dict, list)):
            out[k] = _clip(json.dumps(v, ensure_ascii=False), 160)
        else:
            out[k] = _clip(v, 160)
    return out


_ERR_CODE_RE = re.compile(r'error_code"?\s*[=:]\s*"?([A-Za-z0-9_]+)')
_NESTED_CODE_RE = re.compile(r'"code"\s*:\s*"([A-Za-z0-9_]+)"')


def extract_error_code(result: Any) -> str:
    text = str(result or "")
    m = _ERR_CODE_RE.search(text)
    code = m.group(1).upper() if m else ""
    if not code or code in ("0", "OK", "NONE", "NULL"):
        nested = _NESTED_CODE_RE.search(text)
        if nested:
            return nested.group(1).upper()
        if "执行失败" in text or "失败" in text:
            return "UNKNOWN"
        return ""
    return code


def extract_stage(result: Any) -> str:
    text = str(result or "")
    cands = []
    for _tool, rest in re.findall(r"([A-Za-z_][A-Za-z0-9_]*):([A-Za-z0-9_:]+)", text):
        if not rest or all(ch.isdigit() or ch == ":" for ch in rest):
            continue
        cands.append(rest)
    return cands[-1] if cands else ""


_IDENTITY_UNKNOWN_MARKERS = ("未识别身份", "非可信本地来源")
REOPEN_THRESHOLD = 3
REOPEN_WINDOW_DAYS = 7


def is_identity_unknown_failure(error_code: str, result: Any) -> bool:
    """判断一条 FORBIDDEN 是否属于“身份缺失/未识别”导致的历史问题。"""
    if str(error_code or "").upper() != "FORBIDDEN":
        return False
    text = str(result or "")
    if any(m in text for m in _IDENTITY_UNKNOWN_MARKERS):
        return True
    return ("API Key" in text or "API_KEY" in text) and ("拒绝" in text or "无效" in text)
