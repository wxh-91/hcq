#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QQ Bridge（NapCat / OneBot11 -> HCQ 18082）。

独立于 dz.py 的聊天通道进程：
- 连接本机 OneBot11 WebSocket（默认 127.0.0.1:3000，Bearer token 从 NapCat 配置读取）；
- 私聊好友消息转发到 HCQ /api/model_chat，并把回复发回 QQ；
- 群聊只处理 @ 机器人事件，按 qq_policy 记录最小字段；启用后走无工具的纯聊天回复（只做聊天/情绪价值，不承载工作流）；
- 不进入 dz.py 主进程，不改变 18082 只做本地 HTTP 的通道边界。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import websockets

from governance import qq_policy

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config" / "qq_bridge.json"
LOG = logging.getLogger("qq_bridge")


def _read_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def extract_text(message: Any) -> str:
    if isinstance(message, list):
        parts: List[str] = []
        for seg in message:
            if isinstance(seg, dict) and seg.get("type") == "text":
                data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                parts.append(str(data.get("text") or ""))
        return "".join(parts).strip()
    if isinstance(message, str):
        return message.strip()
    return ""


def chunk_text(text: str, limit: int = 1800) -> List[str]:
    text = str(text or "")
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: List[str] = []
    cur: List[str] = []
    size = 0
    for line in text.splitlines(True):
        if len(line) > limit:
            if cur:
                chunks.append("".join(cur))
                cur, size = [], 0
            for i in range(0, len(line), limit):
                chunks.append(line[i:i + limit])
            continue
        if size + len(line) > limit:
            chunks.append("".join(cur))
            cur, size = [], 0
        cur.append(line)
        size += len(line)
    if cur:
        chunks.append("".join(cur))
    return chunks


