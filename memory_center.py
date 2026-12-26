# -*- coding: utf-8 -*-
"""
中央记忆单元（Central Memory Center）
======================================
全局唯一的记忆出入口。统一接管：

1. 短期上下文：原 ai.py 全局 conversation_history 物理迁移至此（_conversations），
   提供 append_message / get_context / set_system / trim / reset 统一 API。
2. 长期记忆：统一封装 memory.json（memory.Memory）与 episodic.log（episodic 模块）读写，
   其他模块禁止直接操作这两类文件。
3. 人格注入：P0~P4 人格常量唯一持有，build_initial_messages() 为唯一组装入口，
   L1 短路 / C 端代理 / 子 Agent 等任何分支不得绕过。
4. 上下文压缩：96000 阈值（CONTEXT_COMPRESS_THRESHOLD）判定 + 记忆巩固压缩收编，
   压缩出的摘要转存长期记忆（memory.json），压缩不丢失核心人格。

用法（ai.py / admin.py）：
    from memory_center import MemoryCenter
    MemoryCenter.append_message(key, "user", prompt)
    history = MemoryCenter.get_context(key)
    messages = MemoryCenter.build_initial_messages(PROFILE_CONTENT, ocr_text)
    if MemoryCenter.should_compress(key):
        await MemoryCenter.compress(key, call_llm=lambda p: await _call_ai_no_compress(key, p))
"""

import json
import logging
import threading
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

from memory_prompts import (
    PROMPT_P0_IDENTITY, PROMPT_P1_CORE_HEAD, PROMPT_P1_CORE_FILE, PROMPT_P1_CORE_DATA, PROMPT_P1_CORE_AUTH, PROMPT_P1_CORE_AUTH_CAPTURE, PROMPT_P1_CORE_DRAW, PROMPT_P1_CORE_TAIL, PROMPT_P1_CORE, PROMPT_P1_STYLE, PROMPT_P1_IMAGE, PROMPT_P1_XMKJ, PROMPT_P1_WEB_SECURITY, PROMPT_P1_SYNC, PROMPT_P4_SHOPPING_SAFETY, PROMPT_P5_DUAL_SYSTEM, PROMPT_P1_SEARCH_BUDGET, SYSTEM_PROMPT, SUMMARY_SYSTEM_PROMPT, PROMPT_P1_MEMORY_RECALL,
)

def _infer_user_id(session_id: str) -> str:
    """从会话键还原用户 id：private_<uid> / group_<gid>_<uid>。"""
    sid = str(session_id or "")
    if sid.startswith("private_"):
        return sid[len("private_"):]
    if sid.startswith("group_"):
        return sid.rsplit("_", 1)[-1]
    return ""


