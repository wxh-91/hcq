# -*- coding: utf-8 -*-
"""pytest collection isolation.

``agent_runtime/test_p2_closure.py`` and ``engine/test_p7_shadow.py`` are
standalone regression scripts (see each file's docstring for the direct
``python ...`` invocation).  They intentionally mutate PROJECT_ROOT / cwd at
module import time for sandbox isolation; collecting them under pytest leaks
that state into unrelated tests.  Keep them out of pytest while preserving
direct script execution.
"""
collect_ignore = [
    "agent_runtime/test_p2_closure.py",
    "engine/test_p7_shadow.py",
]
