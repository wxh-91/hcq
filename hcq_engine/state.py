# -*- coding: utf-8 -*-
"""State and context schema for the HCQ graph engine (Phase B prototype)."""
from typing import Annotated, Any, Dict, List, TypedDict

from langgraph.graph.message import add_messages
from miaoli_graph_channel import UntrackedSectionPatch


def append_list(left: List[Any] | None, right: List[Any] | None) -> List[Any]:
    return (left or []) + (right or [])


class GraphState(TypedDict, total=False):
    """Per-thread graph state, checkpointed every step."""

    # 对话消息：langgraph 的 add_messages reducer，自动按 id 合并/删除
    messages: Annotated[list, add_messages]
    # 系统提示词分段：{段名: (文本, order)}，order 小的在前；None 删除
    prompts: Annotated[Dict[str, tuple], UntrackedSectionPatch]
    # 本轮最终回复
    reply: str
    # 本轮已经请求模型的次数（防止工具循环打转）
    rounds: int
    # 执行轨迹，给 CLI / 影子对比用
    trace: Annotated[List[dict], append_list]


class GraphContext(TypedDict, total=False):
    """Per-invocation context (not checkpointed)."""

    client: Any
    tool_surface: Any
    model_name: str
    session_id: str
    turn_id: str
    user_id: str
    role: str
    max_rounds: int
    allow_shell: bool
    # 会话日志来源标记：chat=真实前端 / engine=命令行自测 / shadow=影子对比
    source: str
    shadow: bool
