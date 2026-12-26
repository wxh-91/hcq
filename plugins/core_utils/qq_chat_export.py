# -*- coding: utf-8 -*-
"""QQ 聊天记录导出核心：自然语言解析 + 定稿纯文本格式。

这个模块不依赖 AUP 或 miaoli_plugin，只做三件事：
1. 把用户原话里的好友名 / 日期范围 / 私聊还是群聊解析出来；
2. 通过 qqnt-chat-export 的本地 HTTP 接口刷新索引，并直接读取它的 index.sqlite；
3. 按定稿格式生成纯文本，登记成本地可下载附件。

调用方：
- plugins/qq_chat_export/main.py       （AUP / 当前 8082 主链路）
- plugins_v2/qq_chat_export/main.py    （HCQ 图引擎 / 后续架构）
"""
from __future__ import annotations

import calendar
import json
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    from plugins.core_utils.turn_context import get_user_text
except Exception:
    def get_user_text() -> str:
        return ""

DEFAULT_API_BASE = "http://127.0.0.1:18080"
DEFAULT_OUTPUT_DIR = "workspace/exports/qq_chat"
from plugins.core_utils.qq_export_parsers import (
    DEFAULT_SELF_LABEL, DEFAULT_TIMEZONE, ExportError, ChatInfo, DateToken, _clean, _norm_name, _cn_to_int, _normalize_dates_text, _date_tokens, _year_from_context, _month_from_context, _resolve_token, _add_months, parse_date_range, _iso_date, parse_friend, parse_flags, _role_label, parse_role_labels,
)

DEFAULT_CONFIG = {
    "api_base": DEFAULT_API_BASE,
    "work_dir": "",
    "output_dir": DEFAULT_OUTPUT_DIR,
    "self_label": DEFAULT_SELF_LABEL,
    "auto_refresh": True,
    "strict_quotes": False,
    "max_candidates": 8,
    "excerpt_distance": 5,
    "excerpt_chars": 6,
    "curl_path": "/mnt/c/Windows/System32/curl.exe",
    "refresh_timeout_seconds": 60,
}

_QUOTE_RE = re.compile(r"^\[回复: (.*?)\] (.*)$", re.S)
_NO_INFO = {
    "嗯", "恩", "哦", "噢", "好", "好的", "行", "可以", "对", "对的", "是",
    "是的", "真的", "真的！", "谢谢", "多谢", "收到", "知道了", "明白了",
    "在吗", "在", "没事", "好的呢", "好呀", "行吧", "好吧", "？", "？?",
    "。。。", "……", "。", "，", "！", "!",
}


def hcq_root() -> Path:
    return Path(os.environ.get("HCQ_ROOT") or "/home/wxh/robot")


def load_config(settings: Optional[dict] = None) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    # 中央控制台（settings.py 基线 + console_overlay.json 热覆盖）是唯一配置源。
    # 插件目录下的 qq_chat_export.json 只保留空对象，供 v2 宿主做启用/信任登记。
    try:
        from config_center import get_config

        mapping = {
            "api_base": "QQ_CHAT_EXPORT_API_BASE",
            "work_dir": "QQ_CHAT_EXPORT_WORK_DIR",
            "output_dir": "QQ_CHAT_EXPORT_OUTPUT_DIR",
            "self_label": "QQ_CHAT_EXPORT_SELF_LABEL",
            "curl_path": "QQ_CHAT_EXPORT_CURL_PATH",
            "auto_refresh": "QQ_CHAT_EXPORT_AUTO_REFRESH",
            "strict_quotes": "QQ_CHAT_EXPORT_STRICT_QUOTES",
            "max_candidates": "QQ_CHAT_EXPORT_MAX_CANDIDATES",
            "excerpt_distance": "QQ_CHAT_EXPORT_EXCERPT_DISTANCE",
            "excerpt_chars": "QQ_CHAT_EXPORT_EXCERPT_CHARS",
            "refresh_timeout_seconds": "QQ_CHAT_EXPORT_REFRESH_TIMEOUT",
        }
        for key, setting_name in mapping.items():
            value = get_config(setting_name, None)
            if value is not None:
                cfg[key] = value
    except Exception:
        pass
    # 插件宿主传入的 settings 只作兜底，不覆盖中央控制台。
    if settings:
        for key, value in settings.items():
            if key in DEFAULT_CONFIG and cfg.get(key) in (None, ""):
                cfg[key] = value
    return cfg


