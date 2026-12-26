# -*- coding: utf-8 -*-
"""data_utils 插件纯辅助层（2026-12-26 从 plugins/data_utils/__init__.py 拆出）。

职责：响应截断、密钥脱敏、请求头解析/加载、JSON 路径导航、Web 安全审计建议。
只依赖 stdlib；插件注册与 HTTP 工具本体仍留在包入口 __init__.py。
"""
from __future__ import annotations

import json
import os
import re

_ROOT = os.environ.get("PROJECT_ROOT") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MAX_RESP = 5000  # 返回截断上限
SECRETS_DIR = _ROOT + "/secrets"


def _clip(text: str, limit: int = MAX_RESP) -> str:
    """截断超长输出，防止上下文爆炸"""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…（输出过长已截断，省略 {len(text) - limit} 字）…"


def _redact(text: str, creds: dict) -> str:
    """凭证净化：返回文本中出现任一凭证值 → 替换为 [REDACTED]，双保险防泄漏"""
    if not creds:
        return text
    out = text
    for v in creds.values():
        if isinstance(v, str) and len(v) >= 4 and v in out:
            out = out.replace(v, "[REDACTED]")
    return out


def _parse_headers(headers) -> dict:
    """把模型传入的 headers 归一化为 dict。

    兼容三种形态：
      1. dict 原样返回；
      2. JSON 字符串（'{"User-Agent": "..."}'）-> json.loads；
      3. 原始文本头（'User-Agent: xxx\nReferer: yyy'）-> 逐行按 'Key: Value' 解析。
    解析失败返回空 dict，避免类型不符把整个请求拦在校验层。
    """
    if headers is None:
        return {}
    if isinstance(headers, dict):
        return headers
    if isinstance(headers, str):
        t = headers.strip()
        if not t:
            return {}
        if t.startswith("{"):
            try:
                obj = json.loads(t)
                if isinstance(obj, dict):
                    return {str(k): str(v) for k, v in obj.items()}
            except (json.JSONDecodeError, ValueError):
                pass
        out = {}
        for line in t.splitlines():
            line = line.strip()
            if not line or ":" not in line:
                continue
            k, _, v = line.partition(":")
            k, v = k.strip(), v.strip()
            if k:
                out[k] = v
        return out
    return {}


def _load_headers(profile: str):
    """读 secrets/{profile}_headers.json；返回 (headers_dict 或 None, 错误信息)"""
    p = os.path.join(SECRETS_DIR, f"{profile}_headers.json")
    if not os.path.exists(p):
        return None, "凭证不存在：secrets/%s_headers.json 未找到（可向主人索要该凭证）" % profile
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f), ""
    except json.JSONDecodeError as e:
        return None, "凭证解析失败（%s）" % e
    except Exception as e:
        return None, "凭证读取失败：%s" % type(e).__name__


def _navigate(obj, path: str):
    """按路径表达式导航 JSON：data.items[0].name / items.0.name 两种写法都支持"""
    tokens = re.findall(r"[^.\[\]]+|\[\d+\]", path)
    cur = obj
    for tok in tokens:
        if tok.startswith("["):
            cur = cur[int(tok[1:-1])]
        elif tok.isdigit():
            cur = cur[int(tok)]
        else:
            cur = cur[tok]
    return cur


def _recommend(findings):
    _cats = {f.get("category") for f in findings}
    _rec = []
    if "info_leak" in _cats:
        _rec.append("删除/禁止访问泄露的敏感文件（.git、.env、备份、配置），并在 Web 服务器层屏蔽点号开头与常见备份扩展名")
    if "security_headers" in _cats:
        _rec.append("补充 Content-Security-Policy、X-Frame-Options、HSTS、X-Content-Type-Options 等安全响应头")
    if "cors" in _cats:
        _rec.append("收紧 CORS：固定允许来源白名单，禁止反射任意 Origin 与通配符，且不随行 Allow-Credentials")
    if "injection" in _cats:
        _rec.append("对输入做参数化查询与输出编码（XSS 转义/SQL 参数绑定），部署 WAF 并禁止把数据库错误回显给客户端")
    if "dir_scan" in _cats:
        _rec.append("收敛/隐藏非必要可访问路径（admin/api/backup 等），对管理后台增加访问控制")
    if not _rec:
        _rec.append("未发现明显高风险项，建议持续保持安全头与访问控制基线")
    return _rec
