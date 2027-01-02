# -*- coding: utf-8 -*-
"""对外回复物理净化层（Output Guard）。

规则（来自用户方案，2026-12-17 修订）：
1. 禁止向用户直接发送原始 JSON、JSON 代码块、完整工具调用 payload、完整参数表、根对象/上下文对象。
2. 允许引用必要证据：文件路径、参数名、参数值、错误码、调用阶段、影响范围——用自然语言转述。
3. 错误参数不贴完整 payload：只概括错误类型、必要片段、原因和影响。
4. 单用户局域网工具：不再对密钥/token 等敏感值做掩码（主人需要能取回自己的密钥）；只保留危险内容兜底。
5. 命中后不直接拒绝整段回答，改写为自然语言证据模板；只有危险内容/无法安全改写才整体兜底。
白名单放行：file_path / param_name / value / error_code / step。
"""
from __future__ import annotations

import json
import re

FALLBACK = "系统内部处理中，请重试。"
_EVENT_FALLBACK = "（原始数据已省略）"

_WHITELIST_KEYS = {"file_path", "filepath", "path", "param_name", "param", "parameter",
                   "value", "error_code", "step", "message", "status", "code",
                   "line", "line_num", "reason", "name", "key"}
_DANGEROUS_RE = re.compile(
    r"(?i)(rm\s+-rf|rm\s+-fr|mkfs\.|dd\s+if=|:\(\)\s*\{|chmod\s+[-+]?777|>\s*/dev/sd|"
    r"curl\s+[^|]{0,80}\|\s*(?:ba)?sh|wget\s+[^|]{0,80}\|\s*(?:ba)?sh|DROP\s+TABLE|"
    r"shutil\.rmtree\s*\(\s*[\"']/|format\s+[a-z]:|del\s+/[sfq]|"
    r"\b(?:127\.0\.0\.1|localhost|0\.0\.0\.0)\b)"
)
_FENCE_RE = re.compile(r"```[ \t]*(?:json|JSON)?[ \t]*\n?([\s\S]*?)```")


def _try_json(text: str):
    t = (text or "").strip()
    if not t or t[0] not in "{[":
        return None
    try:
        obj = json.loads(t)
        return obj if isinstance(obj, (dict, list)) else None
    except Exception:
        return None


def _scalar_str(value) -> str:
    s = re.sub(r"\s+", " ", str(value)).strip()
    if len(s) > 200:
        s = s[:200] + "…"
    return s


def _kv(key, value) -> str:
    kl = str(key).lower()
    val = _scalar_str(value)
    if kl in ("file_path", "filepath", "path"):
        return "文件 `%s`" % val
    if kl in ("param_name", "param", "parameter", "name", "key"):
        return "参数 `%s`" % val
    if kl == "value":
        return "值为 `%s`" % val
    if kl == "error_code":
        return "错误码 `%s`" % val
    if kl == "step":
        return "步骤 `%s`" % val
    if kl == "message":
        return "说明：%s" % val
    return "`%s` 值为 `%s`" % (key, val)


def _nl_from_dict(d: dict) -> str:
    if not d:
        return "（无参数）"
    # 工具调用结构 {"name": "...", "arguments": {...}} → 自然语言
    if isinstance(d.get("function"), dict):
        fn = d["function"]
        return _nl_from_dict({"name": fn.get("name"), "arguments": fn.get("arguments")})
    if isinstance(d.get("arguments"), dict) and (d.get("name") or d.get("tool") or d.get("tool_name")):
        args = d["arguments"]
        name = d.get("name") or d.get("tool") or d.get("tool_name")
        return "调用工具 `%s`，参数：%s。" % (_scalar_str(name), _nl_from_dict(args).rstrip("。"))

    # 典型证据模板：{"path":"/a/b","param":"timeout","value":30}
    path_k = next((k for k in d if str(k).lower() in ("file_path", "filepath", "path")), None)
    param_k = next((k for k in d if str(k).lower() in ("param_name", "param", "parameter", "name", "key")), None)
    val_k = next((k for k in d if str(k).lower() == "value"), None)
    if path_k and param_k and val_k and len(d) <= 6:
        return "文件 `%s` 中的参数 `%s` 值为 `%s`。" % (
            _scalar_str(d[path_k]), _scalar_str(d[param_k]), _scalar_str(d[val_k]))

    if len(d) > 8:
        brief = []
        for k in ("file_path", "filepath", "path", "param_name", "param", "error_code", "step"):
            if k in d:
                brief.append(_kv(k, d[k]))
        tail = "涉及 %d 项参数（原始参数表已省略）" % len(d)
        return ("；".join(brief) + "；" + tail + "。") if brief else (tail + "。")

    items = []
    ordered = sorted(d.keys(), key=lambda k: (str(k).lower() not in _WHITELIST_KEYS, str(k)))
    for k in ordered:
        v = d[k]
        if isinstance(v, dict):
            items.append(_nl_from_dict(v).rstrip("。"))
        elif isinstance(v, list):
            if all(isinstance(x, (str, int, float, bool)) for x in v) and len(v) <= 4:
                items.append("%s 为 %s" % (k, "、".join(_scalar_str(x) for x in v)))
            else:
                items.append("%s 共 %d 项（已省略）" % (k, len(v)))
        else:
            items.append(_kv(k, v))
    return "；".join(items) + "。"


