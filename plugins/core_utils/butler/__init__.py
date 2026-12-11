# -*- coding: utf-8 -*-
"""HCQ butler skeleton.

Modules:
  owner   — persistent owner principal for non-HTTP jobs
  policy  — L0-L3 deterministic autonomy decisions (shadow by default)
  undo    — trash / snapshot / restore registry
  memory  — facts, artifacts and task links
  events  — normalized local events + salience

See README.md for wiring points and the intended upgrade path.
"""
from .owner import OWNER_ID, ensure_owner_context, is_owner, owner_id, owner_job
from .policy import Decision, RiskAssessment, classify, evaluate_tool_call
from . import events, memory, undo

__all__ = [
    "OWNER_ID", "ensure_owner_context", "is_owner", "owner_id", "owner_job",
    "Decision", "RiskAssessment", "classify", "evaluate_tool_call",
    "events", "memory", "undo",
]
