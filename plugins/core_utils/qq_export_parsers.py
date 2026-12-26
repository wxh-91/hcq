# -*- coding: utf-8 -*-
"""QQ 聊天记录导出的自然语言解析层（2026-12-26 从 qq_chat_export.py 拆出）。

职责：日期 token/相对日期范围解析、好友名与角色称呼解析、基础错误/数据类。
不触碰网络、SQLite 或文件系统；公开入口仍由 qq_chat_export 原样 re-export。
"""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_SELF_LABEL = "傑"
DEFAULT_TIMEZONE = timezone(timedelta(hours=8))

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


class ExportError(Exception):
    """可预期的导出错误；code 供上层工具返回结构化提示。"""

    def __init__(self, message: str, code: str = "EXPORT_FAILED", **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.extra = extra


@dataclass
class ChatInfo:
    kind: str
    chat_id: str
    name: str
    qq: str = ""


@dataclass
class DateToken:
    start: int
    end: int
    year: Optional[int]
    month: Optional[int]
    day: int
    day_only: bool = False


def _clean(text: Any) -> str:
    text = "" if text is None else str(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
    text = re.sub(r"[ \t\u3000]+", " ", text)
    return text.strip()


def _norm_name(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).casefold()


# ---------------------------------------------------------------------------
# 日期解析
# ---------------------------------------------------------------------------

def _cn_to_int(raw: str) -> int:
    raw = raw.strip()
    if raw.isdigit():
        return int(raw)
    if raw in _CN_DIGITS:
        return _CN_DIGITS[raw]
    if "十" in raw:
        left, right = raw.split("十", 1)
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    total = 0
    for ch in raw:
        if ch not in _CN_DIGITS:
            raise ValueError("无法识别中文数字：%s" % raw)
        total = total * 10 + _CN_DIGITS[ch]
    return total


def _normalize_dates_text(text: str) -> str:
    text = text.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    text = text.replace("－", "-").replace("—", "-").replace("–", "-")
    text = text.replace("～", "~").replace("至", "到")

    def repl(match: re.Match) -> str:
        try:
            return str(_cn_to_int(match.group(1)))
        except Exception:
            return match.group(0)

    return re.sub(r"([零〇一二两三四五六七八九十]+)(?=\s*(?:月|日|号|天|周))", repl, text)


def _date_tokens(text: str) -> List[DateToken]:
    patterns = [
        re.compile(r"(?P<y>20\d{2})\s*[年./-]\s*(?P<m>\d{1,2})\s*[月./-]\s*(?P<d>\d{1,2})\s*[日号]?"),
        re.compile(r"(?P<m>\d{1,2})\s*月\s*(?P<d>\d{1,2})\s*[日号]?"),
        re.compile(r"(?P<m>\d{1,2})\s*[/.]\s*(?P<d>\d{1,2})"),
        re.compile(r"(?P<d>\d{1,2})\s*[日号]"),
    ]
    found: List[DateToken] = []
    spans: List[Tuple[int, int]] = []

    def overlaps(a: int, b: int) -> bool:
        return any(a < y and b > x for x, y in spans)

    for idx, pattern in enumerate(patterns):
        for m in pattern.finditer(text):
            a, b = m.span()
            if overlaps(a, b):
                continue
            if idx == 0:
                tok = DateToken(a, b, int(m.group("y")), int(m.group("m")), int(m.group("d")))
            elif idx in (1, 2):
                tok = DateToken(a, b, None, int(m.group("m")), int(m.group("d")))
            else:
                tok = DateToken(a, b, None, None, int(m.group("d")), day_only=True)
            found.append(tok)
            spans.append((a, b))
    return sorted(found, key=lambda t: t.start)


def _year_from_context(text: str, pos: int) -> int:
    prefix = text[max(0, pos - 16):pos]
    m = re.search(r"(20\d{2})\s*年", prefix)
    if m:
        return int(m.group(1))
    if "去年" in prefix:
        return datetime.now(DEFAULT_TIMEZONE).year - 1
    if "前年" in prefix:
        return datetime.now(DEFAULT_TIMEZONE).year - 2
    if "明年" in prefix:
        return datetime.now(DEFAULT_TIMEZONE).year + 1
    return datetime.now(DEFAULT_TIMEZONE).year


def _month_from_context(text: str, pos: int, prev: Optional[DateToken]) -> Tuple[int, int]:
    prefix = text[max(0, pos - 20):pos]
    now = datetime.now(DEFAULT_TIMEZONE)
    if "上个月" in prefix or "上月" in prefix:
        first = (now.replace(day=1) - timedelta(days=1)).replace(day=1)
        return first.year, first.month
    if "本月" in prefix or "这个月" in prefix:
        return now.year, now.month
    m = re.search(r"(\d{1,2})\s*月", prefix)
    if m:
        month = int(m.group(1))
        year = _year_from_context(text, pos)
        if 1 <= month <= 12:
            return year, month
    if prev is not None:
        return _resolve_token(text, prev).year, _resolve_token(text, prev).month
    return now.year, now.month


def _resolve_token(text: str, tok: DateToken, prev: Optional[DateToken] = None) -> date:
    if tok.day_only:
        year, month = _month_from_context(text, tok.start, prev)
        day = tok.day
    else:
        year = tok.year or _year_from_context(text, tok.start)
        month = tok.month or 1
        day = tok.day
    try:
        return date(year, month, day)
    except ValueError as exc:
        raise ExportError("日期无效：%04d-%02d-%02d" % (year, month, day), "DATE_INVALID") from exc


def _add_months(value: date, months: int) -> date:
    month = value.month - 1 + months
    year = value.year + month // 12
    month = month % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def parse_date_range(text: str) -> Tuple[date, date]:
    text = _normalize_dates_text(text or "")
    now = datetime.now(DEFAULT_TIMEZONE)
    today = now.date()

    tokens = _date_tokens(text)
    if len(tokens) >= 2:
        start = _resolve_token(text, tokens[0])
        end = _resolve_token(text, tokens[1], prev=tokens[0])
        if end < start and tokens[1].year is None:
            try:
                end = end.replace(year=end.year + 1)
            except ValueError:
                pass
        return start, end

    if len(tokens) == 1:
        start = _resolve_token(text, tokens[0])
        tail = text[tokens[0].end:]
        m = re.search(r"(?:到|~|-)\s*(\d{1,2})\s*[日号]?", tail)
        if m:
            day = int(m.group(1))
            try:
                end = date(start.year, start.month, day)
            except ValueError:
                end = start
            if end < start:
                end = _add_months(start, 1)
            return start, end
        return start, start

    # 相对日期优先于“今年/本月”这类整段范围
    m = re.search(r"(今天|今日)", text)
    if m:
        return today, today
    m = re.search(r"(昨天|昨日)", text)
    if m:
        d = today - timedelta(days=1)
        return d, d
    m = re.search(r"大前天", text)
    if m:
        d = today - timedelta(days=3)
        return d, d
    m = re.search(r"前天", text)
    if m:
        d = today - timedelta(days=2)
        return d, d
    m = re.search(r"最近\s*(\d+)\s*天", text)
    if m:
        n = max(1, int(m.group(1)))
        return today - timedelta(days=n - 1), today
    m = re.search(r"最近\s*(半|一|1|\d+)\s*周", text)
    if m:
        raw = m.group(1)
        n = 0.5 if raw == "半" else int(raw) if raw.isdigit() else _cn_to_int(raw)
        days = max(1, int(round(7 * n)))
        return today - timedelta(days=days - 1), today
    m = re.search(r"最近\s*(一|1|半)\s*个?月", text)
    if m:
        days = 15 if m.group(1) == "半" else 30
        return today - timedelta(days=days - 1), today
    m = re.search(r"(本周|这周)", text)
    if m:
        start = today - timedelta(days=today.weekday())
        return start, start + timedelta(days=6)
    m = re.search(r"上周", text)
    if m:
        start = today - timedelta(days=today.weekday() + 7)
        return start, start + timedelta(days=6)
    m = re.search(r"(本月|这个月)", text)
    if m:
        start = today.replace(day=1)
        return start, date(start.year, start.month, calendar.monthrange(start.year, start.month)[1])
    m = re.search(r"(上个月|上月)", text)
    if m:
        start = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
        return start, date(start.year, start.month, calendar.monthrange(start.year, start.month)[1])
    m = re.search(r"(今年|去年|前年|明年)", text)
    if m:
        year = _year_from_context(text, m.end())
        return date(year, 1, 1), date(year, 12, 31)
    m = re.search(r"(\d{1,2})\s*月(?!\s*\d)", text)
    if m:
        month = int(m.group(1))
        year = today.year
        if 1 <= month <= 12:
            return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])

    raise ExportError(
        "没有识别到时间范围。请说清楚要哪一段，例如“今年12月1日到12月11日”或“2026年12月10日”。",
        "DATE_MISSING",
    )


