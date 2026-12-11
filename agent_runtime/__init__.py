# -*- coding: utf-8 -*-
"""HCQ Agent Runtime — 长任务编排、子 Agent、实时事件。

This package is a runtime layer, not a plugin package: it is imported by the
main chat pipeline and by HTTP/SSE routes.  It never bypasses
``admin.execute_tool_directly`` for tool execution.
"""
