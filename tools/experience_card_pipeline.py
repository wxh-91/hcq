#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全量工具与模块经验卡产线。

用法（在 /home/wxh/robot 下）：
  ./venv310/bin/python tools/experience_card_pipeline.py --report <报告.json>
  ./venv310/bin/python tools/experience_card_pipeline.py --only tools --limit 3 --dry-run
  ./venv310/bin/python tools/experience_card_pipeline.py --only modules --force

产线流程：
  1. 从 tool_center/tool_center.db 读取全部 active 工具（真实 schema/参数说明/模块/风险）。
  2. 从关键后端模块源码用 AST 提取真实符号与 docstring，作为模块卡事实边界。
  3. 27 次/60s 滑动窗口调用 Seed API，模型只负责把事实整理成结构化经验卡。
  4. 确定性校验：只允许 active 工具、只允许真实参数名/真实符号，过滤模型幻觉。
  5. 幂等写入 knowledge.db 的 experience_cards 表（独立于 skill_base，不污染报错检索）。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import experience_cards  # noqa: E402

DEFAULT_MODEL = "deepseek-v4.1-flash-1214"
RATE_LIMIT = 27
RATE_PERIOD = 60
MAX_CONCURRENCY = 12

MODULES = [
    "ai.py",
    "dz.py",
    "dz_governance_api.py",
    "qq_bridge.py",
    "experience_bank.py",
    "knowledge_db.py",
    "improvement_center.py",
    "improvement_automation.py",
    "memory.py",
    "memory_policy.py",
    "memory_center.py",
    "memory_bridge.py",
    "memory_raw_archive.py",
    "models_store.py",
    "ai_output_sanitizer.py",
    "agent_runtime/orchestrator.py",
    "agent_runtime/worker.py",
    "agent_runtime/planner.py",
    "agent_runtime/store.py",
    "governance/contract.py",
    "governance/catalog.py",
    "governance/skills.py",
    "governance/qq_policy.py",
    "memory_hub/service.py",
    "plugins/core_utils/downloader.py",
    "plugins/core_utils/qq_chat_export.py",
    "plugins/core_utils/llm_replay.py",
    "plugins/core_utils/reply_guard.py",
    "plugins/data_utils/__init__.py",
    "plugins/windows_control/guards.py",
    "plugins/android_control/packages.py",
    "plugins/browser_mcp/__init__.py",
    "plugins/scheduler/__init__.py",
    "plugins/visual_arts/__init__.py",
    "tests/eval/run_eval.py",
]


class RateLimiter:
    def __init__(self, max_calls=RATE_LIMIT, period=RATE_PERIOD):
        self.max_calls = max_calls
        self.period = period
        self.calls = []
        self.lock = threading.Lock()

    def acquire(self):
        while True:
            with self.lock:
                now = time.monotonic()
                self.calls = [t for t in self.calls if now - t < self.period]
                if len(self.calls) < self.max_calls:
                    self.calls.append(now)
                    return
                wait = self.period - (now - self.calls[0]) + 0.5
            time.sleep(max(0.2, wait))


