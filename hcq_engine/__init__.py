# -*- coding: utf-8 -*-
"""HCQ graph engine (Phase B prototype).

A langgraph-based turn engine built on the miaoli packages: edgeless event
pipeline, sectioned prompt, per-turn tool surface, SQLite checkpoints.
It runs beside the legacy ai.py loop; production stays untouched until the
shadow comparison passes.
"""
