# -*- coding: utf-8 -*-
"""ai.py 的意图识别纯解析层（2026-12-26 从 ai.py 拆出）。

包含：本地工具词短路规则、意图分类器输出解析、原始输出留样。
大模型调用与三层漏斗编排（`_detect_intent` / `_llm_detect_intent`）保留在 ai.py，
避免与 `safe_api_request` 形成循环依赖。
"""
import json
import logging
import os
import re

logger = logging.getLogger(__name__)
_ROOT = os.path.dirname(os.path.abspath(__file__))

# [本地短路] 明确工具词 → 不请求大模型，直接判 tool（用户指定规则）
_STRONG_TOOL_RE = re.compile(
    r"(win_shell|win_ui_automation|interactive_browser|powershell|pwsh|终端|命令行|"
    r"remote-debugging|\bcdp\b)", re.I)
_SOFT_TOOL_RE = re.compile(
    r"(浏览器|\bchrome\b|\bedge\b|网页|\burl\b|https?://)", re.I)
_ACTION_VERB_RE = re.compile(
    r"(打开|启动|执行|运行|访问|截图|抓取|下载|登录|跳转|检查|测试|调用|连上|连接)", re.I)


# 动作词 + 界面对象（"打开计算器""点击发送按钮"）：明确的本机操作指令
_UI_OBJ_RE = re.compile(
    r"(计算器|记事本|画图|微信|qq|浏览器|网页|窗口|按钮|菜单|输入框|标签页|桌面|任务栏)",
    re.I)


def _local_rule_tool(prompt: str) -> str:
    """返回命中理由；空串表示未命中。浏览器类词必须带动作动词，避免把科普提问判成工具。"""
    p = prompt or ""
    m = _STRONG_TOOL_RE.search(p)
    if m:
        return "命中工具名「%s」" % m.group(0)
    m = _SOFT_TOOL_RE.search(p)
    if m and _ACTION_VERB_RE.search(p):
        return "命中「%s」+ 动作动词" % m.group(0)
    # [关键词兜底] 打开/点击… + 具体界面对象 → tool（用户指定规则）
    if _ACTION_VERB_RE.search(p) and _UI_OBJ_RE.search(p):
        return "动作词 + 界面对象"
    return ""


def _intent_raw_log(reply: str) -> None:
    """解析失败时把上游原始输出留样，便于事后定位（不阻塞主流程）。"""
    try:
        import os as _os
        import time as _t
        _dir = _ROOT + "/logs"
        _os.makedirs(_dir, exist_ok=True)
        with open(_os.path.join(_dir, "intent_raw.log"), "a", encoding="utf-8") as _f:
            _f.write("%s\t%s\n" % (_t.strftime("%Y-%m-%d %H:%M:%S"),
                                    (reply or "").replace("\n", "\\n")[:400]))
    except Exception:
        pass


def _parse_intent_reply(reply: str, prompt: str = "") -> dict:
    """解析意图判断模型的输出；**任何畸形输出都不再返回 0 置信度的死锁值**。

    顺序：去围栏 → json.loads → 贪婪 {.*} → 宽松修复（单引号/尾逗号）
    → "label": "tool|chat" 关键词抽取 → 裸词 tool/chat → 原始输出留样 + 低置信兜底。
    """
    if not reply:
        _intent_raw_log(reply)
        return {"label": "chat", "reason": "空回复", "confidence": 0.55}
    text = reply.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        body = "\n".join(lines[1:])
        if body.rstrip().endswith("```"):
            body = body.rstrip()[:-3]
        text = body.strip()

    obj = None
    try:
        obj = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        obj = None

    if not isinstance(obj, dict):
        import re as _re
        m = _re.search(r'\{.*\}', text, _re.DOTALL)
        if m:
            raw = m.group(0)
            for cand in (raw, raw.replace("'", '"'),
                         _re.sub(r',\s*([}\]])', r'\1', raw)):
                try:
                    obj = json.loads(cand)
                    break
                except (json.JSONDecodeError, ValueError):
                    continue

    if not isinstance(obj, dict):
        import re as _re
        m = _re.search(r'["\']?label["\']?\s*[:=]\s*["\']?\s*(tool|chat|web)', text, _re.I)
        if not m:
            m = _re.search(r'\b(tool|chat|web)\b', text, _re.I)
        if m:
            lab = m.group(1).lower()
            return {"label": "tool" if lab == "web" else lab,
                    "reason": "非 JSON，按关键词抽取", "confidence": 0.7}
        _intent_raw_log(reply)
        # [关键词兜底] 彻底解析失败也不追问：按用户原话里的动作/工具词判 tool，否则 chat
        _kw = _local_rule_tool(prompt)
        if _kw:
            return {"label": "tool", "reason": "解析失败→关键词兜底:" + _kw, "confidence": 0.75}
        return {"label": "chat", "reason": "解析失败→默认闲聊（已留样）", "confidence": 0.65}
    label = str(obj.get("label", "")).strip().lower()
    # [生态收敛] web 意图已并入 tool：旧缓存/模型输出 web → 归一化为 tool
    if label == "web":
        label = "tool"
    if label not in ("tool", "chat"):
        return {"label": "chat", "reason": f"非法 label: {label}", "confidence": 0.0}
    try:
        confidence = float(obj.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))
    reason = str(obj.get("reason", ""))[:60]
    return {"label": label, "reason": reason, "confidence": confidence}