class MemoryCenter:
    """中央记忆单元：短期上下文 / 长期记忆 / 人格注入 / 上下文压缩的唯一出入口"""

    MAX_HISTORY = 150
    # 短期上下文唯一容器（原 ai.py 全局 conversation_history 物理迁移至此）
    _conversations: Dict[str, List[dict]] = {}
    # 每个会话的用户轮序号，用于把 assistant/tool 消息挂回同一轮
    _turn_seq: Dict[str, int] = {}
    _restore_blocked: set = set()
    _lock = threading.Lock()

    # ==================== 短期上下文 ====================

    @classmethod
    def get_storage(cls) -> Dict[str, list]:
        """返回底层容器引用（兼容存量历史代码；新代码一律使用统一 API）"""
        return cls._conversations

    @classmethod
    def get_context(cls, session_id: str, max_len: Optional[int] = None) -> List[dict]:
        """读取会话短期上下文"""
        with cls._lock:
            history = cls._conversations.get(session_id, [])
            if max_len is not None:
                history = history[-max_len:]
            return list(history)

    @classmethod
    def append_message(cls, session_id: str, role: str, content: str,
                       tool_call_id: Optional[str] = None,
                       extra: Optional[dict] = None,
                       user_id: str = "", source: str = "chat",
                       scope: str = "") -> None:
        """追加一条消息（user / assistant / tool / system）
        extra: 额外字段合并（如 assistant 消息的 tool_calls，保证 tool 消息有前置 tool_calls）
        user_id/source/scope: 仅写入原始会话日志，不进入模型上下文"""
        msg = {"role": role, "content": content}
        if tool_call_id:
            msg["tool_call_id"] = tool_call_id
        if extra:
            msg.update(extra)
        with cls._lock:
            history = cls._conversations.setdefault(session_id, [])
            history.append(msg)
            if len(history) > cls.MAX_HISTORY * 2:
                cls._conversations[session_id] = history[-(cls.MAX_HISTORY * 2):]
            if role == "user":
                cls._turn_seq[session_id] = cls._turn_seq.get(session_id, 0) + 1
            seq = cls._turn_seq.get(session_id, 0)
        turn_id = f"{session_id}#{seq}" if seq else ""
        try:
            from plugins.core_utils.correlation import current as _corr_current
            _ctx = _corr_current()
            if _ctx.get("session_id") == session_id and _ctx.get("turn_id"):
                turn_id = _ctx["turn_id"]
        except Exception:
            pass
        try:
            from plugins.core_utils.conversation_log import append as _log_append
            _log_append(
                session_id, role, content,
                user_id=user_id or _infer_user_id(session_id),
                source=source, scope=scope or session_id,
                turn_id=turn_id, tool_call_id=tool_call_id or "",
            )
        except Exception:
            pass

    @classmethod
    def set_system(cls, session_id: str, content: str) -> None:
        """初始化/重置会话：仅保留一条 system 消息"""
        with cls._lock:
            cls._conversations[session_id] = [{"role": "system", "content": content}]

    @classmethod
    def trim(cls, session_id: str, max_len: Optional[int] = None) -> List[dict]:
        """裁剪会话历史到 max_len（默认 MAX_HISTORY）"""
        max_len = max_len or cls.MAX_HISTORY
        with cls._lock:
            history = cls._conversations.get(session_id, [])
            if len(history) > max_len:
                cls._conversations[session_id] = history[-max_len:]
            return cls._conversations.get(session_id, [])

    @classmethod
    def reset(cls, session_id: str) -> None:
        """清空活跃缓存；永久原文仍在，且本次运行不自动重建旧会话。"""
        with cls._lock:
            cls._conversations.pop(session_id, None)
            cls._turn_seq.pop(session_id, None)
            cls._restore_blocked.add(session_id)

    @classmethod
    def _partition_recent(cls, history: List[dict], keep_tokens: int):
        """Keep complete recent user-turn blocks inside a bounded token cache."""
        blocks = []
        start = 0
        for i, msg in enumerate(history):
            if msg.get("role") == "user" and i > start:
                blocks.append((start, i))
                start = i
        if start < len(history):
            blocks.append((start, len(history)))
        if not blocks:
            return list(history), []
        keep_start = 0
        total = 0
        for begin, end in reversed(blocks):
            block = history[begin:end]
            cost = cls.count_messages_tokens(block)
            if keep_start and total + cost > keep_tokens:
                break
            keep_start = begin
            total += cost
            if total >= keep_tokens:
                break
        return history[:keep_start], history[keep_start:]

    @classmethod
    def restore_from_archive(cls, session_id: str) -> bool:
        """Rebuild only a bounded cache from raw logs after a process restart."""
        try:
            from config_center import get_config
            keep_tokens = int(get_config("MEMORY_CONTEXT_KEEP_TOKENS", 8000))
        except Exception:
            keep_tokens = 8000
        messages = []
        try:
            from plugins.core_utils import conversation_log
            records = list(conversation_log.iter_records(
                session_id=session_id, limit=cls.MAX_HISTORY * 2,
            ))
            for rec in reversed(records):
                role = str(rec.get("role") or "")
                content = str(rec.get("content") or "")
                # Tool envelopes are not persisted with their full OpenAI linkage;
                # restore conversational text only, never an invalid tool chain.
                if role in {"user", "assistant"} and content:
                    messages.append({"role": role, "content": content})
        except Exception as e:
            logger.warning("[MemoryCenter] 原文缓存恢复失败: %s", e)
        _older, recent = cls._partition_recent(messages, keep_tokens)
        try:
            from memory import knowledge_db
            latest = knowledge_db.latest_conversation_summary(session_id)
            if latest and latest.get("summary"):
                recent.insert(0, {"role": "system", "content": "【核心状态摘要】" + latest["summary"]})
        except Exception as e:
            logger.warning("[MemoryCenter] 会话摘要恢复失败: %s", e)
        with cls._lock:
            existing = cls._conversations.get(session_id)
            if existing:
                return False
            cls._conversations[session_id] = recent
            cls._turn_seq[session_id] = sum(1 for m in recent if m.get("role") == "user")
        return bool(recent)

    @classmethod
    def ensure_session(cls, session_id: str) -> None:
        """Initialize a new session, or rebuild its cache after a restart."""
        with cls._lock:
            if session_id in cls._conversations:
                return
            blocked = session_id in cls._restore_blocked
            if blocked:
                cls._conversations[session_id] = []
        if not blocked:
            cls.restore_from_archive(session_id)

    @classmethod
    def rollback_to_last_user(cls, session_id: str) -> None:
        """物理回退到最后一个 user 消息之前（阅后即焚：抹除本轮 user 起的全部记录）。

        唯一收口 API：业务代码禁止直接切片底层 dict。有 user 锚点则回退至锚点前，
        无锚点则整体清空。
        """
        with cls._lock:
            history = cls._conversations.get(session_id, [])
            last_user = -1
            for i in range(len(history) - 1, -1, -1):
                if history[i].get("role") == "user":
                    last_user = i
                    break
            if last_user >= 0:
                cls._conversations[session_id] = history[:last_user]
            else:
                cls._conversations.pop(session_id, None)

    # ==================== 人格注入（唯一入口） ====================

    @staticmethod
    def _has_any(text: str, *words: str) -> bool:
        """低成本意图判断：只做关键词命中，不额外调用模型。"""
        low = (text or "").lower()
        return any(w.lower() in low for w in words)

    @classmethod
    def build_initial_messages(cls, profile_content: str = "",
                               ocr_text: str = "",
                               user_text: str = "") -> List[dict]:
        """人格消息唯一组装入口：基础人格常驻，任务规则按需注入。

        user_text 用来判断本轮是否需要图片、XMKJ、购物、搜索、鉴权、绘图、
        文件交付等条件块；不传时只组装基础人格，适合最终总结/摘要路径。
        任何分支（主循环 / L1 直判外的 LLM 路径 / C 端代理 / 子 Agent）组装上下文
        都必须调用本方法，保证人格一致、无法绕过。
        """
        text = user_text or ""
        messages: List[dict] = []
        for block in (PROMPT_P0_IDENTITY, PROMPT_P1_CORE_HEAD):
            if block:
                messages.append({"role": "system", "content": block})

        if cls._has_any(text, "文件", "导出", "报告", "代码", "表格", "下载", "附件", "发我", "保存"):
            messages.append({"role": "system", "content": PROMPT_P1_CORE_FILE})
        if cls._has_any(text, "api", "接口", "json", "正则", "提取", "抓取", "http"):
            messages.append({"role": "system", "content": PROMPT_P1_CORE_DATA})
        if cls._has_any(text, "登录", "登陆", "鉴权", "凭证", "401", "403", "密码", "账号", "扫码", "cookie", "token", "auth"):
            messages.append({"role": "system", "content": PROMPT_P1_CORE_AUTH})
            messages.append({"role": "system", "content": PROMPT_P1_CORE_AUTH_CAPTURE})
        if cls._has_any(text, "画", "绘图", "绘制", "函数图", "几何图", "海报", "插画"):
            messages.append({"role": "system", "content": PROMPT_P1_CORE_DRAW})

        messages.append({"role": "system", "content": PROMPT_P1_CORE_TAIL})
        messages.append({"role": "system", "content": PROMPT_P1_STYLE})

        if cls._has_any(text, "之前", "上次", "昨天", "前天", "记得", "原文", "历史对话", "当时", "提到过", "前面说", "聊天记录"):
            messages.append({"role": "system", "content": PROMPT_P1_MEMORY_RECALL})
        if cls._has_any(text, "搜一下", "搜搜", "搜索", "查询", "查一下", "查查", "最新", "新闻", "价格", "多少钱", "对比", "评测", "网页", "链接", "官网", "资料", "天气"):
            messages.append({"role": "system", "content": PROMPT_P1_SEARCH_BUDGET})
        if ocr_text:
            messages.append({"role": "system", "content": PROMPT_P1_IMAGE})
        if "XMKJ" in text.upper():
            messages.append({"role": "system", "content": PROMPT_P1_XMKJ})
        if cls._has_any(text, "购物", "买", "下单", "支付", "付款", "京东", "淘宝", "拼多多", "购物车", "商品", "订单", "退款", "收货"):
            messages.append({"role": "system", "content": PROMPT_P4_SHOPPING_SAFETY})

        if profile_content:
            messages.append({"role": "system",
                             "content": f"【P2·主人档案】\n{profile_content}"})
        if ocr_text:
            messages.append({"role": "system",
                             "content": f"【P3·图片识别】用户最近发送的图片识别文字为：\n{ocr_text}"})
        return messages

    @classmethod
    def build_system_prompt(cls) -> str:
        """完整人格字符串（P0~P4 拼接），供需要单条 system 的场景使用"""
        return SYSTEM_PROMPT

    @classmethod
    def build_base_prompt(cls) -> str:
        """基础人格字符串：最终总结/摘要用，不携带任务条件块。"""
        return "\n\n".join([
            PROMPT_P0_IDENTITY,
            PROMPT_P1_CORE_HEAD,
            PROMPT_P1_CORE_TAIL,
            PROMPT_P1_STYLE,
        ])

    # ==================== 长期记忆统一封装 ====================

    @classmethod
    def add_long_term(cls, text: str, kind: str = "fact",
                      source: str = "manual", supersedes: str = "",
                      session_id: str = "", entry: str = "manual",
                      meta: Optional[dict] = None) -> str:
        """经主记忆统一汇入策略层处理：取消审批，主人/work 统一汇入同一记忆点。

        群聊他人、其他用户私聊仍被隔离拒绝；汇入前由 memory_unify 做归一化、
        低价值过滤、去重与叙事转现状处理。supersedes 指向保留但不再召回的旧条。
        """
        from memory_policy import submit_memory_write
        res = submit_memory_write(
            session_id=session_id, text=text, kind=kind, source=source,
            supersedes=supersedes, entry=entry, meta=meta,
        )
        return str(res.get("message") or res.get("error") or "")

    @classmethod
    def recall_long_term(cls, query: str, limit: int = 20) -> List[str]:
        """检索稳定事实、偏好与现状；旧结论和过程类 SOP/教训不默认注入。"""
        hits: List[str] = []
        try:
            from memory import Memory
            hits = Memory().search_memories(query, kinds=("fact", "preference", "state")) or []
        except Exception as e:
            logger.warning("[MemoryCenter] memory.json 检索失败: %s", e)
        if len(hits) < limit:
            try:
                from plugins.core_utils.episodic import recall
                epi = recall(query, limit=limit) or []
                for item in epi:
                    content = item.get("content", "") if isinstance(item, dict) else str(item)
                    if content and content not in hits:
                        hits.append(content)
            except Exception as e:
                logger.warning("[MemoryCenter] episodic.log 检索失败: %s", e)
        return hits[:limit]

    @classmethod
    def get_current_states(cls, limit: int = 8) -> List[str]:
        """读取统一记忆中的当前现状（由人格/经历叙事归一而来）。"""
        try:
            from memory import Memory
            return Memory().get_current_states(limit=limit) or []
        except Exception as e:
            logger.warning("[MemoryCenter] 现状记忆读取失败: %s", e)
            return []

    # ==================== 新记忆中心 memory_hub 桥接 ====================

    @classmethod
    def hub(cls):
        """返回新记忆中心实例（独立 SQLite，不复用 memory.json 结构）。"""
        from memory_hub import get_hub
        return get_hub()

    @classmethod
    def hub_stats(cls) -> dict:
        """新记忆中心统计（只读；用于诊断与验收）。"""
        return cls.hub().stats()

    @classmethod
    def hub_recall(cls, query: str, limit: int = 8,
                   kinds: Optional[tuple] = None) -> List[str]:
        """从新记忆中心检索记忆正文（不影响旧 recall_long_term 兼容路径）。"""
        rows = cls.hub().recall(query, kinds=kinds, limit=limit) or []
        return [str(r.get("content") or "") for r in rows if r.get("content")]

    @classmethod
    def hub_trace(cls, memory_id: str) -> dict:
        """读取一条新记忆的完整回溯链（记忆+溯源+原始归档+事件+旧快照）。"""
        return cls.hub().trace(memory_id)

    @classmethod
    def flush_episodic(cls, session_id: str) -> None:
        """情景记忆落盘（episodic.log）——统一入口，禁止其他模块直接操作 episodic.log"""
        try:
            from plugins.core_utils.episodic import maybe_flush
            maybe_flush(session_id, cls._conversations.get(session_id, []))
        except Exception as e:
            logger.error("[MemoryCenter] episodic 落盘失败: %s", e, exc_info=True)

    # ==================== 四层记忆：有界缓存 + 滚动摘要 + 长期记忆 + 原文 ====================

    @classmethod
    def count_tokens(cls, text: str) -> int:
        try:
            import tiktoken
            enc = tiktoken.get_encoding("cl100k_base")
            return len(enc.encode(text))
        except Exception:
            return max(1, len(text) // 2)

    @classmethod
    def count_messages_tokens(cls, history: List[dict]) -> int:
        total = 0
        for msg in history:
            total += cls.count_tokens(msg.get("content", ""))
            total += 4
        return total

    @classmethod
    def should_compress(cls, session_id: str) -> bool:
        """活跃上下文有硬预算；默认 24000，保留旧配置中的更低阈值。"""
        try:
            from config_center import get_config
            threshold = min(
                int(get_config("CONTEXT_COMPRESS_THRESHOLD", 96000)),
                int(get_config("MEMORY_CONTEXT_MAX_TOKENS", 24000)),
            )
        except Exception:
            threshold = 24000
        history = cls._conversations.get(session_id, [])
        if len(history) <= 2:
            return False
        total = cls.count_messages_tokens(history) + cls.count_tokens(cls.build_base_prompt()) + 300
        return total > threshold

    @classmethod
    async def compress(cls, session_id: str,
                       call_llm: Callable[[str], Any]) -> bool:
        """Archive-first compaction; failed persistence never clears active history."""
        with cls._lock:
            history = list(cls._conversations.get(session_id, []))
        if len(history) <= 2:
            return False
        try:
            from config_center import get_config
            keep_tokens = int(get_config("MEMORY_CONTEXT_KEEP_TOKENS", 8000))
        except Exception:
            keep_tokens = 8000
        to_compress, recent = cls._partition_recent(history, keep_tokens)
        if not to_compress:
            return False

        # The raw log is the lossless source of truth.  Generated summaries are
        # persisted separately; every original message must have an exact copy.
        raw_required = [m for m in to_compress if not (
            m.get("role") == "system" and "【核心状态摘要】" in str(m.get("content") or "")
        )]
        try:
            from plugins.core_utils import conversation_log
            if not conversation_log.contains_messages(session_id, raw_required):
                logger.error("[MemoryCenter] 原文档案核验失败，保留活跃上下文 key=%s", session_id)
                return False
        except Exception as e:
            logger.error("[MemoryCenter] 原文档案不可用，放弃压缩: %s", e)
            return False

        compressed_text = "\n".join(
            f"{m.get('role', '')}: {m.get('content', '')}" for m in to_compress
        )
        prompt = f"""请将以下对话历史执行记忆巩固，输出两个部分：

[短期摘要]: 保留当前对话的主题、已确认结论和未完成任务，2-4 句话。若输入含旧摘要，请合并而不是重复。
[长期事实]: 提取用户偏好、重要事实、当前现状与决定性结论（人格/经历叙事请转成当前现状）。没有则写"无"。

对话历史：
{compressed_text}

只输出这两个部分，不要其他解释。"""
        try:
            summary = await call_llm(prompt)
        except Exception as e:
            logger.error(f"[MemoryCenter] 记忆巩固失败: {e}", exc_info=True)
            return False
        if not summary or not summary.strip():
            logger.warning(f"[MemoryCenter] 巩固结果为空，放弃压缩 key={session_id}")
            return False
        short_summary, long_facts = cls._parse_consolidation(summary)
        if not short_summary:
            logger.warning("[MemoryCenter] 缺少短期摘要，保留活跃上下文")
            return False
        try:
            from memory import knowledge_db
            knowledge_db.save_conversation_summary(session_id, short_summary)
        except Exception as e:
            logger.error("[MemoryCenter] 滚动摘要持久化失败，保留活跃上下文: %s", e)
            return False
        if long_facts and long_facts.strip() != "无":
            try:
                _write_msg = cls.add_long_term(
                    long_facts, kind="fact", source="consolidation",
                    session_id=session_id, entry="consolidation",
                )
                logger.info("[MemoryCenter] 长期事实写入处理 key=%s result=%s",
                            session_id, _write_msg[:120])
            except Exception as e:
                logger.error(f"[MemoryCenter] 写入长期记忆失败: {e}", exc_info=True)
        new_history = [{"role": "system", "content": f"【核心状态摘要】{short_summary}"}]
        for msg in recent:
            if msg.get("role") != "system" or "【核心状态摘要】" not in msg.get("content", ""):
                new_history.append(msg)
        with cls._lock:
            cls._conversations[session_id] = new_history
        logger.info("[MemoryCenter] 压缩完成 key=%s 原消息=%d 新消息=%d 原文保留=是",
                    session_id, len(history), len(new_history))
        return True

    @classmethod
    def _parse_consolidation(cls, text: str):
        """Parse bracketed, Chinese-bracketed, or Markdown-style summary headings."""
        import re
        text = str(text or "").strip()
        heading = re.compile(
            r"(?m)^[\s#*\-]*[\[【]?(短期摘要|长期事实)[\]】]?\s*[：:]?\s*\**"
        )
        matches = list(heading.finditer(text))
        parts = {"短期摘要": "", "长期事实": ""}
        if matches:
            for i, match in enumerate(matches):
                end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
                parts[match.group(1)] = text[match.end():end].strip()
            return parts["短期摘要"], parts["长期事实"]
        # Backward-compatible fallback for inline markers.
        m_short = re.search(r"[\[【]短期摘要[\]】](.*?)(?:[\[【]长期事实[\]】]|$)", text, re.S)
        m_long = re.search(r"[\[【]长期事实[\]】](.*?)$", text, re.S)
        if m_short:
            parts["短期摘要"] = m_short.group(1).strip()
        if m_long:
            parts["长期事实"] = m_long.group(1).strip()
        return parts["短期摘要"], parts["长期事实"]