def _iso_date(value: str) -> date:
    value = _normalize_dates_text(str(value or "").strip())
    m = re.search(r"(20\d{2})\D+(\d{1,2})\D+(\d{1,2})", value)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r"(\d{1,2})\D+(\d{1,2})", value)
    if m:
        now = datetime.now(DEFAULT_TIMEZONE)
        return date(now.year, int(m.group(1)), int(m.group(2)))
    raise ExportError("日期格式无法识别：%s" % value, "DATE_INVALID")


# ---------------------------------------------------------------------------
# 好友名 / 意图解析
# ---------------------------------------------------------------------------

def parse_friend(text: str) -> str:
    """从自然语言里提取好友名；不要求引号。"""
    raw = str(text or "").strip()
    m = re.search(r"(?:QQ)?好友\s*[“\"'「]?", raw)
    rest = raw[m.end():] if m else raw
    cut = re.search(
        r"(?:今年|去年|前年|明年|上个月|上月|本月|这个月|20\d{2}\s*[年./-]|"
        r"\d{1,2}\s*月|\d{1,2}\s*[/.]\s*\d{1,2}|"
        r"今天|今日|昨天|昨日|前天|最近|从|的?(?:聊天记录|聊天|记录|消息)|"
        r"所有|全部)",
        rest,
    )
    if cut:
        rest = rest[:cut.start()]
    rest = rest.strip(" \t\r\n“”\"'「」《》<>，,。；;：:")
    rest = re.sub(r"^(?:我要|帮我|请|麻烦|抓取|导出|提取|拉取|下载|获取|QQ|好友)+", "", rest).strip()
    rest = re.sub(r"^(?:和|跟|与|给)+", "", rest).strip()
    rest = re.sub(r"的$", "", rest).strip()
    if not rest or rest in {"所有", "全部", "聊天记录", "记录", "消息"}:
        return ""
    return rest[:40]