class SeedClient:
    def __init__(self, model: str):
        import yaml

        doc = yaml.safe_load(open(ROOT / "models.yaml", encoding="utf-8"))
        seed = doc["providers"]["seed"]
        self.base = seed["base_url"].rstrip("/")
        self.key = (seed.get("api_keys") or [seed.get("api_key")])[0]
        self.model = model
        self.limiter = RateLimiter()
        self.lock = threading.Lock()
        self.stats = {"calls": 0, "ok": 0, "failed": 0, "http_429": 0, "http_5xx": 0}

    def chat(self, messages, max_tokens=1400, temperature=0.15):
        last_err = ""
        for attempt in range(4):
            self.limiter.acquire()
            payload = {
                "model": self.model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            req = urllib.request.Request(
                self.base + "/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": "Bearer " + self.key,
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            t0 = time.time()
            with self.lock:
                self.stats["calls"] += 1
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                text = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
                with self.lock:
                    self.stats["ok"] += 1
                return {"ok": True, "text": text, "sec": round(time.time() - t0, 2),
                        "model": data.get("model") or self.model}
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")[:300]
                last_err = "HTTP %s: %s" % (exc.code, body)
                if exc.code == 429:
                    with self.lock:
                        self.stats["http_429"] += 1
                    time.sleep(10 + attempt * 10)
                    continue
                if 500 <= exc.code < 600:
                    with self.lock:
                        self.stats["http_5xx"] += 1
                    time.sleep(2 + attempt * 4)
                    continue
                break
            except Exception as exc:  # noqa: BLE001
                last_err = "%s: %s" % (type(exc).__name__, exc)
                time.sleep(1 + attempt * 2)
        with self.lock:
            self.stats["failed"] += 1
        return {"ok": False, "text": "", "sec": 0.0, "err": last_err}


def _load_json_object(text: str):
    if not text:
        return None
    s = text.strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    start = s.find("{")
    end = s.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(s[start:end + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
    return None


def _clean_list(value, max_items=8, max_len=160):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        if isinstance(item, dict):
            item = item.get("text") or item.get("description") or item.get("name") or ""
        s = str(item).strip()
        if s and s not in out:
            out.append(s[:max_len])
        if len(out) >= max_items:
            break
    return out


def load_active_tools():
    conn = sqlite3.connect(str(ROOT / "tool_center" / "tool_center.db"))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT name, description, category, schema_json, params_desc_json, module_path, "
        "func_name, is_danger, need_confirm, roles_json, contract_json "
        "FROM tools WHERE is_active = 1 ORDER BY name"
    ).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            schema = json.loads(d.get("schema_json") or "{}")
        except Exception:
            schema = {}
        fn = schema.get("function") if isinstance(schema, dict) else {}
        params = (fn or {}).get("parameters") or {}
        if not isinstance(params, dict):
            params = {}
        d["schema"] = schema
        d["params"] = params
        d["required"] = list(params.get("required") or [])
        d["properties"] = params.get("properties") if isinstance(params.get("properties"), dict) else {}
        out.append(d)
    return out


def _param_brief(prop):
    if not isinstance(prop, dict):
        return {}
    desc = str(prop.get("description") or "").strip()
    if len(desc) > 220:
        desc = desc[:220] + "..."
    return {
        "type": prop.get("type") or (prop.get("enum") and "enum") or "any",
        "enum": prop.get("enum"),
        "description": desc,
    }


TOOL_PROMPT = """你是 HCQ-Core 后端工具文档工程师。请根据下面来自 tool_center.db 的真实工具元数据，生成一张“工具经验卡”的结构化要点。

硬约束：
1. 只能使用给出的事实；不要编造不存在的能力、参数或路径。
2. related_tools 只能从下面 active 工具名列表里选（最多 5 个，不能包含自己）。
3. example_args 只能使用 schema 中真实存在的参数名；不确定就给空对象。
4. 输出严格 JSON 对象，不要 Markdown、不要额外解释。

active 工具名列表：{active_names}

工具元数据：
- 工具名：{name}
- 分类：{category}
- 模块/函数：{module_path}.{func_name}
- 描述：{description}
- 危险操作：{is_danger}；需要确认：{need_confirm}
- 参数 schema：{schema}
- 参数说明：{params_desc}
- 角色/契约：{roles}

输出 JSON 字段：
{{
  "summary": "一句话用途（<=80字）",
  "when_to_use": "适用场景与边界（<=160字）",
  "usage_steps": ["调用步骤，2-5条"],
  "pitfalls": ["易错点/注意事项，1-4条"],
  "related_tools": ["相关 active 工具名"],
  "keywords": ["检索关键词 3-8 个，含工具名/领域词"],
  "example_args": {{}}
}}"""


def build_tool_card(tool, active_names, client, prompt_meta):
    name = tool["name"]
    properties = tool["properties"]
    prop_brief = {k: _param_brief(v) for k, v in properties.items()}
    schema_brief = {"required": tool["required"], "properties": prop_brief}
    params_desc = tool.get("params_desc_json") or ""
    if isinstance(params_desc, str) and len(params_desc) > 1800:
        params_desc = params_desc[:1800] + "..."
    prompt = TOOL_PROMPT.format(
        active_names=", ".join(sorted(active_names)),
        name=name,
        category=tool.get("category") or "",
        module_path=tool.get("module_path") or "",
        func_name=tool.get("func_name") or "",
        description=str(tool.get("description") or "")[:1200],
        is_danger=bool(tool.get("is_danger")),
        need_confirm=bool(tool.get("need_confirm")),
        schema=json.dumps(schema_brief, ensure_ascii=False),
        params_desc=params_desc,
        roles=(tool.get("roles_json") or "")[:300],
    )
    result = client.chat(
        [{"role": "system", "content": "只输出严格 JSON 对象。"},
         {"role": "user", "content": prompt}],
        max_tokens=2000,
        temperature=0.15,
    )
    parsed = _load_json_object(result.get("text", "")) if result.get("ok") else None
    fallback = False
    if parsed is None and result.get("ok"):
        # 给模型一次修复机会
        fix_prompt = prompt + "\n\n上次输出无法解析为 JSON。请只输出一个合法 JSON 对象，不要有任何注释或 Markdown。"
        result2 = client.chat(
            [{"role": "system", "content": "只输出严格 JSON 对象。"},
             {"role": "user", "content": fix_prompt}],
            max_tokens=2000,
            temperature=0,
        )
        if result2.get("ok"):
            parsed = _load_json_object(result2.get("text", ""))
            if parsed is not None:
                result = result2
    if not isinstance(parsed, dict):
        fallback = True
        desc = str(tool.get("description") or "").strip()
        parsed = {
            "summary": (desc[:80] if desc else ("HCQ 工具：" + name)),
            "when_to_use": desc[:160] or "需要调用该工具时使用。",
            "usage_steps": ["按工具 schema 传入必需参数调用，并检查返回结果是否成功。"],
            "pitfalls": ["危险工具需确认权限并在受控范围执行。" if tool.get("is_danger") else "不要传入 schema 未定义的参数。"],
            "related_tools": [],
            "keywords": [name, str(tool.get("category") or ""), str(tool.get("module_path") or "")],
            "example_args": {},
        }

    summary = str(parsed.get("summary") or "").strip()[:300]
    when = str(parsed.get("when_to_use") or "").strip()[:500]
    steps = _clean_list(parsed.get("usage_steps"), max_items=8, max_len=240)
    pitfalls = _clean_list(parsed.get("pitfalls"), max_items=6, max_len=240)
    if not summary:
        summary = str(tool.get("description") or name)[:180]
    if not when:
        when = str(tool.get("description") or "")[:300]
    if not steps:
        steps = ["按真实 schema 传参调用，并检查返回内容。"]
    related = [
        str(x).strip()
        for x in (parsed.get("related_tools") if isinstance(parsed.get("related_tools"), list) else [])
        if str(x).strip() in active_names and str(x).strip() != name
    ]
    related = list(dict.fromkeys(related))[:5]
    keywords = _clean_list(parsed.get("keywords"), max_items=12, max_len=60)
    for token in (name, str(tool.get("category") or ""), str(tool.get("module_path") or "").replace(".", " ")):
        if token and token not in keywords:
            keywords.append(token)
    keywords = list(dict.fromkeys(keywords))
    example_args = parsed.get("example_args") if isinstance(parsed.get("example_args"), dict) else {}
    # 只保留真实参数名，杜绝模型编造参数
    example_args = {k: v for k, v in example_args.items() if k in properties}

    structured = {
        "tool_name": name,
        "category": tool.get("category") or "",
        "module_path": tool.get("module_path") or "",
        "func_name": tool.get("func_name") or "",
        "description": tool.get("description") or "",
        "is_danger": bool(tool.get("is_danger")),
        "need_confirm": bool(tool.get("need_confirm")),
        "required": tool["required"],
        "params": prop_brief,
        "summary": summary,
        "when_to_use": when,
        "usage_steps": steps,
        "pitfalls": pitfalls,
        "related_tools": related,
        "keywords": keywords,
        "example_args": example_args,
        "fallback": fallback,
    }
    mk = []
    mk.append("# 工具经验卡：" + name)
    mk.append("")
    mk.append("- 分类：%s" % (tool.get("category") or ""))
    mk.append("- 实现：`%s.%s`" % (tool.get("module_path") or "", tool.get("func_name") or ""))
    mk.append("- 风险：%s%s" % (
        "危险操作" if tool.get("is_danger") else "普通操作",
        "（需要确认）" if tool.get("need_confirm") else "",
    ))
    mk.append("")
    mk.append("## 用途")
    mk.append(summary)
    mk.append("")
    mk.append("## 何时使用")
    mk.append(when)
    mk.append("")
    mk.append("## 参数")
    if prop_brief:
        for pname, info in prop_brief.items():
            req = "必填" if pname in tool["required"] else "可选"
            desc = str(info.get("description") or info.get("type") or "")
            mk.append("- `%s`（%s，%s）：%s" % (pname, req, info.get("type") or "any", desc))
    else:
        mk.append("- 无参数")
    if example_args:
        mk.append("")
        mk.append("## 示例参数")
        mk.append("```json")
        mk.append(json.dumps(example_args, ensure_ascii=False, indent=2))
        mk.append("```")
    mk.append("")
    mk.append("## 调用步骤")
    for i, st in enumerate(steps, 1):
        mk.append("%d. %s" % (i, st))
    mk.append("")
    mk.append("## 易错点")
    for p in pitfalls:
        mk.append("- " + p)
    if related:
        mk.append("")
        mk.append("## 关联工具")
        mk.append("、".join("`%s`" % r for r in related))
    content = "\n".join(mk)
    source_hash = hashlib.sha256(
        json.dumps({"name": name, "desc": tool.get("description") or "",
                    "schema": tool.get("schema") or {}, "meta": prompt_meta},
                   ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    return {
        "card_id": "tool:" + name,
        "card_type": "tool",
        "name": name,
        "category": str(tool.get("category") or "tool"),
        "summary": summary,
        "when_to_use": when,
        "content": content,
        "structured": structured,
        "keywords": keywords,
        "source_hash": source_hash,
        "model": (result.get("model") if result.get("ok") else "") or client.model,
        "verified": True,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "_llm": {"ok": bool(result.get("ok")), "sec": result.get("sec"),
                 "fallback": fallback, "raw_head": (result.get("text") or "")[:300]},
    }


def extract_module_facts(rel_path: str):
    p = ROOT / rel_path
    if not p.exists():
        return None
    src = p.read_text(encoding="utf-8", errors="replace")
    lines = src.splitlines()
    facts = {"path": rel_path, "lines": len(lines), "doc": "", "symbols": [], "symbol_names": set()}
    try:
        tree = ast.parse(src)
    except Exception:
        tree = None
    if tree is not None:
        facts["doc"] = (ast.get_docstring(tree) or "").strip()[:500]
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                doc = (ast.get_docstring(node) or "").splitlines()
                facts["symbol_names"].add(node.name)
                facts["symbols"].append({
                    "symbol": node.name,
                    "kind": "function",
                    "signature": "%s(%s)" % (node.name, ast.unparse(node.args)[:120] if hasattr(ast, "unparse") else "..."),
                    "doc": (doc[0][:100] if doc else ""),
                })
            elif isinstance(node, ast.ClassDef):
                doc = (ast.get_docstring(node) or "").splitlines()
                facts["symbol_names"].add(node.name)
                facts["symbols"].append({
                    "symbol": node.name, "kind": "class", "signature": node.name,
                    "doc": (doc[0][:100] if doc else ""),
                })
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        full = node.name + "." + sub.name
                        facts["symbol_names"].add(full)
                        sdoc = (ast.get_docstring(sub) or "").splitlines()
                        facts["symbols"].append({
                            "symbol": full, "kind": "method",
                            "signature": "%s(%s)" % (full, ast.unparse(sub.args)[:100] if hasattr(ast, "unparse") else "..."),
                            "doc": (sdoc[0][:80] if sdoc else ""),
                        })
    facts["symbols"] = facts["symbols"][:70]
    facts["symbol_names"] = sorted(facts["symbol_names"])
    return facts


MODULE_PROMPT = """你是 HCQ-Core 后端架构文档工程师。请根据下面的真实源码符号摘要，生成一张“模块经验卡”。

硬约束：
1. 只能描述给出的文件、符号和 docstring 能支持的事实，不能编造函数/路径/行为。
2. entry_points 的 symbol 必须来自下面真实符号列表。
3. related_tools 只能从 active 工具名里选（最多 5 个）。
4. 输出严格 JSON 对象，不要 Markdown、不要解释。

文件：{path}（{lines} 行）
模块说明：{doc}
真实符号：
{symbols}

active 工具名列表：{active_names}

输出 JSON 字段：
{{
  "summary": "模块职责一句话（<=100字）",
  "when_to_use": "何时需要看/改这个模块（<=180字）",
  "entry_points": [{{"symbol": "真实符号名", "description": "用途（<=80字）"}}],
  "usage_steps": ["维护/调用步骤 2-5条"],
  "pitfalls": ["易错点/边界 1-4条"],
  "related_tools": ["相关 active 工具名"],
  "keywords": ["检索关键词 3-8 个"]
}}"""


def build_module_card(rel_path, active_names, client):
    facts = extract_module_facts(rel_path)
    if facts is None:
        return None
    sym_lines = []
    for s in facts["symbols"][:55]:
        sym_lines.append("- %s [%s] %s%s" % (
            s["symbol"], s["kind"], s["signature"],
            (" — " + s["doc"]) if s.get("doc") else "",
        ))
    if not sym_lines:
        # 即使没有顶层符号，也给出文件前 80 行作为事实
        raw = (ROOT / rel_path).read_text(encoding="utf-8", errors="replace").splitlines()[:80]
        sym_lines = ["(源码前 80 行)\n" + "\n".join(raw)
                     ] if raw else ["(无可提取符号)"]
    prompt = MODULE_PROMPT.format(
        path=rel_path,
        lines=facts["lines"],
        doc=facts["doc"] or "(无模块 docstring)",
        symbols="\n".join(sym_lines),
        active_names=", ".join(sorted(active_names)),
    )
    result = client.chat(
        [{"role": "system", "content": "只输出严格 JSON 对象。"},
         {"role": "user", "content": prompt}],
        max_tokens=2000,
        temperature=0.15,
    )
    parsed = _load_json_object(result.get("text", "")) if result.get("ok") else None
    fallback = False
    if parsed is None and result.get("ok"):
        fix_prompt = prompt + "\n\n上次输出无法解析为 JSON。请只输出一个合法 JSON 对象，不要有任何注释或 Markdown。"
        result2 = client.chat(
            [{"role": "system", "content": "只输出严格 JSON 对象。"},
             {"role": "user", "content": fix_prompt}],
            max_tokens=2000,
            temperature=0,
        )
        if result2.get("ok"):
            parsed = _load_json_object(result2.get("text", ""))
            if parsed is not None:
                result = result2
    symbol_set = set(facts["symbol_names"])
    if not isinstance(parsed, dict):
        fallback = True
        parsed = {
            "summary": (facts["doc"] or ("模块：" + rel_path))[:100],
            "when_to_use": "需要了解或维护 %s 时使用。" % rel_path,
            "entry_points": [{"symbol": s["symbol"], "description": s.get("doc") or s["kind"]}
                             for s in facts["symbols"][:5]],
            "usage_steps": ["先阅读模块 docstring 与入口函数，再沿真实符号定位行为。"],
            "pitfalls": ["以源码和测试为准，不要凭经验假设接口行为。"],
            "related_tools": [],
            "keywords": [rel_path, Path(rel_path).stem, "module"],
        }
    summary = str(parsed.get("summary") or "").strip()[:300] or (facts["doc"] or rel_path)[:120]
    when = str(parsed.get("when_to_use") or "").strip()[:500] or ("查看/维护 %s 时" % rel_path)
    steps = _clean_list(parsed.get("usage_steps"), max_items=8, max_len=240)
    pitfalls = _clean_list(parsed.get("pitfalls"), max_items=6, max_len=240)
    if not steps:
        steps = ["先看模块入口与真实符号，再做最小修改并用测试验证。"]
    entry_points = []
    raw_entries = parsed.get("entry_points") if isinstance(parsed.get("entry_points"), list) else []
    for e in raw_entries:
        if isinstance(e, str):
            e = {"symbol": e, "description": ""}
        if not isinstance(e, dict):
            continue
        sym = str(e.get("symbol") or "").strip()
        if sym in symbol_set:
            entry_points.append({"symbol": sym, "description": str(e.get("description") or "")[:160]})
    if not entry_points:
        entry_points = [{"symbol": s["symbol"], "description": s.get("doc") or s["kind"]}
                        for s in facts["symbols"][:5]]
    related = [
        str(x).strip()
        for x in (parsed.get("related_tools") if isinstance(parsed.get("related_tools"), list) else [])
        if str(x).strip() in active_names
    ]
    related = list(dict.fromkeys(related))[:5]
    keywords = _clean_list(parsed.get("keywords"), max_items=12, max_len=60)
    for token in (rel_path, Path(rel_path).stem, "module"):
        if token and token not in keywords:
            keywords.append(token)
    keywords = list(dict.fromkeys(keywords))
    structured = {
        "module_path": rel_path,
        "lines": facts["lines"],
        "doc": facts["doc"],
        "summary": summary,
        "when_to_use": when,
        "entry_points": entry_points,
        "usage_steps": steps,
        "pitfalls": pitfalls,
        "related_tools": related,
        "keywords": keywords,
        "symbols_total": len(facts["symbols"]),
        "fallback": fallback,
    }
    mk = ["# 模块经验卡：" + rel_path, "", "## 职责", summary, "", "## 何时使用", when, ""]
    mk.append("## 入口符号")
    for e in entry_points:
        mk.append("- `%s`：%s" % (e["symbol"], e.get("description") or ""))
    mk.append("")
    mk.append("## 使用/维护步骤")
    for i, st in enumerate(steps, 1):
        mk.append("%d. %s" % (i, st))
    mk.append("")
    mk.append("## 易错点")
    for p in pitfalls:
        mk.append("- " + p)
    if related:
        mk.append("")
        mk.append("## 关联工具")
        mk.append("、".join("`%s`" % r for r in related))
    content = "\n".join(mk)
    source_hash = hashlib.sha256(
        json.dumps({"path": rel_path, "symbols": facts["symbol_names"], "doc": facts["doc"]},
                   ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    return {
        "card_id": "module:" + rel_path,
        "card_type": "module",
        "name": rel_path,
        "category": "module:" + rel_path.split("/")[0].replace(".py", ""),
        "summary": summary,
        "when_to_use": when,
        "content": content,
        "structured": structured,
        "keywords": keywords,
        "source_hash": source_hash,
        "model": (result.get("model") if result.get("ok") else "") or client.model,
        "verified": True,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "_llm": {"ok": bool(result.get("ok")), "sec": result.get("sec"),
                 "fallback": fallback, "raw_head": (result.get("text") or "")[:300]},
    }


def main():
    ap = argparse.ArgumentParser(description="HCQ 全量工具与模块经验卡产线")
    ap.add_argument("--only", choices=["tools", "modules", "both"], default="both")
    ap.add_argument("--limit", type=int, default=0, help="每类最多生成多少张（冒烟用）")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--force", action="store_true", help="已有卡片也重新生成")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report", default="")
    ap.add_argument("--db", default="")
    args = ap.parse_args()

    db_path = Path(args.db) if args.db else experience_cards.default_db_path()
    tools = load_active_tools()
    active_names = {t["name"] for t in tools}
    existing = set()
    if db_path.exists() and not args.force:
        conn = experience_cards.connect(db_path)
        try:
            experience_cards.ensure_schema(conn)
            existing = {r[0] for r in conn.execute("SELECT card_id FROM experience_cards").fetchall()}
        finally:
            conn.close()

    todo_tools = []
    if args.only in ("tools", "both"):
        for t in tools:
            cid = "tool:" + t["name"]
            if cid not in existing:
                todo_tools.append(t)
        if args.limit:
            todo_tools = todo_tools[: args.limit]
    todo_modules = []
    if args.only in ("modules", "both"):
        for rel in MODULES:
            cid = "module:" + rel
            if cid not in existing and (ROOT / rel).exists():
                todo_modules.append(rel)
        if args.limit:
            todo_modules = todo_modules[: args.limit]

    client = SeedClient(args.model)
    t0 = time.time()
    cards = []
    errors = []

    def work_tool(t):
        try:
            return build_tool_card(t, active_names, client, "tool_card_v1")
        except Exception as exc:  # noqa: BLE001
            return {"_error": "%s: %s" % (type(exc).__name__, exc), "card_id": "tool:" + t["name"]}

    def work_module(rel):
        try:
            c = build_module_card(rel, active_names, client)
            return c if c is not None else {"_error": "missing file", "card_id": "module:" + rel}
        except Exception as exc:  # noqa: BLE001
            return {"_error": "%s: %s" % (type(exc).__name__, exc), "card_id": "module:" + rel}

    with ThreadPoolExecutor(max_workers=MAX_CONCURRENCY) as ex:
        futs = [ex.submit(work_tool, t) for t in todo_tools] + \
               [ex.submit(work_module, rel) for rel in todo_modules]
        for fut in as_completed(futs):
            res = fut.result()
            if "_error" in res:
                errors.append(res)
            else:
                cards.append(res)
            print("[card] done=%d/%d errors=%d%s" % (
                len(cards), len(todo_tools) + len(todo_modules), len(errors),
                (" ERROR " + res.get("_error", "")[:80]) if "_error" in res else "",
            ), flush=True)

    fallback_count = sum(
        1 for c in cards if c.get("structured", {}).get("fallback")
    )
    written = 0
    if not args.dry_run and cards:
        public_cards = [{k: v for k, v in c.items() if not k.startswith("_")} for c in cards]
        written = experience_cards.upsert_cards(public_cards, db_path=db_path)

    report = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": round(time.time() - t0, 1),
        "model": args.model,
        "dry_run": bool(args.dry_run),
        "db_path": str(db_path),
        "active_tools": len(tools),
        "planned_tools": len(todo_tools),
        "planned_modules": len(todo_modules),
        "generated": len(cards),
        "fallback_cards": fallback_count,
        "errors": errors,
        "written": written,
        "stats": client.stats,
        "card_stats": experience_cards.stats(db_path) if not args.dry_run else {},
        "cards_summary": [
            {"card_id": c["card_id"], "summary": c["summary"],
             "fallback": bool(c.get("structured", {}).get("fallback"))}
            for c in sorted(cards, key=lambda x: x["card_id"])
        ],
        "raw_results": [
            {"card_id": c["card_id"], "_llm": c.get("_llm", {})} for c in cards
        ],
    }
    if args.report:
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: report[k] for k in (
        "elapsed_sec", "active_tools", "planned_tools", "planned_modules",
        "generated", "fallback_cards", "written", "stats", "card_stats",
    )}, ensure_ascii=False, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
