# -*- coding: utf-8 -*-
"""Agent runtime budgets.

All values are deliberately bounded.  The point is not to make an unbounded
autonomous loop; it is to let one task take multiple steps and multiple
workers while remaining cancellable/observable at the code layer.
"""
import os

MAX_SUBTASKS = int(os.getenv("HCQ_AGENT_MAX_SUBTASKS", "8"))
MAX_CONCURRENT_WORKERS = int(os.getenv("HCQ_AGENT_MAX_CONCURRENT_WORKERS", "2"))
MAX_WORKER_STEPS = int(os.getenv("HCQ_AGENT_MAX_WORKER_STEPS", "8"))
TASK_TIMEOUT = int(os.getenv("HCQ_AGENT_TASK_TIMEOUT", "1800"))
WORKER_TIMEOUT = int(os.getenv("HCQ_AGENT_WORKER_TIMEOUT", "600"))
PLANNER_TIMEOUT = int(os.getenv("HCQ_AGENT_PLANNER_TIMEOUT", "180"))
SUMMARIZER_TIMEOUT = int(os.getenv("HCQ_AGENT_SUMMARIZER_TIMEOUT", "120"))
MAX_TASK_CONTEXT_CHARS = int(os.getenv("HCQ_AGENT_MAX_CONTEXT_CHARS", "12000"))
# P2：失败分类后的有界重规划 / 单子任务重试 / 工具循环检测
MAX_REPLANS = int(os.getenv("HCQ_AGENT_MAX_REPLANS", "2"))
WORKER_RETRY = int(os.getenv("HCQ_AGENT_WORKER_RETRY", "1"))
LOOP_LIMIT = int(os.getenv("HCQ_AGENT_LOOP_LIMIT", "3"))
# P4：单个长任务（含 planner / worker / replan / summarizer）的总 token 预算；0 = 不限。
TOKEN_BUDGET = int(os.getenv("HCQ_AGENT_TOKEN_BUDGET", "400000"))