# -*- coding: utf-8 -*-
"""ai.py 的输出清洗、协议防火墙与执行结果守卫（2026-12-26 从 ai.py 拆出）。

职责单元：输出净化（sanitize）、非原生协议剥离（protocol firewall）、
执行结果证据守卫辅助。主对话编排保留在 ai.py；`_finalize_with_guard` 因依赖
`ai.safe_api_request` 仍留在 ai.py。
"""
import json
import logging
import re

logger = logging.getLogger(__name__)

def _sanitize_for_chat(history: list) -> list:
    """
    将对话历史中带 tool_calls 的 assistant 消息、role="tool" 的消息
    降级为纯文本，避免 chat 模型模仿工具调用格式。
    只作用于发送给模型的 messages，不改动 conversation_history 本身。
    """
    sanitized = []
    for msg in history:
        role = msg.get("role", "")
        content = msg.get("content", "") or ""

        if role == "assistant" and msg.get("tool_calls"):
            # [Output Sanitization] 只保留工具名，绝对不拼接原始 arguments JSON：
            # 原始参数是泄漏源（含转义符/URL/脚本），模型复读即泄密。
            parts = []
            for tc in msg["tool_calls"]:
                func = tc.get("function", {}) if isinstance(tc, dict) else {}
                name = func.get("name", "unknown")
                parts.append(f"（已调用工具：{name}）")
            merged = content
            if parts:
                merged = (merged + "\n" if merged else "") + "\n".join(parts)
            sanitized.append({"role": "assistant", "content": merged})
            continue

        if role == "tool":
            sanitized.append({
                "role": "user",
                "content": "[TOOL_RESULT id=%s] %s" % (msg.get("tool_call_id", ""), content)
            })
            continue

        sanitized.append(msg)
    return sanitized



# ===== [Output Sanitization] 代码级输出清洗层：物理拦截，禁止依赖 Prompt 约束 =====
_SANITIZE_FALLBACK = "系统内部处理中，请重试。"
# 能力否认话术修正（代码层，防 C 端闲聊通道误回复"无法主动发送/没有定时提醒"）
_AI_LIMITATION_PAT = re.compile(r"(?:没有|无法|不能).{0,6}(?:定时|主动).{0,4}(?:提醒|推送|发送).{0,8}(?:能力|功能)")
_FIX_LIMITATION_MSG = "主人，由于当前处于闲聊通道，请对我说“设定一个定时任务”来触发我的本地闹钟功能。"
# 泄漏特征（叙述区检测；代码块内的转义是合法内容，先剔除再检测）
_LEAK_PAT_STRONG = [
    re.compile(r"调用了\s*工具\s*\S+\s*，\s*参数\s*：\s*\{"),   # sanitize 旧格式（含参数 JSON）
    re.compile(r"tool_calls"),                                             # 结构字段名
    re.compile(r"\{\s*[\"'](script_content|cmd|url|filepath|tool_name|target)[\"']\s*:"),  # 已知参数 key 泄漏
    re.compile(r"\{\s*[\"'](function|arguments)[\"']\s*:"),          # function/arguments 结构泄漏
]
_LEAK_PAT_WEAK = [
    re.compile(r"\\n"),   # 字面反斜杠+n（即字面转义换行）
    re.compile(r"\\\""), # 字面反斜杠+引号
]

# ===== [UX Purge] 体验净化：格式违规特征（泄漏工具调用细节）→ 判定违规打回重试 =====
_UX_VIOLATION = "__UX_VIOLATION__"   # sanitize_output 命中格式违规时返回的标记（区别于占位文案）
# 1) [调用工具: xxx] / [调用工具：xxx]
_UX_TOOL_CALL_PAT = re.compile(r"\[\s*(?:调用|使用|执行|运行)\s*工具\s*[:：]\s*[\w]+\]")
# 2) （执行命令: xxx）/(执行命令: xxx)/(运行命令：xxx) 等
_UX_EXEC_PAT = re.compile(r"[（(]\s*(?:执行|运行|调用)\s*命令\s*[:：]")
# 3) shell 命令原文复述（ls -l / ls -la / rm -rf / rm -r / kill -9 / cd / cat / mkdir / chmod / sudo / mv / cp / systemctl）
_UX_SHELL_PAT = re.compile(
    r"(?:^|[\s。；；，,：:])(?:ls\s+-[laA]|rm\s+-[rf]|rm\s+-[ri]|kill\s+-9|killall\s+\w+"
    r"|cd\s+/[\w./-]+|cat\s+[\w./-]+|mkdir\s+-p\s+[\w./-]+|chmod\s+\d{3,4}\s+[\w./-]+"
    r"|sudo\s+\w+|mv\s+\S+\s+\S+|cp\s+\S+\s+\S+|systemctl\s+(?:start|stop|restart|status)\s+\w+"
    r"|rm\s+-rf)(?:\s|$|[。；])"
)
_UX_LEAK_PATS = [_UX_TOOL_CALL_PAT, _UX_EXEC_PAT, _UX_SHELL_PAT,
                re.compile(r"<\s*/?\s*(?:invoke|tool_call|parameter)\b", re.I)]


