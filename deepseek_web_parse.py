# -*- coding: utf-8 -*-
"""网页版 DeepSeek 响应解析层（2026-12-26 从 deepseek_web_integration.py 拆出）。

职责：SSE 流解析（内容/消息 id/搜索引用）、引用附注格式化、模型回复 JSON 抽取。
网络会话、PoW、上传与工具调用仍留在 deepseek_web_integration.py。
"""
from __future__ import annotations

import json
import re
from typing import Optional

async def _parse_sse(stream) -> tuple:
    """解析 chat/completion 的 SSE 流（兼容网页版实测结构与 booleamu 解析逻辑）。

    返回 (content, message_id, references)。message_id 取 event:ready 的
    response_message_id（数字），作为下一轮 parent_message_id。
    references 为搜索引用 [{url, title, cite_index}]。
    """
    content = ""
    message_id: Optional[int] = None
    references: list = []
    saw_search = False            # 出现过 SEARCH 片段（后续 results 归属它）
    last_append_field = "content"  # 简化 chunk {"v":...} 的追加目标
    buffer = ""
    current_event = ""

    async for raw in stream:
        try:
            chunk_str = raw.decode("utf-8", "ignore")
        except Exception:
            continue
        buffer += chunk_str
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            line = line.strip()
            if line.startswith("event: "):
                current_event = line[7:].strip()
                continue
            if not line or not line.startswith("data: "):
                continue
            payload = line[6:].strip()
            if payload in ("[DONE]", "{}"):
                continue
            try:
                chunk = json.loads(payload)
            except (json.JSONDecodeError, ValueError):
                continue

            # event: ready -> 拿 response_message_id
            if current_event == "ready" and isinstance(chunk, dict):
                mid = chunk.get("response_message_id")
                if isinstance(mid, int):
                    message_id = mid
                current_event = ""
                continue

            if not isinstance(chunk, dict):
                continue

            # 完整数据块 {"v":{"response":{...,"fragments":[...]}}}
            v = chunk.get("v")
            if isinstance(v, dict) and isinstance(v.get("response"), dict):
                resp = v["response"]
                mid = resp.get("message_id")
                if isinstance(mid, int):
                    message_id = mid
                frags = resp.get("fragments") or []
                for frag in frags:
                    ftype = frag.get("type")
                    if ftype == "RESPONSE" and frag.get("content"):
                        content += frag["content"]
                        last_append_field = "content"
                    elif ftype == "THINKING" and frag.get("content"):
                        last_append_field = "thinking"
                    elif ftype == "SEARCH":
                        saw_search = True
                if resp.get("search_triggered") is True:
                    saw_search = True
                continue

            # 内容追加 {"p":"response/fragments/-1/content","o":"APPEND","v":"文本"}
            p = chunk.get("p")
            o = chunk.get("o")
            if isinstance(p, str) and "content" in p and o == "APPEND":
                if isinstance(chunk.get("v"), str):
                    content += chunk["v"]
                    last_append_field = "content"
                continue
            if isinstance(p, str) and "thinking" in p and o == "APPEND":
                last_append_field = "thinking"
                continue

            # 搜索引用结果 {"p":"response/fragments/-1/results","v":[{url,title,...}]}
            if isinstance(p, str) and p.endswith("/results") and isinstance(chunk.get("v"), list):
                for item in chunk["v"]:
                    if isinstance(item, dict) and item.get("url"):
                        references.append({
                            "url": item.get("url", ""),
                            "title": item.get("title") or "",
                            "cite_index": item.get("cite_index"),
                        })
                continue

            # BATCH / status / token 用量等：清空追加目标
            if (p == "response" and o == "BATCH") or p in ("response/status",
                                                            "response/accumulated_token_usage"):
                last_append_field = ""
                continue

            # 简化 chunk {"v":"文本"}（无 p/o）
            if "v" in chunk and "p" not in chunk and "o" not in chunk \
                    and isinstance(chunk.get("v"), str):
                if last_append_field == "thinking":
                    continue
                content += chunk["v"]

            # 兼容 OpenAI 格式 delta（兜底）
            if chunk.get("choices"):
                delta = chunk["choices"][0].get("delta") or {}
                if delta.get("content"):
                    content += delta["content"]
    # end async for

    content = content.strip()
    if not content:
        raise RuntimeError("C 端 DeepSeek 会话返回空内容")
    return content, message_id, references


def _format_reply(content: str, references: list) -> str:
    """把搜索引用（联网结果）附到正文末尾，便于上层/用户直接看到实时来源"""
    refs = [r for r in references if r.get("url")]
    if not refs:
        return content
    lines = []
    for i, r in enumerate(refs[:5], 1):
        title = (r.get("title") or "").strip()
        url = r["url"]
        lines.append(f"[{i}] {title} - {url}" if title else f"[{i}] {url}")
    return content + "\n\n参考链接：\n" + "\n".join(lines)


def _extract_json(text: str) -> dict:
    """从模型回复里抽取 JSON；失败时保留原文，不让上层崩。"""
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(raw[start:end + 1])
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, ValueError):
            pass
    return {"_parse_error": True, "raw": text}