def _curl_path(cfg: dict) -> str:
    candidates = [cfg.get("curl_path"), "/mnt/c/Windows/System32/curl.exe", "curl.exe"]
    for candidate in candidates:
        if not candidate:
            continue
        if os.path.isabs(candidate):
            if os.path.exists(candidate):
                return str(candidate)
        else:
            return str(candidate)
    raise ExportError("找不到 curl，无法调用 Windows 上的 QQ 插件接口", "CURL_MISSING")


def _api_request(cfg: dict, method: str, path: str, payload: Optional[dict] = None,
                 timeout: Optional[float] = None) -> Any:
    base = str(cfg.get("api_base") or DEFAULT_API_BASE).rstrip("/")
    timeout = float(timeout or cfg.get("api_timeout_seconds") or 30)
    curl = _curl_path(cfg)
    args = [
        curl, "-sS", "--max-time", str(int(timeout)), "-X", method.upper(), base + path,
        "-H", "x-qqnt-action: 1", "-H", "Origin: " + base,
    ]
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        args += ["-H", "Content-Type: application/json; charset=utf-8", "--data-binary", "@-"]
    try:
        proc = subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout + 5)
    except Exception as exc:
        raise ExportError("QQ 插件接口调用失败：%s" % exc, "API_UNREACHABLE") from exc
    raw = (proc.stdout or b"").decode("utf-8", "replace").strip()
    err = (proc.stderr or b"").decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        raise ExportError(
            "QQ 插件接口不可达（先确认 HCQ/DSH 宿主已启动）：%s" % (err or raw or proc.returncode),
            "API_UNREACHABLE",
        )
    try:
        return json.loads(raw or "{}")
    except Exception as exc:
        raise ExportError("QQ 插件返回了非 JSON 内容：%s" % raw[:200], "API_BAD_JSON") from exc


def _candidate_work_dirs(cfg: dict) -> List[Path]:
    explicit = str(cfg.get("work_dir") or "").strip()
    if explicit:
        return [Path(explicit).expanduser()]
    found: List[Path] = []
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA") or ""
        if local:
            found.append(Path(local) / "dsh-qqnt-chat-export" / "work")
    else:
        users = Path("/mnt/c/Users")
        if users.is_dir():
            for user_dir in users.iterdir():
                candidate = user_dir / "AppData" / "Local" / "dsh-qqnt-chat-export" / "work"
                if candidate.is_dir():
                    found.append(candidate)
    return found


def _work_dir(cfg: dict) -> Path:
    candidates = _candidate_work_dirs(cfg)
    if not candidates:
        raise ExportError(
            "找不到 qqnt-chat-export 的工作目录。请确认插件已安装，或在控制台配置 work_dir。",
            "WORKDIR_MISSING",
        )
    existing = [p for p in candidates if (p / "index.sqlite").is_file()]
    if not existing:
        raise ExportError(
            "找到工作目录但没有 index.sqlite；请先在 QQ 聊天记录面板完成建索引。",
            "INDEX_MISSING",
        )
    existing.sort(key=lambda p: (p / "index.sqlite").stat().st_mtime, reverse=True)
    return existing[0]


def _connect_index(work: Path) -> sqlite3.Connection:
    path = work / "index.sqlite"
    con = sqlite3.connect(str(path), timeout=10)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA query_only = ON")
    except Exception:
        pass
    return con


def _ensure_ready(cfg: dict) -> dict:
    """检查 qqnt 插件；接口不可达但本地索引存在时，允许离线读索引。"""
    try:
        status = _api_request(cfg, "GET", "/api/status")
    except ExportError as exc:
        if exc.code in {"API_UNREACHABLE", "CURL_MISSING"}:
            return {
                "api_ok": False,
                "warning": "QQ 插件接口不可达（WSL 互操作可能失效），本次使用现有 index.sqlite；"
                           "需要最新消息时请在 QQ 聊天记录面板手动同步。",
            }
        raise
    if not status.get("key"):
        raise ExportError(
            "QQ 数据库密钥还没提取。请先在 QQ 聊天记录面板点“提取密钥”，再重试。",
            "KEY_MISSING",
        )
    if not (status.get("index") or {}).get("exists"):
        raise ExportError(
            "QQ 索引还没建立。请先在 QQ 聊天记录面板同步一次，再重试。",
            "INDEX_MISSING",
        )
    if not cfg.get("auto_refresh", True):
        return {"api_ok": True, "status": status}

    try:
        _api_request(cfg, "POST", "/api/index/build", {})
    except ExportError:
        # 已有构建在跑时接口会返回 409；下面统一以 /api/status 为准。
        pass
    deadline = time.time() + float(cfg.get("refresh_timeout_seconds") or 60)
    while time.time() < deadline:
        status = _api_request(cfg, "GET", "/api/status")
        build = status.get("build") or {}
        state = str(build.get("state") or "").lower()
        if state not in {"queued", "running"}:
            if state == "failed" or build.get("error"):
                raise ExportError("QQ 索引刷新失败：%s" % (build.get("error") or "未知错误"), "INDEX_FAILED")
            return {"api_ok": True, "status": status}
        time.sleep(0.5)
    raise ExportError("QQ 索引刷新超时，请稍后再试。", "INDEX_TIMEOUT")


