# -*- coding: utf-8 -*-
"""Single-turn CLI for the graph engine (self-test / shadow comparison).

    .venv314/bin/python -m hcq_engine.cli --thread demo --message "你好"
    .venv314/bin/python -m hcq_engine.cli --thread demo --message "看下 CPU" --allow-shell
"""
import argparse
import asyncio
import json
import sys
import uuid

from . import config
from .build import DEFAULT_CHECKPOINT, build

ROOT = config.ROOT
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from langchain_core.messages import HumanMessage  # noqa: E402


def _parse() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="HCQ graph engine, one turn per call")
    ap.add_argument("--message", "-m", required=True)
    ap.add_argument("--thread", default="cli-demo", help="thread_id，检查点按它隔离")
    ap.add_argument("--user", default="local-admin")
    ap.add_argument("--max-rounds", type=int, default=int(config.get("ENGINE_MAX_ROUNDS", 8)))
    ap.add_argument("--allow-shell", action="store_true")
    ap.add_argument("--checkpoint", default=str(DEFAULT_CHECKPOINT))
    ap.add_argument("--source", default="engine", help="会话日志来源：engine / chat / shadow")
    ap.add_argument("--json", action="store_true")
    return ap.parse_args()


async def _run(args: argparse.Namespace) -> int:
    session_id = "private_%s" % args.user
    turn_id = "turn-" + uuid.uuid4().hex[:10]
    try:
        from plugins.core_utils.correlation import set_current
        set_current(session_id=session_id, user_id=args.user, turn_id=turn_id)
    except Exception:
        pass
    try:
        from plugins.core_utils.conversation_log import append as log_append
        log_append(session_id, "user", args.message, user_id=args.user,
                   source=args.source, scope=session_id, turn_id=turn_id)
    except Exception:
        pass

    pipeline, saver = await build(args.checkpoint)
    context = {
        "session_id": session_id,
        "turn_id": turn_id,
        "user_id": args.user,
        "max_rounds": args.max_rounds,
        "allow_shell": args.allow_shell,
        "source": args.source,
        "shadow": args.source == "shadow",
    }
    aborted = ""
    try:
        result = await pipeline.ainvoke(
            {"messages": [HumanMessage(content=args.message)]},
            thread_id=args.thread,
            context=context,
        )
    except Exception as exc:  # noqa: BLE001
        aborted = str(exc)
        result = {}
    finally:
        await saver.close()

    if aborted:
        print("管线中止：%s" % aborted, file=sys.stderr)
        return 2

    reply = result.get("reply") or ""
    if args.json:
        print(json.dumps({"reply": reply, "trace": result.get("trace") or [],
                          "turn_id": turn_id, "thread": args.thread}, ensure_ascii=False))
    else:
        print(reply)
        print("\n--- trace ---")
        for item in result.get("trace") or []:
            print(item)
    return 0


def main() -> int:
    return asyncio.run(_run(_parse()))


if __name__ == "__main__":
    raise SystemExit(main())
