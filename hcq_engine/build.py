# -*- coding: utf-8 -*-
"""Build the HCQ graph engine: events, priorities, checkpointer."""
from pathlib import Path

from miaoli_pipeline import GraphPipeline
from miaoli_saver import InMemoryAdapter, SQLiteAdapter

from . import config, handlers
from .state import GraphContext, GraphState

ROOT = config.ROOT
DEFAULT_CHECKPOINT = config.rpath("ENGINE_CHECKPOINT", "workspace/engine/checkpoints.db")

EVENTS = [
    "on_turn_start",
    "on_before_request",
    "on_request",
    "on_after_request",
    "on_tool_calling",
    "on_turn_end",
    "on_agent_end",
]


async def open_saver(path: str | None = None):
    if path == ":memory:":
        return await InMemoryAdapter.connect("")
    target = Path(path) if path else DEFAULT_CHECKPOINT
    target.parent.mkdir(parents=True, exist_ok=True)
    return await SQLiteAdapter.connect(str(target))


async def build(checkpoint: str | None = None):
    """返回 (pipeline, saver)。saver 由调用方负责 close。"""
    saver = await open_saver(checkpoint)
    pipeline = GraphPipeline[GraphState, GraphContext, GraphState, GraphState](
        GraphState, GraphContext)

    pipeline.register_node("on_turn_start", handlers.reset_turn, handlers.HIGHEST)
    pipeline.register_node("on_turn_start", handlers.build_client, handlers.HIGHEST - 1)
    pipeline.register_node("on_turn_start", handlers.load_prompt_sections, handlers.NORMAL)
    pipeline.register_node("on_turn_start", handlers.inject_time, handlers.LOW)
    pipeline.register_node("on_turn_start", handlers.plugin_hooks_turn_start, handlers.LOWEST)
    pipeline.register_node("on_turn_start", handlers.route_after_turn_start, handlers.MINIMUM)

    pipeline.register_node("on_before_request", handlers.guard_rounds, handlers.HIGHEST)
    pipeline.register_node("on_before_request", handlers.fix_orphan_tool_messages, handlers.MEDIUM)
    pipeline.register_node("on_before_request", handlers.fix_pending_tool_calls, handlers.MEDIUM - 1)
    pipeline.register_node("on_before_request", handlers.plugin_hooks_before_request, handlers.LOWEST)
    pipeline.register_node("on_before_request", handlers.route_after_before_request, handlers.MINIMUM)

    pipeline.register_node("on_request", handlers.call_llm, handlers.NORMAL)
    pipeline.register_node("on_request", handlers.route_to_after_request, handlers.MINIMUM)

    pipeline.register_node("on_after_request", handlers.route_after_request, handlers.NORMAL)
    pipeline.register_node("on_tool_calling", handlers.invoke_tools, handlers.NORMAL)
    pipeline.register_node("on_tool_calling", handlers.route_to_request, handlers.MINIMUM)

    pipeline.register_node("on_turn_end", handlers.finish_turn, handlers.NORMAL)
    pipeline.register_node("on_turn_end", handlers.route_to_agent_end, handlers.MINIMUM)

    pipeline.register_node("on_agent_end", handlers.check_output, handlers.HIGH)
    pipeline.register_node("on_agent_end", handlers.route_end, handlers.MINIMUM)

    pipeline.wire(EVENTS)
    pipeline.compile(checkpointer=saver)
    return pipeline, saver
