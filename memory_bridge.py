# -*- coding: utf-8 -*-
"""DSH mnemon <-> HCQ 统一记忆桥（2026-12-25 口径）。

目标：DSH 侧 mnemon 记忆与 HCQ 主记忆“打通”，不是两套并行审批/两套孤立存储。

- DSH -> HCQ：读取 ``~/.mnemon/runtime/memories.json`` 的 entries，以及
  ``USER.md`` / ``MEMORY.md`` 中人工写入的非空条目，经 ``submit_memory_write``
  统一处理（低价值过滤、去重、叙事转现状）后写入 HCQ 主记忆 ``memory.json``；
  已处理指纹持久化到 ``workspace/memory_bridge/dsh_mnemon_seen.json``。
- HCQ -> DSH：把 HCQ 主记忆中的“现状”与高重要度事实写入 DSH
  ``runtime/USER.md`` 的受管区块（markers 包裹），DSH 每轮热记忆即可读到；
  不修改 DSH mnemon 的 memories.json 结构，避免破坏插件自身校验。
- 不改变来源边界：桥只以 ``work:dsh-mnemon`` 身份汇入，不会把群聊/他人私聊
  内容引入主人主记忆。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("memory_bridge")

DEFAULT_CONFIG = Path(__file__).resolve().parent / "config" / "memory_bridge.json"
_DEFAULT_MARKERS = {
    "start": "<!-- HCQ_UNIFIED_STATE_START -->",
    "end": "<!-- HCQ_UNIFIED_STATE_END -->",
}
_STATE_HEADER = "## HCQ 统一记忆·现状（自动同步，请勿手工修改本区块）"
_THREAD_LOCK = threading.Lock()
_BRIDGE_THREAD: Optional[threading.Thread] = None


def _root(root: Optional[Any] = None) -> Path:
    if root is not None:
        return Path(root)
    env = str(os.environ.get("PROJECT_ROOT") or "").strip()
    return Path(env) if env else Path(__file__).resolve().parent


def load_config(config_path: Optional[Any] = None) -> Dict[str, Any]:
    path = Path(config_path) if config_path else DEFAULT_CONFIG
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _mnemon_dir(config: Dict[str, Any], override: Optional[Any] = None) -> Path:
    if override:
        return Path(override)
    env = str(os.environ.get("DSH_MNEMON_DIR") or "").strip()
    if env:
        return Path(env)
    configured = str(config.get("dsh_mnemon_dir") or "").strip()
    return Path(configured).expanduser() if configured else Path.home() / ".mnemon"


def _markers(config: Dict[str, Any]) -> Tuple[str, str]:
    m = config.get("state_markers") if isinstance(config.get("state_markers"), dict) else {}
    start = str(m.get("start") or _DEFAULT_MARKERS["start"])
    end = str(m.get("end") or _DEFAULT_MARKERS["end"])
    return start, end


def _atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def _entry_key(source: str, content: str) -> str:
    norm = re.sub(r"\s+", " ", str(content or "")).strip()
    return hashlib.sha256((source + "\x1f" + norm).encode("utf-8")).hexdigest()[:24]


def _read_seen(root: Path) -> Dict[str, str]:
    path = root / "workspace" / "memory_bridge" / "dsh_mnemon_seen.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("seen"), dict):
            return {str(k): str(v) for k, v in data["seen"].items()}
    except Exception:
        pass
    return {}


def _write_seen(root: Path, seen: Dict[str, str]) -> None:
    path = root / "workspace" / "memory_bridge" / "dsh_mnemon_seen.json"
    # 只保留最近 2000 条，避免无限增长。
    items = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:2000]
    payload = {"version": 1, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "seen": dict(items)}
    _atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", 0o600)


def read_mnemon_entries(mnemon_dir: Path) -> List[Dict[str, Any]]:
    """读取 DSH mnemon 运行时记忆；忽略空内容与我们的受管区块。"""
    entries: List[Dict[str, Any]] = []
    runtime = mnemon_dir / "runtime"
    memories_path = runtime / "memories.json"
    try:
        data = json.loads(memories_path.read_text(encoding="utf-8"))
        raw_entries = data.get("entries") if isinstance(data, dict) else []
    except Exception:
        raw_entries = []
    if isinstance(raw_entries, list):
        for item in raw_entries:
            if not isinstance(item, dict):
                continue
            content = str(item.get("content") or "").strip()
            if not content:
                continue
            target = str(item.get("target") or "user")
            entries.append({
                "content": content,
                "kind": "preference" if target == "user" else "fact",
                "target": target,
                "importance": str(item.get("importance") or ""),
                "source": "dsh_mnemon",
                "updated_at": str(item.get("updated_at") or ""),
            })

    config = load_config()
    start, end = _markers(config)
    for md_name, source in (("USER.md", "dsh_mnemon_user_md"),
                            ("MEMORY.md", "dsh_mnemon_memory_md")):
        md_path = runtime / md_name
        try:
            text = md_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        # 移除受管区块，避免把 HCQ 自己投影过去的状态再次回灌。
        text = re.sub(re.escape(start) + r"[\s\S]*?" + re.escape(end), "", text)
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            line = re.sub(r"^[-*•]\s*", "", line).strip()
            if len(line) < 4:
                continue
            entries.append({
                "content": line, "kind": "preference" if md_name == "USER.md" else "fact",
                "target": "user" if md_name == "USER.md" else "memory",
                "importance": "", "source": source, "updated_at": "",
            })
    # 同一内容只保留第一条（memories.json 优先于 md 投影）。
    deduped: List[Dict[str, Any]] = []
    seen_content = set()
    for e in entries:
        key = _entry_key(e["source"], e["content"])
        if key in seen_content:
            continue
        seen_content.add(key)
        deduped.append(e)
    return deduped


def sync_mnemon_to_hcq(root: Optional[Any] = None, config_path: Optional[Any] = None,
                       mnemon_dir: Optional[Any] = None) -> Dict[str, Any]:
    """把 DSH mnemon 新增记忆汇入 HCQ 统一记忆；返回统计。"""
    base = _root(root)
    config = load_config(config_path)
    mdir = _mnemon_dir(config, mnemon_dir)
    result = {"ok": True, "mnemon_dir": str(mdir), "found": 0, "ingested": 0,
              "updated": 0, "skipped": 0, "denied": 0, "already_seen": 0,
              "items": [], "slots": []}
    if not mdir.exists():
        result["note"] = "mnemon_dir_missing"
        return result
    entries = read_mnemon_entries(mdir)
    result["found"] = len(entries)
    seen = _read_seen(base)
    from memory_policy import submit_memory_write
    from memory import Memory
    changed = False
    for e in entries:
        key = _entry_key(e["source"], e["content"])
        if key in seen:
            result["already_seen"] += 1
            continue
        res = submit_memory_write(
            session_id="work:dsh-mnemon",
            text=e["content"], kind=e["kind"], source=e["source"],
            entry="bridge",
            meta={"channel": "dsh_mnemon", "target": e["target"],
                  "importance": e["importance"], "bridge_entry": True},
            root=base,
        )
        status = str(res.get("status") or "")
        if status == "applied":
            msg = str(res.get("message") or "")
            if msg.startswith("已记住"):
                result["ingested"] += 1
            else:
                result["updated"] += 1
        elif status == "skipped":
            result["skipped"] += 1
        else:
            result["denied"] += 1
        item = {"source": e["source"], "status": status,
                "message": str(res.get("message") or res.get("error") or "")[:200],
                "processed": {k: v for k, v in (res.get("processed") or {}).items()
                              if k in ("kind", "state_text", "narrative", "skip", "reason")}}
        result["items"].append(item)
        seen[key] = time.strftime("%Y-%m-%dT%H:%M:%S")
        changed = True
    if changed:
        _write_seen(base, seen)
    try:
        result["slots"] = Memory().get_current_states(limit=int(config.get("max_state_lines") or 8))
    except Exception as exc:
        result["ok"] = False
        result["error"] = str(exc)[:200]
    return result


def project_hcq_to_mnemon(root: Optional[Any] = None, config_path: Optional[Any] = None,
                          mnemon_dir: Optional[Any] = None) -> Dict[str, Any]:
    """把 HCQ 统一记忆的现状投影到 DSH runtime/USER.md 受管区块。"""
    base = _root(root)
    config = load_config(config_path)
    mdir = _mnemon_dir(config, mnemon_dir)
    out = {"ok": True, "mnemon_dir": str(mdir), "written": False,
           "states": 0, "bytes": 0}
    if not mdir.exists():
        out["ok"] = False
        out["error"] = "mnemon_dir_missing"
        return out
    start, end = _markers(config)
    max_lines = max(1, min(int(config.get("max_state_lines") or 8), 32))
    try:
        from memory import Memory
        states = Memory().get_current_states(limit=max_lines)
    except Exception as exc:
        out["ok"] = False
        out["error"] = str(exc)[:200]
        return out
    user_md = mdir / "runtime" / "USER.md"
    try:
        old = user_md.read_text(encoding="utf-8", errors="replace") if user_md.exists() else ""
    except Exception:
        old = ""
    old = re.sub(re.escape(start) + r"[\s\S]*?" + re.escape(end), "", old).strip()
    lines = [start, _STATE_HEADER]
    for s in states:
        lines.append("- " + str(s).replace("\n", " ").strip())
    if not states:
        lines.append("- （暂无需同步的现状记忆）")
    lines.append(end)
    block = "\n".join(lines)
    text = (old + "\n\n" + block + "\n").lstrip("\n")
    # USER.md 有字节上限，保留受管区块并裁剪更早的普通内容。
    max_bytes = max(1024, min(int(config.get("max_user_md_bytes") or 4096), 32768))
    data = text.encode("utf-8")
    if len(data) > max_bytes:
        block_bytes = block.encode("utf-8")
        keep = max(0, max_bytes - len(block_bytes) - 4)
        prefix_bytes = old.encode("utf-8")[-keep:] if keep else b""
        prefix = prefix_bytes.decode("utf-8", errors="ignore")
        text = (prefix.rstrip() + "\n\n" + block + "\n").lstrip("\n")
        data = text.encode("utf-8")
    if data == (user_md.read_bytes() if user_md.exists() else b""):
        out["states"] = len(states)
        out["bytes"] = len(data)
        return out
    _atomic_write(user_md, text, 0o600)
    out.update({"written": True, "states": len(states), "bytes": len(data)})
    return out


def sync_once(root: Optional[Any] = None, config_path: Optional[Any] = None,
              mnemon_dir: Optional[Any] = None) -> Dict[str, Any]:
    inbound = sync_mnemon_to_hcq(root=root, config_path=config_path, mnemon_dir=mnemon_dir)
    outbound = project_hcq_to_mnemon(root=root, config_path=config_path, mnemon_dir=mnemon_dir)
    return {"ok": bool(inbound.get("ok") and outbound.get("ok")),
            "inbound": inbound, "outbound": outbound,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}


def watch_loop(interval: int = 15, root: Optional[Any] = None,
               config_path: Optional[Any] = None, mnemon_dir: Optional[Any] = None,
               stop_event: Optional[threading.Event] = None) -> None:
    iv = max(3, min(int(interval or 15), 3600))
    stop = stop_event or threading.Event()
    while not stop.is_set():
        try:
            sync_once(root=root, config_path=config_path, mnemon_dir=mnemon_dir)
        except Exception as exc:
            logger.warning("[memory_bridge] 同步失败: %s", exc)
        stop.wait(iv)


def start_background(interval: int = 15) -> bool:
    """在 HCQ 后端启动时拉起守护线程；配置不存在/禁用/目录不存在时返回 False。"""
    global _BRIDGE_THREAD
    config = load_config()
    if config.get("enabled") is False:
        return False
    mdir = _mnemon_dir(config)
    if not mdir.exists():
        logger.info("[memory_bridge] DSH mnemon 目录不存在，跳过桥接: %s", mdir)
        return False
    with _THREAD_LOCK:
        if _BRIDGE_THREAD is not None and _BRIDGE_THREAD.is_alive():
            return True
        _BRIDGE_THREAD = threading.Thread(
            target=watch_loop,
            kwargs={"interval": interval or int(config.get("poll_interval_sec") or 15)},
            name="hcq-memory-bridge",
            daemon=True,
        )
        _BRIDGE_THREAD.start()
        return True


def main() -> None:
    parser = argparse.ArgumentParser(description="DSH mnemon <-> HCQ unified memory bridge")
    parser.add_argument("--root", default="")
    parser.add_argument("--config", default="")
    parser.add_argument("--mnemon-dir", default="")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--interval", type=int, default=15)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    root = args.root or None
    config_path = args.config or None
    mnemon_dir = args.mnemon_dir or None
    if args.watch:
        watch_loop(interval=args.interval, root=root, config_path=config_path,
                   mnemon_dir=mnemon_dir)
        return
    res = sync_once(root=root, config_path=config_path, mnemon_dir=mnemon_dir)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()