def _all_chats(con: sqlite3.Connection) -> List[ChatInfo]:
    rows = con.execute("SELECT chat_kind, chat_id, name, qq FROM chats").fetchall()
    return [
        ChatInfo(
            kind=str(row["chat_kind"] or ""),
            chat_id=str(row["chat_id"] or ""),
            name=str(row["name"] or ""),
            qq=str(row["qq"] or ""),
        )
        for row in rows
    ]


def _find_chat(con: sqlite3.Connection, name: str, include_groups: bool,
               max_candidates: int) -> ChatInfo:
    target = _norm_name(name)
    if not target:
        raise ExportError("没有识别到好友名。请说“抓取 QQ 好友某某的聊天记录”。", "FRIEND_MISSING")

    chats = [c for c in _all_chats(con) if include_groups or c.kind == "private"]
    exact = [c for c in chats if _norm_name(c.name) == target]
    if len(exact) == 1:
        return exact[0]
    contains = [c for c in chats if target in _norm_name(c.name)]
    matches = exact or contains
    if len(matches) == 1:
        return matches[0]
    if not matches:
        names = [c.name for c in chats if c.name][:max_candidates]
        raise ExportError(
            "没有找到好友“%s”。当前索引里的候选：%s" % (name, "、".join(names) or "（空）"),
            "FRIEND_NOT_FOUND",
            candidates=names,
        )
    candidates = [
        {"name": c.name, "qq": c.qq, "kind": c.kind, "chat_id": c.chat_id}
        for c in matches[:max_candidates]
    ]
    raise ExportError(
        "“%s”匹配到多个会话，请说得更具体：%s" % (
            name, "、".join("%s(%s)" % (c["name"] or c["chat_id"], c["kind"]) for c in candidates)
        ),
        "FRIEND_AMBIGUOUS",
        candidates=candidates,
    )


# ---------------------------------------------------------------------------
# 定稿格式
# ---------------------------------------------------------------------------

def _is_system_message(row: sqlite3.Row) -> bool:
    text = _clean(row["text"])
    if int(row["msg_type"] or 0) == 5 and int(row["subtype"] or 0) == 4:
        return True
    if text in {"[系统消息]", "[撤回]", "[撤回消息]"}:
        return True
    if "撤回" in text and ("消息" in text or "一条" in text):
        return True
    if "入群" in text or "加入群" in text or "群提示" in text:
        return True
    return False


def _own_body(text: str) -> str:
    m = _QUOTE_RE.match(text or "")
    return m.group(2) if m else (text or "")


def _meaningful(text: str) -> bool:
    text = re.sub(r"\[[^\]]{0,20}\]", "", text or "")
    text = re.sub(r"[\s，。！？、；：,.!?;:]+", "", text)
    return bool(text)


def _resolve_quote(raw: str, bodies: Sequence[str]) -> Tuple[Optional[int], str, str]:
    """把 `[回复: 引用] 正文` 解析成 (被引消息号, 正文, 引用原文)。

    被引内容里可能含 `[图片]` 这种带方括号的占位符，所以不能用非贪婪正则
    截到第一个 `] `；改为拿历史消息的“自身正文”逐个做前缀匹配。
    """
    prefix = "[回复: "
    if not raw.startswith(prefix):
        return None, raw, ""
    inner = raw[len(prefix):]
    best_idx: Optional[int] = None
    best_len = -1
    for idx, candidate in enumerate(bodies, 1):
        if candidate and inner.startswith(candidate + "] "):
            # 同文多条时取最近一条（>= 让后面的覆盖前面的）
            if len(candidate) >= best_len:
                best_idx = idx
                best_len = len(candidate)
    if best_idx is not None:
        return best_idx, inner[best_len + 2:], inner[:best_len]
    # 没有历史正文可匹配时，取最后一个 `] ` 作为引用/正文分界；
    # 引用里可能含多个 `[图片]`，取第一个会把正文截坏。
    pos = inner.rfind("] ")
    if pos >= 0:
        return None, inner[pos + 2:], inner[:pos]
    return None, raw, inner