class QQBridge:
    def __init__(self, config: Dict[str, Any], root: Path = ROOT):
        self.cfg = dict(config or {})
        self.root = Path(root)
        self.onebot = self._load_onebot()
        self.bot_qq = str(self.cfg.get("bot_qq") or "").strip()
        self.bot_name: str = ""
        self.friends: set[str] = set()
        self.group_history: Dict[str, deque] = {}
        self._ws = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._send_lock = asyncio.Lock()
        self._pending: Dict[str, asyncio.Future] = {}
        self._seen: deque = deque(maxlen=300)
        self._tasks: set[asyncio.Task] = set()
        log_dir = str(self.cfg.get("log_dir") or "workspace/qq_bridge")
        self.log_dir = Path(log_dir)
        if not self.log_dir.is_absolute():
            self.log_dir = (self.root / self.log_dir).resolve()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._log_lock = asyncio.Lock()

    def _load_onebot(self) -> Dict[str, str]:
        raw = str(self.cfg.get("onebot_config_path") or "").strip()
        if not raw:
            raise RuntimeError("onebot_config_path 未配置")
        path = Path(os.path.expanduser(raw))
        data = _read_json(path)
        servers = [
            s for s in ((data.get("network") or {}).get("websocketServers") or [])
            if isinstance(s, dict) and s.get("enable", True)
        ]
        if not servers:
            raise RuntimeError(f"NapCat 配置中没有启用的 websocketServers: {path}")
        s = servers[0]
        host = str(s.get("host") or "127.0.0.1").strip()
        if host in ("0.0.0.0", "::", "[::]"):
            host = "127.0.0.1"
        port = int(s.get("port") or 3000)
        token = str(s.get("token") or "")
        return {"url": f"ws://{host}:{port}/", "token": token}

    def _hcq_url(self, path: str) -> str:
        base = str(self.cfg.get("hcq_base_url") or "http://127.0.0.1:18082").rstrip("/")
        return base + path

    def _append_jsonl(self, filename: str, record: Dict[str, Any]) -> None:
        path = self.log_dir / filename
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    async def _log_event(self, record: Dict[str, Any]) -> None:
        async with self._log_lock:
            self._append_jsonl("events.jsonl", record)

    async def _send_ws(self, payload: Dict[str, Any], timeout: float = 15.0) -> Dict[str, Any]:
        if self._ws is None:
            raise RuntimeError("OneBot WebSocket 未连接")
        echo = "b-" + uuid.uuid4().hex[:12]
        payload = dict(payload)
        payload["echo"] = echo
        fut = asyncio.get_running_loop().create_future()
        self._pending[echo] = fut
        try:
            async with self._send_lock:
                await self._ws.send(json.dumps(payload, ensure_ascii=False))
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(echo, None)

    async def call_action(self, action: str, params: Optional[Dict[str, Any]] = None,
                          timeout: float = 15.0) -> Dict[str, Any]:
        res = await self._send_ws({"action": action, "params": params or {}}, timeout=timeout)
        if str(res.get("status") or "") != "ok":
            raise RuntimeError(f"OneBot {action} failed: {res.get('retcode')} {res.get('message') or res.get('wording') or ''}")
        return res

    async def _send_private(self, qq: str, text: str) -> None:
        chunks = chunk_text(text)
        for chunk in chunks:
            await self.call_action("send_private_msg", {
                "user_id": int(qq),
                "message": [{"type": "text", "data": {"text": chunk}}],
            })

    async def _call_hcq(self, qq: str, text: str) -> Dict[str, Any]:
        if self._session is None:
            timeout = float(self.cfg.get("hcq_timeout_seconds") or 300)
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout))
        payload = {
            "user_id": f"qq:{qq}",
            "message": text,
            "model": str(self.cfg.get("hcq_model") or "deepseek-flash-official"),
        }
        async with self._session.post(self._hcq_url("/api/model_chat"), json=payload) as resp:
            try:
                data = await resp.json(content_type=None)
            except Exception:
                data = {}
            if resp.status >= 400 or not isinstance(data, dict) or not data.get("ok"):
                err = data.get("error") if isinstance(data, dict) else ""
                raise RuntimeError(f"HCQ HTTP {resp.status}: {str(err)[:200]}")
            return data

    async def _send_group(self, group_id: str, qq: str, text: str) -> None:
        chunks = chunk_text(text)
        for i, chunk in enumerate(chunks):
            segs: List[Dict[str, Any]] = []
            if i == 0:
                segs.append({"type": "at", "data": {"qq": int(qq)}})
                segs.append({"type": "text", "data": {"text": " "}})
            segs.append({"type": "text", "data": {"text": chunk}})
            await self.call_action("send_group_msg", {
                "group_id": int(group_id),
                "message": segs,
            })

    async def _call_group_hcq(self, group_id: str, qq: str, text: str,
                              history: List[Dict[str, Any]]) -> Dict[str, Any]:
        if self._session is None:
            timeout = float(self.cfg.get("hcq_timeout_seconds") or 300)
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout))
        payload = {
            "user_id": f"qq_group:{group_id}:user:{qq}",
            "message": text,
            "model": str(self.cfg.get("hcq_model") or "deepseek-flash-official"),
            "chat_only": True,
            "history": history,
        }
        async with self._session.post(self._hcq_url("/api/model_chat"), json=payload) as resp:
            try:
                data = await resp.json(content_type=None)
            except Exception:
                data = {}
            if resp.status >= 400 or not isinstance(data, dict) or not data.get("ok"):
                err = data.get("error") if isinstance(data, dict) else ""
                raise RuntimeError(f"HCQ HTTP {resp.status}: {str(err)[:200]}")
            return data

    async def _on_connected(self) -> None:
        try:
            info = await self.call_action("get_login_info", {}, timeout=10)
            d = info.get("data") or {}
            uin = str(d.get("user_id") or "")
            if uin:
                self.bot_qq = uin
            self.bot_name = str(d.get("nickname") or "").strip()
            LOG.info("OneBot 连接成功：bot_qq=%s nickname=%s", self.bot_qq, self.bot_name or "")
        except Exception as exc:
            LOG.warning("get_login_info 失败: %s", exc)
        try:
            res = await self.call_action("get_friend_list", {}, timeout=10)
            items = res.get("data") or []
            self.friends = {str(x.get("user_id")) for x in items if isinstance(x, dict) and x.get("user_id") is not None}
            LOG.info("好友缓存：%d 个", len(self.friends))
        except Exception as exc:
            LOG.warning("get_friend_list 失败: %s", exc)

    def _on_event(self, event: Dict[str, Any]) -> None:
        if event.get("post_type") != "message":
            return
        mtype = str(event.get("message_type") or "")
        if mtype == "private":
            task = asyncio.create_task(self.handle_private_event(event))
        elif mtype == "group":
            task = asyncio.create_task(self.handle_group_event(event))
        else:
            return
        self._tasks.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            LOG.error("消息处理任务异常: %s: %s", type(exc).__name__, exc,
                      exc_info=(type(exc), exc, exc.__traceback__))

    async def handle_private_event(self, event: Dict[str, Any]) -> None:
        pc = self.cfg.get("private") or {}
        if not pc.get("enabled", True):
            return
        uid = str(event.get("user_id") or "").strip()
        if not uid or uid == self.bot_qq:
            return
        sub = str(event.get("sub_type") or "").strip().lower()
        require_friend = bool(pc.get("require_friend", True))
        if require_friend and sub != "friend" and uid not in self.friends:
            LOG.info("忽略非好友私聊：user_id=%s sub_type=%s", uid, sub or "-")
            return
        text = extract_text(event.get("message")) or str(event.get("raw_message") or "").strip()
        if not text:
            return
        mid = str(event.get("message_id") or "")
        if mid and mid in self._seen:
            return
        if mid:
            self._seen.append(mid)

        started = time.time()
        ok = False
        err = ""
        reply = ""
        sent_fallback = False
        try:
            data = await self._call_hcq(uid, text)
            reply = str(data.get("reply") or "").strip()
            if not reply:
                raise RuntimeError("HCQ 返回空回复")
            await self._send_private(uid, reply)
            ok = True
        except Exception as exc:
            err = f"{type(exc).__name__}: {str(exc)[:200]}"
            LOG.warning("处理私聊失败 user_id=%s: %s", uid, err)
            fallback = str(self.cfg.get("private_error_reply") or "HCQ 后端当前不可用，请稍后再试。")
            try:
                await self._send_private(uid, fallback)
                sent_fallback = True
            except Exception as send_exc:
                LOG.error("发送兜底回复失败: %s", send_exc)
        await self._log_event({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "surface": "private",
            "user_id": f"qq:{uid}",
            "message_id": event.get("message_id"),
            "ok": ok,
            "fallback_sent": sent_fallback,
            "elapsed": round(time.time() - started, 2),
            "reply_chars": len(reply),
            "error": err,
        })

    async def handle_group_event(self, event: Dict[str, Any]) -> None:
        parsed = qq_policy.parse_group_trigger(event, self.bot_qq, root=self.root, bot_name=self.bot_name)
        if not parsed.get("triggered"):
            return
        LOG.info("群聊触发 group_id=%s user_id=%s", event.get("group_id"), event.get("user_id"))
        mid = str(event.get("message_id") or "")
        if mid and mid in self._seen:
            return
        if mid:
            self._seen.append(mid)
        record = qq_policy.sanitize_group_record(event, self.bot_qq, root=self.root, bot_name=self.bot_name)
        if record:
            async with self._log_lock:
                self._append_jsonl("group_records.jsonl", record)
        gc = self.cfg.get("group") or {}
        if not gc.get("enabled", False):
            LOG.info("群聊 @ 已记录，群回复暂未启用（等待容器/安全边界落地）")
            return
        gid = str(event.get("group_id") or "").strip()
        uid = str(event.get("user_id") or "").strip()
        if not gid or not uid or uid == self.bot_qq:
            return
        text = str(parsed.get("text") or "")
        prompt_text = text if text else "（只 @ 了你，没有附带文字）"
        hist = self.group_history.setdefault(gid, deque(maxlen=12))
        started = time.time()
        ok = False
        err = ""
        reply = ""
        sent_fallback = False
        try:
            data = await self._call_group_hcq(gid, uid, prompt_text, list(hist))
            reply = str(data.get("reply") or "").strip()
            if not reply:
                raise RuntimeError("HCQ 返回空群聊回复")
            await self._send_group(gid, uid, reply)
            ok = True
            hist.append({"role": "user", "content": prompt_text})
            hist.append({"role": "assistant", "content": reply})
            LOG.info("群聊回复已发送 group_id=%s user_id=%s chars=%d", gid, uid, len(reply))
        except Exception as exc:
            err = f"{type(exc).__name__}: {str(exc)[:200]}"
            LOG.warning("处理群聊失败 group_id=%s user_id=%s: %s", gid, uid, err)
            fallback = str(self.cfg.get("group_error_reply") or "我刚刚走神了，再 @ 我一下～")
            try:
                await self._send_group(gid, uid, fallback)
                sent_fallback = True
            except Exception as send_exc:
                LOG.error("发送群聊兜底回复失败: %s", send_exc)
        await self._log_event({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "surface": "group",
            "group_id": gid,
            "user_id": f"qq:{uid}",
            "message_id": event.get("message_id"),
            "ok": ok,
            "fallback_sent": sent_fallback,
            "elapsed": round(time.time() - started, 2),
            "reply_chars": len(reply),
            "error": err,
        })

    async def run(self) -> None:
        backoff = 2.0
        while True:
            headers = {"Authorization": "Bearer " + self.onebot["token"]} if self.onebot.get("token") else {}
            try:
                LOG.info("连接 OneBot：%s", self.onebot["url"])
                async with websockets.connect(
                    self.onebot["url"], additional_headers=headers,
                    ping_interval=20, ping_timeout=20, max_size=16 * 1024 * 1024,
                ) as ws:
                    self._ws = ws
                    self._pending = {}
                    backoff = 2.0
                    boot_task = asyncio.create_task(self._on_connected())
                    boot_task.add_done_callback(
                        lambda t: t.exception() if (not t.cancelled() and t.done()) else None
                    )
                    try:
                        async for raw in ws:
                            try:
                                msg = json.loads(raw)
                            except Exception:
                                continue
                            echo = msg.get("echo")
                            if echo and echo in self._pending:
                                fut = self._pending.get(echo)
                                if fut and not fut.done():
                                    fut.set_result(msg)
                                continue
                            if isinstance(msg, dict) and msg.get("post_type"):
                                self._on_event(msg)
                    finally:
                        if not boot_task.done():
                            boot_task.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("OneBot 连接异常：%s；%.1fs 后重连", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 1.8)
            finally:
                self._ws = None
                for fut in list(self._pending.values()):
                    if not fut.done():
                        fut.cancel()
                self._pending = {}

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None


async def _amain() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    cfg = _read_json(CONFIG_PATH)
    bridge = QQBridge(cfg)
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(bridge.run())
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, task.cancel)
        except NotImplementedError:
            pass
    try:
        await task
    except asyncio.CancelledError:
        LOG.info("收到停止信号，退出")
    finally:
        await bridge.close()


if __name__ == "__main__":
    asyncio.run(_amain())