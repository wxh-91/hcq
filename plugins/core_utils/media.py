import os
_ROOT = os.environ.get("PROJECT_ROOT") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncio
import os
import shutil
import logging
from pathlib import Path

from aup_core import AUPError


logger = logging.getLogger(__name__)

ROBOT_ROOT = Path(_ROOT)
DOWNLOADS = ROBOT_ROOT / "downloads"


def clean_media(scope: str) -> str:
    """
    清理 mp4/mp3 文件。
    scope 可选：
        "downloads" —— 清空 downloads 目录下所有内容
        "robot"     —— 删除 /root/robot/ 下所有 .mp4 和 .mp3
        "both"      —— 两者都做
    """
    if scope not in ("downloads", "robot", "both"):
        raise AUPError(
            "INVALID_SCOPE",
            "clean_media scope 必须是 downloads / robot / both，收到：%r" % (scope,),
            suggestion="请选择 downloads、robot 或 both",
        )
    messages = []

    if scope in ("downloads", "both"):
        if DOWNLOADS.exists():
            count = 0
            for child in DOWNLOADS.iterdir():
                try:
                    if child.is_dir():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                    count += 1
                except Exception as e:
                    logger.warning(f"[media] 删除 {child} 失败: {e}")
            messages.append(f"downloads 目录已清空（{count} 项）")
        else:
            messages.append("downloads 目录不存在")

    if scope in ("robot", "both"):
        count = 0
        for pattern in ("*.mp4", "*.mp3"):
            for f in ROBOT_ROOT.glob(pattern):
                try:
                    f.unlink()
                    count += 1
                except Exception as e:
                    logger.warning(f"[media] 删除 {f} 失败: {e}")
        messages.append(f"robot 根目录已删除 mp4/mp3（{count} 个文件）")

    return "\n".join(messages)