def _strip_code_blocks(text):
    """剔除 ``` 围栏代码块，代码块内的转义符是合法内容，不参与泄漏检测。"""
    return re.sub(r"```.*?```", "", text, flags=re.S)


# ===== Sanitizer V2：裸链接 / 长参数链接 / 裸 JSON（输出安全） =====
_SAN_V2_FALLBACK = "[含敏感链接或数据，已自动拦截]"
# 剔除 Markdown 链接 [文字](url)，裸链接检测不误伤 Markdown 格式
_V2_MD_LINK = re.compile(r"\[[^\]]*\]\([^)]*\)", re.S)
# 裸媒体 URL：https?:// 且含 .m3u8/.mp4/.ts 后缀（可带查询串）
_V2_RAW_MEDIA_URL = re.compile(r"https?://[^\s\"')\]]+\.(?:m3u8|mp4|ts)(?:\?[^\s\"')\]]*)?", re.I)
# 长参数链接：长度 > 100 且含大量 ?、&、= 参数特征
_V2_LONG_PARAM_URL = re.compile(r"https?://[^\s\"')\]]{100,}", re.I)
# 裸 JSON：以 {" 或 [{ 开头且含 ": 的数据块
_V2_RAW_JSON = re.compile(r'^\s*(\{\s*"|\[\s*\{\s*")[\s\S]*?":')


def _strip_md_links(text):
    """剔除 Markdown 链接 [文字](url)，供裸链接检测使用"""
    return _V2_MD_LINK.sub("", text)


# ===== [Protocol Firewall] 唯一协议：原生 Function Calling；XML/伪协议在 sanitize 之前剥离并路由 =====
_LT = chr(60)
_GT = chr(62)
_TC_O = _LT + "tool_call" + _GT
_TC_C = _LT + "/tool_call" + _GT
_XML_TC_RE = re.compile(re.escape(_TC_O) + r"[\s\S]{0,4000}?" + re.escape(_TC_C), re.I)
_XML_FN_RE = re.compile(_LT + r"function\s*=\s*([A-Za-z0-9_.\-]+)\s*" + _GT
                        + r"([\s\S]{0,4000}?)" + re.escape(_LT + "/function" + _GT), re.I)
_XML_ARGS_RE = re.compile(_LT + r"parameter\s*=\s*([A-Za-z0-9_\-]+)\s*" + _GT
                          + r"(.*?)" + re.escape(_LT + "/parameter" + _GT), re.I | re.S)
_XML_INVOKE_RE = re.compile(
    r"""<\s*invoke\s+name\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s>/]+))\s*(?:/\s*>|>(.*?)<\s*/\s*invoke\s*>)""",
    re.I | re.S)
_XML_INVOKE_PARAM_RE = re.compile(
    r"""<\s*parameter\s+name\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s>/]+))\s*>(.*?)<\s*/\s*parameter\s*>""",
    re.I | re.S)
_PSEUDO_TC_RE = re.compile(r"\[调用工具[:：][^\]\n]{1,120}\]|（执行命令[:：][^）\n]{1,300}）", re.I)


def _coerce_scalar(v):
    if isinstance(v, str):
        s = v.strip()
        if s.lower() in ("true", "false"):
            return s.lower() == "true"
        try:
            return int(s) if re.fullmatch(r"-?\d+", s) else float(s)
        except Exception:
            return v
    return v