def parse_flags(text: str) -> Dict[str, bool]:
    text = str(text or "")
    groups = bool(re.search(r"群聊|群记录|群里|所有群|包括群", text)) and not re.search(
        r"不要群|不含群|只私聊|仅私聊|私聊即可", text
    )
    return {"include_groups": groups}


def _role_label(value: Any, fallback: str) -> str:
    label = _clean(value) or fallback
    label = re.sub(r"[：:\t\r\n]+", " ", label).strip()
    return label[:40] or fallback


def parse_role_labels(text: str, *, self_name: str, friend_name: str) -> Tuple[str, str, str]:
    """默认“傑 / 好友名”；只有明确指定角色称呼时才切到“男方 / 女方”。"""
    raw = str(text or "")
    has_pair = "男方" in raw and "女方" in raw
    # 必须出现“谁 + 称呼/标注/角色 + 男方或女方”这种明确的角色指派，
    # 避免“不喜欢男方女方这种说法”之类的句子误触发。
    assigned = bool(re.search(
        r"(?:我|本人|自己|傑|对方|好友|她|他)[^。！？\n]{0,12}"
        r"(?:的)?(?:称呼|角色|代号|标注|标成|写成|改成|称为|叫法)"
        r"[^。！？\n]{0,12}(?:男方|女方)",
        raw,
    ))
    # 也支持“我是男方，对方是女方”这种直述。
    direct_pair = bool(re.search(
        r"(?:我|本人|自己|傑)[^。！？\n]{0,12}男方[^。！？\n]{0,40}"
        r"(?:对方|好友|她|他)[^。！？\n]{0,12}女方"
        r"|(?:对方|好友|她|他)[^。！？\n]{0,12}女方[^。！？\n]{0,40}"
        r"(?:我|本人|自己|傑)[^。！？\n]{0,12}男方",
        raw,
    ))
    if has_pair and (assigned or direct_pair):
        return "男方", "女方", "gender"
    return (_role_label(self_name, DEFAULT_SELF_LABEL),
            _role_label(friend_name, "对方"), "names")


# ---------------------------------------------------------------------------
# QQ 插件接口 / 索引
# ---------------------------------------------------------------------------
