#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在独立子进程中执行一个同步/异步工具函数。

用途：admin 的同步工具不能直接丢进 asyncio.to_thread，否则 wait_for 超时只能
放弃等待，底层线程仍会挂住。本 worker 让父进程在超时后 kill 整个进程组，
子进程及其 spawn 的子命令一起回收。

协议：
  stdin  : {"module_path", "func_name", "kwargs", "sender_id"}
  stdout : 最后一行 HCQ_SYNC_RESULT=<json>
"""
from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import os
import sys
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from aup_core import AUPError, AUPResult  # noqa: E402


def _emit(payload: dict) -> None:
    print("HCQ_SYNC_RESULT=" + json.dumps(payload, ensure_ascii=False, default=str), flush=True)


def main() -> int:
    try:
        raw = sys.stdin.read()
        req = json.loads(raw or "{}")
    except Exception as exc:
        _emit({"ok": False, "aup_error": False, "type": "BAD_REQUEST", "message": str(exc)[:500]})
        return 2

    module_path = str(req.get("module_path") or "")
    func_name = str(req.get("func_name") or "")
    kwargs = req.get("kwargs") or {}
    sender_id = str(req.get("sender_id") or "")

    try:
        from plugins.core_utils.trust import set_request_context, set_runtime
        set_request_context(host="127.0.0.1", role="admin", user_id=sender_id)
        set_runtime(sender_id)
    except Exception:
        pass
    try:
        from plugins.core_utils import file_delivery
        file_delivery.set_owner(sender_id)
    except Exception:
        pass

    try:
        mod = importlib.import_module(module_path)
        fn = getattr(mod, func_name)
        value = fn(**kwargs)
        if inspect.isawaitable(value):
            value = asyncio.run(value)
        if isinstance(value, AUPResult):
            _emit({"ok": True, "aup": True, "result": value.to_dict()})
        else:
            _emit({"ok": True, "aup": False, "result": value})
        return 0
    except AUPError as exc:
        _emit({
            "ok": False,
            "aup_error": True,
            "error_code": exc.error_code,
            "message": exc.message,
            "detail": exc.detail,
            "fallback_chain": exc.fallback_chain,
            "suggestion": exc.suggestion,
        })
        return 0
    except BaseException as exc:
        _emit({
            "ok": False,
            "aup_error": False,
            "type": type(exc).__name__,
            "message": str(exc)[:800],
            "trace": traceback.format_exc()[-1200:],
        })
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