def _excerpt(quoted: str, limit: int) -> str:
    text = _clean(quoted)
    text = re.sub(r"\[[^\]]{0,20}\]", "", text).strip()
    text = re.sub(r"[\u200b-\u200f\ufeff]", "", text)
    text = text.strip("，。！？、；：,.!?;: ")
    text = re.sub(r"[，。！？、；：,.!?;:\s]+$", "", text)
    # 摘录不跨句：优先取第一个短句，避免把逗号/问号带进锚点。
    text = re.split(r"[，。！？、；：,.!?;:]", text, maxsplit=1)[0].strip()
    # 摘录尽量从信息词开始；“我都不想理他”比“我都不想理”更像锚点。
    text = re.sub(r"^(我|你)(?=[都也还就又不没别是的有会能要])", "", text)
    if len(text) < 4 or text in _NO_INFO:
        return ""
    # 只取开头一小段，避免摘录本身又变成一句长文。
    return text[:max(4, min(8, int(limit or 6)))]


def build_text(rows: Sequence[sqlite3.Row], *, self_label: str = DEFAULT_SELF_LABEL,
               peer_label: str = "对方",
               strict_quotes: bool = True, excerpt_distance: int = 5,
               excerpt_chars: int = 6) -> Tuple[str, int, int, int]:
    kept = [row for row in rows if not _is_system_message(row)]
    dropped = len(rows) - len(kept)
    lines: List[str] = []
    bodies: List[str] = []
    quotes = 0
    excerpts = 0

    for idx, row in enumerate(kept, 1):
        raw = _clean(row["text"])
        role = self_label if int(row["is_out"] or 0) == 1 else peer_label
        ref, body, quoted = _resolve_quote(raw, bodies)

        if ref is None and not quoted:
            lines.append("#%d %s: %s" % (idx, role, raw or "[空消息]"))
            bodies.append(raw)
            continue

        if ref is None and not _meaningful(quoted):
            # 引用的是纯图片/表情占位符，编号没有信息量；直接输出正文，不硬造 #?。
            lines.append("#%d %s: %s" % (idx, role, body or "[空消息]"))
            bodies.append(body)
            continue

        if ref is None:
            if strict_quotes:
                raise ExportError(
                    "有引用消息指向所选日期之前或已丢弃的消息，按定稿格式无法只写编号。"
                    "请把起始日期提前，或把 strict_quotes 设为 false。",
                    "QUOTE_OUT_OF_RANGE",
                )
            anchor = _excerpt(quoted, excerpt_chars)
            lines.append("#%d %s →#?%s: %s" % (
                idx, role, ("「%s」" % anchor) if anchor else "", body or "[空消息]"))
            bodies.append(body)
            quotes += 1
            continue

        anchor = ""
        if idx - ref >= int(excerpt_distance or 5):
            snippet = _excerpt(quoted, excerpt_chars)
            if snippet:
                anchor = "「%s」" % snippet
                excerpts += 1
        lines.append("#%d %s →#%d%s: %s" % (idx, role, ref, anchor, body or "[空消息]"))
        bodies.append(body)
        quotes += 1

    return "\n".join(lines) + ("\n" if lines else ""), quotes, dropped, excerpts


# ---------------------------------------------------------------------------
# 状态与交付
# ---------------------------------------------------------------------------

def _state_path() -> Path:
    return hcq_root() / "workspace" / "plugins" / "qq_chat_export_state.json"


def _read_state() -> dict:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8") or "{}")
    except Exception:
        return {}


def _write_state(last: ChatInfo) -> None:
    path = _state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"last": {
            "name": last.name, "chat_id": last.chat_id, "kind": last.kind,
        }}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass


def _output_dir(cfg: dict) -> Path:
    raw = str(cfg.get("output_dir") or DEFAULT_OUTPUT_DIR)
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = hcq_root() / path
    path.mkdir(parents=True, exist_ok=True)
    return path