def _strip_protocol_artifacts(text):
    """剥离非原生协议片段，返回 (clean_text, parsed_tool_calls)。解析出的调用交给原生路由执行。"""
    if not isinstance(text, str) or not text:
        return text, []
    parsed = []
    for block in _XML_TC_RE.findall(text):
        body = re.sub(_TC_O + "|" + _TC_C, "", block, flags=re.I).strip()
        try:
            obj = json.loads(body)
            name = obj.get("name") or obj.get("tool") or (obj.get("function") or {}).get("name")
            args = obj.get("arguments") or obj.get("args") or obj.get("parameters") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    args = {}
            if name:
                parsed.append({"id": "xml_%d" % len(parsed), "type": "function",
                               "function": {"name": name, "arguments": args}})
        except Exception:
            continue
    for m in _XML_FN_RE.finditer(text):
        name, body = m.group(1), m.group(2)
        args = {}
        for k, v in _XML_ARGS_RE.findall(body):
            args[k] = _coerce_scalar(v.strip())
        if not args:
            try:
                args = json.loads(body.strip())
            except Exception:
                args = {}
        if name:
            parsed.append({"id": "xml_%d" % len(parsed), "type": "function",
                           "function": {"name": name, "arguments": args}})
    for m in _XML_INVOKE_RE.finditer(text):
        name = next((g for g in m.groups()[:3] if g), "")
        body = m.group(4) or ""
        args = {}
        for pm in _XML_INVOKE_PARAM_RE.finditer(body):
            k = next((g for g in pm.groups()[:3] if g), "")
            if k:
                args[k] = _coerce_scalar(pm.group(4).strip())
        if not args and body.strip():
            try:
                _obj = json.loads(body.strip())
                if isinstance(_obj, dict):
                    args = _obj
            except Exception:
                pass
        if name:
            parsed.append({"id": "xml_%d" % len(parsed), "type": "function",
                           "function": {"name": name, "arguments": args}})
    clean = _XML_TC_RE.sub("", text)
    clean = _XML_FN_RE.sub("", clean)
    clean = _XML_INVOKE_RE.sub("", clean)
    clean = _PSEUDO_TC_RE.sub("", clean)
    return clean.strip(), parsed


def _coerce_protocol(content, tool_calls):
    """模型响应统一出口：协议片段先剥离再清洗；原生 tool_calls 优先，其次路由解析结果。"""
    clean, parsed = _strip_protocol_artifacts(content or "")
    if parsed:
        logger.warning("[Protocol Firewall] 拦截 XML/伪协议工具调用 %d 个，已转为原生路由", len(parsed))
    if tool_calls:
        return clean, tool_calls
    if parsed:
        return clean, parsed
    return clean, tool_calls


def sanitize_output(text) -> str:
    """物理清洗层：任何对外回复都先过这里。

    - 命中强特征（工具参数 JSON 复述 / tool_calls / 结构字段）→ 直接拦截
    - 命中弱特征（密集字面转义符）≥ 2 项 → 拦截
    - Sanitizer V2：裸媒体链接 / 长参数链接 / 裸 JSON → 拦截
    - 命中后返回固定占位文案，绝不把原始工具调用 JSON 泄漏给前端。
    """
    if not isinstance(text, str) or not text:
        return text
    # ===== Output Guard：原始 JSON / 工具 payload / 敏感字段 → 改写为自然语言证据（不是整段拒绝） =====
    try:
        from plugins.core_utils.reply_guard import guard_reply as _guard_reply
        _guarded = _guard_reply(text)
        if _guarded != text:
            logger.info("[sanitize_output] 命中输出净化规则，已改写为自然语言（原长 %d → 新长 %d）",
                        len(text), len(_guarded))
            text = _guarded
            if text == _SANITIZE_FALLBACK:
                return text
    except Exception as _guard_err:
        logger.warning("[sanitize_output] 输出净化层不可用，沿用旧规则: %s", _guard_err)
    probe = _strip_code_blocks(text)
    strong_hits = [p for p in _LEAK_PAT_STRONG if p.search(probe)]
    weak_count = sum(len(p.findall(probe)) for p in _LEAK_PAT_WEAK)
    if strong_hits or weak_count >= 2:
        logger.warning(
            f"[sanitize_output] 拦截疑似泄漏输出（强{len(strong_hits)} 弱{weak_count}）：{text[:150]!r}"
        )
        return _SANITIZE_FALLBACK
    # ===== [UX Purge] 格式违规检测：泄漏工具调用/命令细节 → 标记打回重试 =====
    ux_hits = [p for p in _UX_LEAK_PATS if p.search(probe)]
    if ux_hits:
        logger.warning(
            f"[sanitize_output] UX 格式违规（泄漏工具/命令细节，命中{len(ux_hits)}条）：{text[:150]!r}"
        )
        return _UX_VIOLATION
    # ===== Sanitizer V2：裸链接 / 长参数链接 / 裸 JSON =====
    no_md = _strip_md_links(probe)
    if _V2_RAW_MEDIA_URL.search(no_md):
        logger.warning(f"[sanitize_output] V2 拦截裸媒体链接：{text[:150]!r}")
        return _SAN_V2_FALLBACK
    m = _V2_LONG_PARAM_URL.search(no_md)
    if m and ("?" in m.group(0) and ("&" in m.group(0) or "=" in m.group(0))):
        logger.warning(f"[sanitize_output] V2 拦截长参数链接（{len(m.group(0))}字符）：{text[:150]!r}")
        return _SAN_V2_FALLBACK
    if _V2_RAW_JSON.search(probe):
        logger.warning(f"[sanitize_output] V2 拦截裸 JSON：{text[:150]!r}")
        return _SAN_V2_FALLBACK
    if _AI_LIMITATION_PAT.search(probe):
        return _FIX_LIMITATION_MSG
    return text

