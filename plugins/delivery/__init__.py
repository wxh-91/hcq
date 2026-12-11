# -*- coding: utf-8 -*-
"""delivery —— 本地附件交付（Plugin 12.0）。

产物只登记到本机受控目录（downloads/files），由 8083 的
GET /v1/files/{id} 出流，工具返回 [FILE:] 标记，前端/网关直接下载。
不依赖任何第三方 IM、token 或外部网络。
"""
from __future__ import annotations

import logging
import mimetypes
import os

from aup_core import AUPError, aup_tool
from plugins.core_utils import file_delivery

logger = logging.getLogger("plugins.delivery")


def _register_attachment(path: str, mime: str | None) -> tuple:
    real = os.path.expanduser(path)
    if not os.path.isfile(real):
        raise AUPError("FILE_NOT_FOUND", "文件不存在：%s" % path,
                       suggestion="请确认文件路径（绝对路径或项目内路径）")
    if os.path.getsize(real) == 0:
        raise AUPError("FILE_EMPTY", "文件为空：%s" % path,
                       suggestion="请重新生成文件后再交付")
    rec = file_delivery.register_file(real, name=os.path.basename(real), mime=mime)
    if not rec:
        raise AUPError("DELIVER_FAILED", "附件登记失败：%s" % path,
                       suggestion="请检查 downloads/files 目录权限")
    return real, rec


@aup_tool(
    name="deliver_file",
    description=(
        "[原子] 本地附件交付：把已生成的文件（CSV/XLSX/PDF/压缩包/文本等）登记为可下载附件，"
        "返回 [FILE: id=..., name=..., size=...] 标记与下载地址（8083 /v1/files/{id}）。"
        "长文本或表格请先写文件，再调用本工具，不要直接把大段内容贴进聊天框。"
    ),
    category="delivery",
    is_danger=False,
    params_schema={
        "required": ["filepath"],
        "properties": {
            "filepath": {"type": "string", "description": "本地文件绝对路径，如 /home/wxh/robot/data.csv"},
            "mime": {"type": "string", "description": "可选 MIME，默认按扩展名推断"},
        },
    },
    suggestion_hint="文件不存在、为空或登记失败时说明原因",
)
async def deliver_file(filepath: str, mime: str = None) -> str:
    real, rec = _register_attachment(filepath, mime)
    logger.info("[delivery] 文件交付 file_id=%s name=%s", rec["file_id"], rec["name"])
    return "✅ 文件已登记为可下载附件：%s\n%s" % (real, file_delivery.marker(rec))


@aup_tool(
    name="deliver_image",
    description=(
        "[原子] 本地图片交付：把已生成的图片（PNG/JPG 等）登记为可下载附件，"
        "返回 [FILE:] 标记与下载地址。绘图工具已自动登记时无需重复调用。"
    ),
    category="delivery",
    is_danger=False,
    params_schema={
        "required": ["filepath"],
        "properties": {
            "filepath": {"type": "string", "description": "本地图片绝对路径，如 /home/wxh/robot/chart.png"},
        },
    },
    suggestion_hint="文件不存在或不是图片时说明原因",
)
async def deliver_image(filepath: str) -> str:
    ext = os.path.splitext(filepath)[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
        raise AUPError("NOT_IMAGE", "不是受支持的图片格式：%s" % ext,
                       suggestion="支持 PNG/JPG/JPEG/GIF/WEBP/BMP")
    mime = mimetypes.guess_type(filepath)[0] or "image/png"
    real, rec = _register_attachment(filepath, mime)
    logger.info("[delivery] 图片交付 file_id=%s name=%s", rec["file_id"], rec["name"])
    return "✅ 图片已登记为可下载附件：%s\n%s" % (real, file_delivery.marker(rec))


# ---------------------------------------------------------------------------
# 显式注册（幂等 upsert；@aup_tool 已自动注册，此处双保险）
# ---------------------------------------------------------------------------
def _register_tools():
    try:
        from tool_center.registry_manager import register_tool
        for fn in (deliver_file, deliver_image):
            try:
                register_tool(name=fn.__name__, func=fn, category="delivery")
                logger.info("[delivery] 注册成功: %s", fn.__name__)
            except Exception as e:
                logger.warning("[delivery] 注册 %s 失败: %s", fn.__name__, type(e).__name__)
    except Exception as e:
        logger.warning("[delivery] registry 不可用: %s", type(e).__name__)


_register_tools()