def _nl_from_obj(obj) -> str:
    """JSON 数据对象 → 自然语言证据句；危险内容返回空串由上层兜底。"""
    try:
        dump = json.dumps(obj, ensure_ascii=False)
    except Exception:
        dump = str(obj)
    if _DANGEROUS_RE.search(dump):
        return ""
    if isinstance(obj, list):
        if len(obj) > 4:
            return "共 %d 条记录（原始数据已省略）。" % len(obj)
        parts = []
        for it in obj[:4]:
            if isinstance(it, dict):
                parts.append(_nl_from_dict(it).rstrip("。"))
            else:
                parts.append("`%s`" % _scalar_str(it)[:40])
        return ("；".join(p for p in parts if p) + "。") if parts else "原始数据已省略。"
    if isinstance(obj, dict):
        return _nl_from_dict(obj)
    return ""


def _looks_like_data(obj) -> bool:
    if isinstance(obj, dict):
        return bool(obj) and any(isinstance(k, str) for k in obj.keys())
    if isinstance(obj, list):
        return bool(obj) and any(isinstance(x, (dict, list)) for x in obj)
    return False


def _rewrite_inline_json(text: str, fallback: str):
    dec = json.JSONDecoder()
    res = []
    i = 0
    n = len(text)
    changed = False
    while i < n:
        ch = text[i]
        if ch in "{[":
            look = text[i:i + 240]
            if ch == "{" and not re.match(r'\{\s*["\}]', look):
                res.append(ch); i += 1; continue
            if ch == "[" and not re.match(r'\[\s*[\{\[]', look):
                res.append(ch); i += 1; continue
            try:
                obj, end = dec.raw_decode(text[i:])
            except Exception:
                res.append(ch); i += 1; continue
            if _looks_like_data(obj):
                nl = _nl_from_obj(obj)
                res.append(nl if nl else fallback)
                changed = True
                i += end
                continue
        res.append(ch)
        i += 1
    return "".join(res), changed


def guard_text(text: str, fallback: str = FALLBACK) -> str:
    """把含原始 JSON / 工具 payload 的文本改写为自然语言；无命中则原样返回（不做敏感字段掩码）。"""
    if not isinstance(text, str) or not text.strip():
        return text
    out = text
    changed = False

    def _fence_sub(m):
        nonlocal changed
        inner = (m.group(1) or "").strip()
        obj = _try_json(inner)
        if obj is None:
            if inner[:1] in ("{", "[") or '":' in inner:
                changed = True
                return fallback
            return m.group(0)
        changed = True
        nl = _nl_from_obj(obj)
        return nl if nl else fallback

    out = _FENCE_RE.sub(_fence_sub, out)
    if changed and fallback in out:
        return fallback

    out, inline_changed = _rewrite_inline_json(out, fallback)
    if inline_changed and fallback in out:
        return fallback
    changed = changed or inline_changed

    # 兜底：改写后仍残留 JSON 对象起始符 / 工具结构字段 → 安全兜底
    if re.search(r'\{\s*"', out):
        return fallback
    if re.search(r'(?i)\btool_calls\b', out):
        return fallback
    return out


def guard_reply(text: str) -> str:
    """对外回复入口：等价于 guard_text(text, FALLBACK)，保证异常时回退兜底。"""
    try:
        return guard_text(text, fallback=FALLBACK)
    except Exception:
        return FALLBACK


def guard_event(text: str) -> str:
    """工作日志事件文本净化：同样的 JSON→自然语言规则，兜底文本更中性。"""
    try:
        return guard_text(text, fallback=_EVENT_FALLBACK)
    except Exception:
        return _EVENT_FALLBACK