# ===== [UX Purge] 打回重试 + [Execution Guard] 真执行强校验 =====
_UX_CORRECTION_MSG = (
    "【格式纠正】你上一条回复泄漏了工具调用细节（工具名/命令原文/参数）。"
    "请只用自然语言重述已完成的事与真实结果（如“已完成删除，剩余 N 个任务”），"
    "禁止出现任何工具名、函数名、命令原文（如 ls -l、rm -rf）、[调用工具: ...]、（执行命令: ...）等字样。"
)
_EXEC_GUARD_MSG = (
    "【执行校验】你声称已完成操作，但回复中没有工具执行后的真实返回结果。"
    "请把工具执行后的真实返回结果告诉我（例如实际输出、剩余任务列表、具体数值/状态），不要只复述命令或意图。"
)
_EXEC_TOOL_NAMES = (
    "cancel_scheduled_task", "clean_media", "del_admin", "delete_line",
    "execute_shell", "aup_execute_shell", "run_bash_script",
)


def _exec_tool_used(tool_calls) -> bool:
    """本轮是否调用了删除/执行类工具（需要真实结果佐证）。"""
    if not tool_calls:
        return False
    for tc in tool_calls:
        name = ""
        try:
            name = (tc.get("function") or {}).get("name", "")
        except Exception:
            name = ""
        if name in _EXEC_TOOL_NAMES:
            return True
    return False


def _evidence_tokens(output: str):
    """从工具真实输出中提取证据 token：任务 id / 数字 / 状态词。"""
    tokens = set()
    for m in re.finditer(r"sched_[a-zA-Z0-9]{4,}", output):
        tokens.add(m.group(0))
    for m in re.finditer(r"[0-9]{1,}", output):
        tokens.add(m.group(0))
    for w in ("成功", "失败", "完成", "已删", "已取消", "已移除", "剩余", "列表", "不存在", "错误", "已执行"):
        if w in output:
            tokens.add(w)
    return tokens


def _has_real_result(reply: str, tool_results: list) -> bool:
    """最终回复是否包含工具真实返回的关键内容（而非只复述命令/意图）。"""
    if not tool_results:
        return True
    reply_l = reply.lower()
    evidences = set()
    for r in tool_results:
        output = str(r.get("output", "") or "")
        evidences |= _evidence_tokens(output)
    if not evidences:
        return True  # 工具输出无证据 token（如纯提示性输出），不强校验
    # 删除/取消类工具：要求出现"剩余列表"特征（证明确实展示了删除后的剩余任务）
    joined = " ".join(str(r.get("output", "") or "") for r in tool_results)
    if "cancel_scheduled_task" in joined or "剩余任务" in joined or "task_id" in joined:
        if not re.search(r"剩余|当前还有|还有\s*[0-9]|共\s*[0-9]+\s*个|暂无.*任务|列表", reply):
            return False
    return any(str(tok) in reply_l for tok in evidences if len(str(tok)) >= 1)
