# -*- coding: utf-8 -*-
"""本轮用户原话上下文。

模型在构造工具参数时可能把“傑的称呼是男方，对方是女方”这类附加要求裁掉；
工具层通过 contextvar 读取本轮用户原话，保证角色命名规则不依赖模型是否完整转抄。
"""
from contextvars import ContextVar

_CURRENT_USER_TEXT = ContextVar("hcq_current_user_text", default="")


def set_user_text(text: str) -> None:
    _CURRENT_USER_TEXT.set(str(text or ""))


def get_user_text() -> str:
    return _CURRENT_USER_TEXT.get()