def _safe_filename(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", str(name or "")).strip(" ._")
    return (name or "QQ好友")[:60]


def _deliver_marker(path: Path) -> str:
    try:
        from plugins.core_utils import file_delivery

        rec = file_delivery.register_file(str(path), name=path.name, mime="text/plain")
        if rec:
            marker = file_delivery.marker(rec)
            # 工具结果里已经带了 [FILE:]；把本轮 pending 里的同一条移除，
            # 否则 8082 的 /api/model_chat 会在回复末尾再拼一遍，出现两个下载链接。
            try:
                file_delivery.clear_file(rec["file_id"])
            except Exception:
                pass
            return marker
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# 公开入口
# ---------------------------------------------------------------------------

def export_chat(*, request: str = "", friend: str = "", start_date: str = "",
                end_date: str = "", include_groups: bool = False,
                settings: Optional[dict] = None) -> str:
    """把一句自然语言导出请求落成文件，返回 JSON 字符串。"""
    cfg = load_config(settings)
    try:
        text = str(request or "")
        name = str(friend or "").strip() or parse_friend(text)
        flags = parse_flags(text)
        groups = bool(include_groups or flags["include_groups"])
        if groups:
            raise ExportError(
                "当前定稿格式只支持私聊（角色默认“傑 / 好友名”，明确指定时才用男方/女方）；群聊导出暂不支持。",
                "GROUP_UNSUPPORTED",
            )

        if start_date or end_date:
            start = _iso_date(start_date or end_date)
            end = _iso_date(end_date or start_date)
        else:
            start, end = parse_date_range(text)
        if end < start:
            raise ExportError("结束日期早于开始日期。", "DATE_RANGE_INVALID")

        work = _work_dir(cfg)
        ready = _ensure_ready(cfg)
        con = _connect_index(work)
        try:
            if not name:
                last = (_read_state().get("last") or {})
                name = str(last.get("name") or "").strip()
                if not name:
                    raise ExportError(
                        "要导出哪位好友？请说“抓取 QQ 好友某某的聊天记录”，"
                        "例如“抓取 QQ 好友张含韵今年 12 月 1 日到 12 月 11 日的聊天记录”。",
                        "FRIEND_MISSING",
                    )
            chat = _find_chat(con, name, groups, int(cfg.get("max_candidates") or 8))
            if chat.kind != "private":
                raise ExportError("“%s”是群聊；当前定稿格式只支持私聊。" % chat.name, "GROUP_UNSUPPORTED")

            start_ts = int(datetime.combine(start, dtime.min, tzinfo=DEFAULT_TIMEZONE).timestamp())
            end_ts = int(datetime.combine(end + timedelta(days=1), dtime.min, tzinfo=DEFAULT_TIMEZONE).timestamp())
            rows = con.execute(
                "SELECT id, msg_id, ts, sender_name, sender_qq, is_out, msg_type, subtype, "
                "seg_kinds, text FROM messages WHERE chat_kind='private' AND chat_id=? "
                "AND ts>=? AND ts<? ORDER BY ts ASC, msg_id ASC",
                (chat.chat_id, start_ts, end_ts),
            ).fetchall()
        finally:
            con.close()

        # 模型可能把“傑的称呼是男方，对方是女方”裁掉；优先把本轮原话拼进来。
        role_text = text
        try:
            _ctx_text = get_user_text()
            if _ctx_text and _ctx_text != text:
                role_text = text + "\n" + _ctx_text
        except Exception:
            pass
        self_label, peer_label, role_mode = parse_role_labels(
            role_text,
            self_name=str(cfg.get("self_label") or DEFAULT_SELF_LABEL),
            friend_name=chat.name,
        )
        body, quotes, dropped, excerpts = build_text(
            rows, self_label=self_label, peer_label=peer_label,
            strict_quotes=bool(cfg.get("strict_quotes", True)),
            excerpt_distance=int(cfg.get("excerpt_distance") or 5),
            excerpt_chars=int(cfg.get("excerpt_chars") or 6),
        )
        out_dir = _output_dir(cfg)
        filename = "%s_%s_%s.txt" % (_safe_filename(chat.name), start.isoformat(), end.isoformat())
        path = out_dir / filename
        path.write_text(body, encoding="utf-8", newline="\n")
        _write_state(chat)

        marker = _deliver_marker(path)
        result = {
            "ok": True,
            "file": str(path),
            "name": path.name,
            "friend": chat.name,
            "friend_qq": chat.qq,
            "self_label": self_label,
            "peer_label": peer_label,
            "role_mode": role_mode,
            "chat_id": chat.chat_id,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "messages": len(body.splitlines()) if body else 0,
            "quotes": quotes,
            "dropped_system": dropped,
            "excerpts": excerpts,
            "download": marker,
            "api_ok": bool(ready.get("api_ok")),
        }
        if not ready.get("api_ok"):
            result["warning"] = ready.get("warning", "")
        return json.dumps(result, ensure_ascii=False)
    except ExportError as exc:
        payload = {"ok": False, "error": str(exc), "code": exc.code}
        payload.update(exc.extra)
        return json.dumps(payload, ensure_ascii=False)
    except Exception as exc:
        return json.dumps(
            {"ok": False, "error": "导出失败：%s" % exc, "code": "UNEXPECTED"},
            ensure_ascii=False,
        )
