# -*- coding: utf-8 -*-
"""长期记忆记录结构与生命周期常量（2026-12-26 从 memory.py 拆出）。

旧 `memory.Memory` 仍负责读写 memory.json；本模块只承载 MemoryRecord 数据结构，
新记忆中心 `memory_hub` 不复用此 schema，仅旧兼容读路径使用。
"""
from dataclasses import dataclass, asdict, field
import hashlib

# ==================== 长期记忆生命周期参数 ====================
DECAY_HALF_LIFE_DAYS = 30.0    # confidence 半衰期（天）
DORMANT_THRESHOLD = 0.3        # 低于此值进入休眠
FORGET_THRESHOLD = 0.1         # 低于此值进入 fading（待清除）
CLEANUP_GRACE_DAYS = 7         # fading 保持天数，之后物理删除
ACCESS_BOOST = 0.2             # 每次命中时的 confidence 增量
INITIAL_CONFIDENCE = 0.8       # 新记忆初始 confidence
MAX_CONFIDENCE = 1.0


@dataclass
class MemoryRecord:
    """长期记忆的结构化记录；superseded 记录保留供冲突审计。"""
    content: str
    created_at: str
    last_accessed_at: str
    access_count: int = 0
    confidence: float = INITIAL_CONFIDENCE
    status: str = "active"      # active / dormant / fading / superseded
    id: str = ""
    kind: str = "fact"         # fact / preference / sop / lesson / event / state
    source: str = "legacy"
    updated_at: str = ""
    supersedes: str = ""
    state_text: str = ""       # 由人格/经历叙事归一出的“现状”表述
    tags: list = field(default_factory=list)
    importance: float = 0.5
    fingerprint: str = ""
    meta: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "MemoryRecord":
        names = cls.__dataclass_fields__
        return cls(**{k: v for k, v in d.items() if k in names})

    @classmethod
    def from_legacy(cls, content: str, now: str) -> "MemoryRecord":
        """旧格式（纯字符串）迁移；id 由内容确定，重复加载不会变化。"""
        stable_id = "m_" + hashlib.sha1((content + "|" + now).encode("utf-8")).hexdigest()[:16]
        return cls(
            content=content,
            created_at=now,
            last_accessed_at=now,
            access_count=0,
            confidence=INITIAL_CONFIDENCE,
            status="active",
            id=stable_id,
            kind="fact",
            source="legacy",
            updated_at=now,
            supersedes="",
        )
