# -*- coding: utf-8 -*-
"""admin.py 的工具参数归一化层（2026-12-26 从 admin.py 拆出）。

职责：解包 args/kwargs 包裹、按同义词组与签名对齐参数名、提取命令文本、拦截全盘扫描命令。
"""
from __future__ import annotations

import json
import re

def _normalize_tool_args(args):
    """[Parameter Normalization] LLM 多包一层 args/kwargs → 智能解包。

    模型调用工具时偶尔把真实参数包成 {"args": {...}} / {"kwargs": "{\"...\": ...}"}
    形态，导致 AUP 校验 required 缺失而 INVALID_ARGUMENT。规则：
    - 仅当 args 的所有键都落在 {args, kwargs} 内（纯包裹形态）才解包；
    - 内层值为 dict 直接提取；值为 JSON 字符串则解析后提取；
    - 解包结果若仍是纯包裹形态，递归再拍平一层，防止双重嵌套。
    正常调用（如 {"query": "..."}）不满足条件，原样返回。
    """
    if not isinstance(args, dict) or not args:
        return args
    keys = set(args.keys())
    if not (keys <= {"args", "kwargs"}) or not keys:
        return args
    inner = {}
    for wk in ("args", "kwargs"):
        if wk not in args:
            continue
        v = args[wk]
        if isinstance(v, dict):
            inner.update(v)
        elif isinstance(v, str):
            try:
                jv = json.loads(v)
                if isinstance(jv, dict):
                    inner.update(jv)
            except Exception:
                pass
    if not inner:
        return args
    iks = set(inner.keys())
    if iks and iks <= {"args", "kwargs"}:
        return _normalize_tool_args(inner)
    return inner


# ===== [Param Align] 语义同义参数强制对齐：模型写 script / script_content 也必须能调通 =====
_SYNONYM_GROUPS = [
    # 执行命令类
    ("cmd", {"command", "shell_command", "script", "script_content", "code", "cmdline",
             "shell", "bash", "program", "exec", "command_line", "cmd_str", "script_text"}),
    # 脚本内容类
    ("script_content", {"script", "code", "bash", "content", "body", "script_text", "cmd"}),
    # 路径类
    ("filepath", {"path", "file", "file_path", "filename", "file_name", "target",
                  "target_path", "dest", "dest_path", "save_path", "output", "out",
                  "directory", "dir"}),
    # 文本内容类
    ("content", {"text", "body", "data", "value", "new_content", "contents"}),
    # 链接类
    ("url", {"link", "href", "video_url", "page_url", "target_url", "uri"}),
    # 其他常见
    ("line_num", {"line", "line_number", "lineno"}),
    ("pattern", {"keyword", "query", "search", "regex", "needle"}),
    ("name", {"task_name", "title", "name_str"}),
]


def _norm_key(k: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(k).lower())


_SYN_LOOKUP = {}
for _canon, _alts in _SYNONYM_GROUPS:
    for _a in _alts:
        _SYN_LOOKUP.setdefault(_norm_key(_a), set()).add(_canon)


def _normalize_args(args: dict, valid_param_names: set) -> dict:
    """按签名强制对齐参数：同名/同义/大小写下划线差异全部归一到签名参数名，避免"语义相同却报缺参"。"""
    used, out = set(), {}
    norm_valid = {_norm_key(n): n for n in valid_param_names}
    for k, v in args.items():
        nk = _norm_key(k)
        target = norm_valid.get(nk)
        if target is None:
            for canon in _SYN_LOOKUP.get(nk, ()):
                if canon in valid_param_names and canon not in out and k not in valid_param_names:
                    target = canon
                    break
        if target is None:
            out[k] = v
        else:
            if target not in out:
                out[target] = v
                used.add(k)
            else:
                out.setdefault(target, v)
    # 仍未提供的关键参数：从剩余别名里再兜一次（已被规范名消费的 key 不得重复映射到另一个参数）
    for canon, alts in _SYNONYM_GROUPS:
        if canon in valid_param_names and canon not in out:
            for a in sorted(alts):
                for k, v in args.items():
                    if k in valid_param_names or k in used:
                        continue
                    if _norm_key(k) == _norm_key(a):
                        out[canon] = v
                        used.add(k)
                        break
                if canon in out:
                    break
    return out


# 全盘扫描类命令：会阻塞全局事件循环，底层直接拒绝
_BLOCKED_SHELL_PAT = re.compile(
    r"(?:\bfind\s+/(?:\s|$|\|)|"
    r"\bdu\s+-[a-zA-Z]*\s*/(?:\s|$|\|)|"
    r"\bls\s+-[a-zA-Z]*[Rr][a-zA-Z]*\s*/(?:\s|$|\|)|"
    r"\bgrep\s+-[a-zA-Z]*[rR][a-zA-Z]*\s+[^\n|]*\s/(?:\s|$|\|)|"
    r"\blocate\s+|"
    r"\btar\s+-[a-zA-Z]*[cC][a-zA-Z]*[fF]\s+[^\n|]*\s/(?:\s|$|\|))"
)


def _pick_cmd(args: dict) -> str:
    for k in ("cmd", "command", "shell_command", "script", "script_content", "code", "cmdline", "shell"):
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return ""
