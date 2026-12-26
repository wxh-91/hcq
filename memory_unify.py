# -*- coding: utf-8 -*-
"""统一记忆汇入处理层（2026-12-25 口径）。

定位：
- 主人自己的记忆（工作/D　娱乐/QQ 主人）走同一个入口、同一个落点；
- 取消人工审批，但保留“汇入前处理”闸门：归一化、低价值过滤、去重合并、
  人格/经历叙事 -> 现状（state）转换、标签与重要度打分；
- 供 ``memory_policy.submit_memory_write`` 与 DSH mnemon 桥接共同调用。

检索侧由 ``memory.Memory`` 结合关键词与字符 n-gram 相似度完成；本模块不依赖
第三方向量模型，保证 WSL 离线环境可运行、可复现。
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Tuple

VALID_KINDS = ("fact", "preference", "sop", "lesson", "event", "state")

_PUNCT_RE = re.compile(
    r"[\s\u3000\-—–_.,，。、；;:：!！?？…\"'“”‘’（）()【】\[\]《》<>·~～]+"
)
_FILLER_RE = re.compile(
    r"^(嗯+|哦+|噢+|好+|好的|好吧|行|可以|哈哈+|hh+|呵呵|在吗|你好|您好|早|早安|"
    r"早上好|午安|晚安|谢谢|感谢|收到|明白|知道了|ok|okay|嗯嗯|对|是的|没问题)[。.!！?？~～]*$",
    re.I,
)
_EMPTY_FACT_RE = re.compile(r"^(无|没有|暂无|无长期事实|null|none|n/a)[。.\s]*$", re.I)
_PAST_RE = re.compile(
    r"(我以前|我曾经|我过去|以前|曾经|过去|小时候|从小|从前|原来|此前|之前|一直都|总是|老是)"
)
_PRESENT_RE = re.compile(
    r"(现在|如今|目前|当前|现阶段|最近|已经|不再|改为|改成|渐渐|慢慢|学会|变得|习惯了|决定|正在|仍然|还是)"
)
_CLAUSE_SPLIT_RE = re.compile(r"[，。；,;!?！？\n]+")
_PREFIX_RE = re.compile(r"^(?:请)?(?:帮我)?记住[：:\s]*")
_TAG_POOL = (
    "作息", "偏好", "部署", "工作", "学习", "健康", "情绪", "人际", "计划",
    "习惯", "边界", "工具", "项目", "提醒", "身份", "关系", "娱乐", "游戏",
)


def normalize_text(text: Any) -> str:
    value = str(text or "").strip()
    value = _PREFIX_RE.sub("", value).strip()
    value = re.sub(r"^[\-\*•]\s*", "", value)
    return " ".join(value.split())


def semantic_key(text: Any) -> str:
    """去空白与标点、转小写，用于指纹与精确去重。"""
    return _PUNCT_RE.sub("", str(text or "")).lower()


def fingerprint(text: Any) -> str:
    return hashlib.sha256(semantic_key(text).encode("utf-8")).hexdigest()[:24]


def is_low_value(text: Any, entry: str = "") -> bool:
    norm = normalize_text(text)
    if not norm:
        return True
    if str(entry or "").strip().lower() == "explicit":
        return False
    if len(norm) < 2:
        return True
    if _FILLER_RE.match(norm) or _EMPTY_FACT_RE.match(norm):
        return True
    if len(norm) <= 4 and norm.endswith(("?", "？")):
        return True
    return False


def _char_ngrams(text: str) -> set:
    key = semantic_key(text)
    if not key:
        return set()
    if len(key) <= 2:
        return {key}
    return {key[i:i + 2] for i in range(len(key) - 1)}


def similarity_metrics(a: str, b: str) -> Tuple[float, float]:
    """返回 (Jaccard, containment)；containment 用于短记忆被长句包含的召回。"""
    sa, sb = _char_ngrams(a), _char_ngrams(b)
    if not sa or not sb:
        return 0.0, 0.0
    inter = len(sa & sb)
    union = len(sa | sb)
    jaccard = inter / union if union else 0.0
    containment = inter / min(len(sa), len(sb))
    return jaccard, containment


def is_narrative(text: str, kind: str = "") -> bool:
    norm = normalize_text(text)
    if not norm:
        return False
    if str(kind or "").strip().lower() == "state":
        return True
    if not _PAST_RE.search(norm):
        return False
    # 只把第一人称/自述经历视为人格叙事，避免把“过去发布流程是…”改写成现状。
    if "我" in norm:
        return True
    return bool(re.match(r"^(以前|曾经|过去|小时候|从小|从前)", norm))


def derive_state(text: Any, kind: str = "fact") -> Tuple[str, str, str, bool]:
    """返回 (kind_out, content, state_text, narrative)。

    - 人格/经历叙事优先抽取带“现在/如今/目前/已经/不再”等现在时线索的分句，
      生成“现状：…”；没有现在时分句时，去掉过去时间词后归一为现状表述。
    - 已是现状陈述的也补 state_text；普通事实/偏好不强行改写。
    """
    norm = normalize_text(text)
    k = str(kind or "fact").strip().lower()
    narrative = is_narrative(norm, k)
    present_opening = bool(re.match(r"^(现在|目前|当前|现阶段|最近|如今|现状[：:])", norm))
    if narrative or present_opening:
        clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(norm) if c.strip()]
        current: List[str] = []
        for clause in clauses:
            has_present = bool(_PRESENT_RE.search(clause))
            starts_past = bool(re.match(r"^(以前|曾经|过去|小时候|从小|从前)", clause))
            if has_present and not (starts_past and not re.search(r"(现在|如今|目前|当前|最近)", clause)):
                current.append(clause)
        if current:
            state = "现状：" + "；".join(current)
        else:
            stripped = re.sub(
                r"^(?:(?:我曾经|我以前|我过去|以前|曾经|过去|小时候|从小|从前|原来|此前|之前|后来|一直|总是|老是)[，,、\s]*)+",
                "",
                norm,
            ).strip("，, ")
            if not stripped:
                stripped = norm
            state = "现状：" + stripped
        state = re.sub(r"^现状[：:]\s*现状[：:]\s*", "现状：", state)
        return "state", norm, state[:400], narrative
    return k, norm, "", False


def extract_tags(text: Any) -> List[str]:
    norm = str(text or "")
    return [tag for tag in _TAG_POOL if tag in norm][:8]


def importance_score(text: Any, kind: str, entry: str = "") -> float:
    norm = normalize_text(text)
    score = 0.5
    if str(entry or "").lower() == "explicit":
        score += 0.2
    if kind in ("preference", "state"):
        score += 0.15
    elif kind in ("lesson", "sop"):
        score += 0.1
    if len(norm) >= 12:
        score += 0.05
    if len(norm) >= 60:
        score += 0.05
    return round(min(1.0, score), 2)


def process_memory(text: Any, kind: str = "fact", entry: str = "explicit") -> Dict[str, Any]:
    """统一汇入前处理；返回 dict，skip=True 表示不建议落盘。"""
    k = str(kind or "fact").strip().lower()
    if k not in VALID_KINDS:
        raise ValueError("未知记忆类型: " + k)
    norm = normalize_text(text)
    if is_low_value(norm, entry=entry):
        return {
            "skip": True, "reason": "low_value", "content": norm,
            "kind": k, "state_text": "", "narrative": False,
            "fingerprint": fingerprint(norm), "tags": [], "importance": 0.0,
        }
    kind_out, content, state_text, narrative = derive_state(norm, k)
    return {
        "skip": False,
        "reason": "",
        "content": content,
        "kind": kind_out,
        "state_text": state_text,
        "narrative": narrative,
        "fingerprint": fingerprint(content),
        "tags": extract_tags(content + " " + state_text),
        "importance": importance_score(content, kind_out, entry=entry),
    }