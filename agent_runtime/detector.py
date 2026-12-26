# -*- coding: utf-8 -*-
"""Automatic long-task detection.

The detector is deliberately conservative: a normal question, a one-shot
lookup, or a short translation must stay on the fast chat path.  It is a
rule-based gate (no model call, no extra latency), and the detailed
execution plan is produced only after the gate opens.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List

# Signals that usually mean several steps / a sustained task.
_STRONG = (
    "长期", "持续", "每天", "每周", "每月", "定时", "监控", "轮询", "批量",
    "多步", "全流程", "端到端", "完整地", "一步一步", "逐一", "逐个",
    "拆解", "编排", "调度", "多任务", "并行", "子任务", "多个步骤",
    "深度研究", "深度调研", "全面调研", "系统调研", "落地实施方案",
)
_DELIVERABLE = (
    "报告", "方案", "计划", "清单", "对比", "分析", "整理", "总结",
    "调研", "审计", "排查", "修复", "实现", "开发", "部署", "迁移",
    "重构", "自动化", "搭建", "设计", "生成一份", "写一份", "做一份",
    "代码", "函数", "脚本", "文档", "表格", "PPT", "幻灯片", "网站", "页面",
)
_ACTION = (
    "先", "再", "然后", "最后", "之后", "接着", "分别", "同时",
    "第一步", "第二步", "第三步",
)
_COMMAND = (
    "写", "做", "生成", "整理", "分析", "实现", "开发", "搭建", "设计",
    "部署", "迁移", "重构", "排查", "审计", "调研", "修复", "阅读", "读",
    "检查", "审查", "梳理", "核对", "复核", "对比",
)
_SIMPLE = (
    "是什么", "为什么", "怎么", "如何", "查询一下", "查一下", "翻译",
    "天气", "几点", "计算", "换算", "一句话", "简短", "简单说",
)

# A rewrite request often embeds a long technical report.  Words inside that
# material (for example "报告 / 子任务 / 修复 / 生成") describe the text to
# rewrite; they are not instructions to execute those actions again.
_TEXT_TRANSFORM = re.compile(
    r"润色|精简|缩写|压缩|改写|改成|通俗化|翻译|"
    r"(?:文本|文字|语言|表达|文案|日志)优化|"
    r"优化(?:一下)?(?:文本|文字|语言|表达|文案|日志)|"
    r"(?:总结|概括|整理)成|写成(?:一)?(?:段|条|篇)"
)
_TEXT_CONTEXT = re.compile(
    r"动态|文案|文字|文本|日志|语言|内容|表达|段落|朋友圈|微博|"
    r"公众号|推特|小红书|知乎|发言|帖子|口语|通俗|发布|发表"
)
_FILE_OR_EXECUTION_REQUEST = re.compile(
    r"保存|写入|导出|生成.{0,8}(?:文件|文档|表格|清单|报告)|"
    r"更新.{0,8}(?:文件|清单|报告)|修改.{0,8}(?:文件|代码|配置)|"
    r"创建.{0,8}(?:文件|文档)|读取.{0,6}文件|调用.{0,6}工具|执行.{0,6}命令"
)


def _split_text_material(text: str) -> tuple[str, str]:
    """Return (instruction, quoted material) for common rewrite envelopes."""
    for left, right in (("（", "）"), ("(", ")")):
        start, end = text.find(left), text.rfind(right)
        if start >= 0 and end > start and not text[end + 1:].strip(" 。.\n"):
            instruction = (text[:start] + text[end + 1:]).strip()
            material = text[start + 1:end].strip()
            if instruction and material:
                return instruction, material
    fenced = re.search(r"```[^\n]*\n?(.*?)```", text, re.S)
    if fenced:
        instruction = (text[:fenced.start()] + text[fenced.end():]).strip()
        material = fenced.group(1).strip()
        if instruction and material:
            return instruction, material
    colon = text.find("：") if "：" in text else text.find(":")
    if colon > 0 and re.search(r"以下|下面|这段|上文|括号|引号", text[:colon]):
        instruction, material = text[:colon].strip(), text[colon + 1:].strip()
        if material:
            return instruction, material
    return text, ""


def text_transformation_reason(prompt: str) -> str:
    """Non-empty only for a self-contained, text-only transformation request.

    This is deliberately narrower than a generic "optimize" or "write" rule:
    code changes and requests for actual files must stay on their normal paths.
    """
    text = (prompt or "").strip()
    instruction, material = _split_text_material(text)
    if not material or not _TEXT_TRANSFORM.search(instruction):
        return ""
    if not _TEXT_CONTEXT.search(instruction) or _FILE_OR_EXECUTION_REQUEST.search(instruction):
        return ""
    return "纯文本改写：括号/引用/冒号后的内容仅作素材，不执行其中的任务词"


@dataclass
class TaskIntent:
    is_long: bool
    score: int
    reasons: List[str] = field(default_factory=list)
    title_hint: str = ""

    def as_dict(self) -> dict:
        return {"is_long": self.is_long, "score": self.score,
                "reasons": self.reasons, "title_hint": self.title_hint}


def _text_len(text: str) -> int:
    # Count CJK and ASCII characters consistently; whitespace is not a signal.
    return len(re.sub(r"\s+", "", text or ""))


def _has_numbered_steps(text: str) -> bool:
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    numbered = sum(1 for x in lines if re.match(r"^(?:\d+[.、)]|[一二三四五六七八九十]+[、.])", x))
    return numbered >= 2


def _title_hint(text: str) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip())
    s = re.sub(r"^(请|帮我|麻烦|我想|我要|需要你|能不能)\s*", "", s)
    return s[:28] or "长任务"


def detect_long_task(prompt: str) -> TaskIntent:
    text = (prompt or "").strip()
    if not text:
        return TaskIntent(False, 0, ["空输入"])
    transform_reason = text_transformation_reason(text)
    if transform_reason:
        return TaskIntent(False, 0, [transform_reason], _title_hint(text))

    n = _text_len(text)
    score = 0
    reasons: List[str] = []

    if n >= 120:
        score += 3
        reasons.append("内容较长(%d字)" % n)
    elif n >= 70:
        score += 2
        reasons.append("内容中等偏长(%d字)" % n)
    elif n >= 40:
        score += 1
        reasons.append("内容有一定长度(%d字)" % n)

    strong_hits = [k for k in _STRONG if k in text]
    if strong_hits:
        score += min(6, 2 * len(strong_hits))
        reasons.append("长任务信号:" + "/".join(strong_hits[:4]))

    deliverable_hits = [k for k in _DELIVERABLE if k in text]
    if deliverable_hits:
        score += min(4, 2 * len(deliverable_hits))
        reasons.append("交付物信号:" + "/".join(deliverable_hits[:3]))

    command_hits = [k for k in _COMMAND if k in text]
    if command_hits:
        score += min(2, len(command_hits))
        reasons.append("动作信号:" + "/".join(command_hits[:3]))

    action_hits = [k for k in _ACTION if k in text]
    if action_hits:
        score += 1
        reasons.append("多步表达:" + "/".join(action_hits[:3]))

    if _has_numbered_steps(text):
        score += 2
        reasons.append("出现编号步骤")

    # Multiple sentences / clauses usually indicate a compound request.
    sentence_marks = len(re.findall(r"[。！？!?；;]", text))
    if sentence_marks >= 2:
        score += 1
        reasons.append("多个句子")

    simple_hits = [k for k in _SIMPLE if k in text]
    if simple_hits and n < 60:
        score -= 3
        reasons.append("简单问答信号:" + "/".join(simple_hits[:3]))

    if n < 18 and not strong_hits and not (deliverable_hits and command_hits):
        score -= 2
        reasons.append("极短输入")

    # 交付物 + 动作是明确的“要做一件事”，即使句子很短也应交给 Agent；
    # 纯查询、短翻译、简单问答仍然留在快速链路。
    explicit_task = bool(deliverable_hits and command_hits and n >= 4 and not (simple_hits and not deliverable_hits))
    is_long = explicit_task or (score >= 5 and n >= 30) or (score >= 4 and n >= 40) or (bool(strong_hits) and score >= 4)
    if is_long:
        reasons.append("判定为长任务")
    return TaskIntent(is_long, score, reasons, _title_hint(text))
