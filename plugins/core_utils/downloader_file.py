# -*- coding: utf-8 -*-
"""通用文件下载原子助手（2026-12-26 从 downloader.py 拆出）。

职责：文件名净化、Content-Type 扩展名推断、公网 URL 校验（防 SSRF）、同步下载。
`download_file` AUP 工具仍留在 downloader.py。
"""
from __future__ import annotations

import ipaddress as _ipaddress
import os
import re
import urllib.request
from urllib.parse import urlsplit as _urlsplit

_MAX_FILE_BYTES = 200 * 1024 * 1024
_DL_TIMEOUT = 120


def _safe_output_name(url: str, output_name: str) -> str:
    """文件名净化：去掉路径分隔与非法字符，只保留单层文件名。"""
    base = output_name or os.path.basename(_urlsplit(url).path) or "download"
    base = os.path.basename(base)
    base = re.sub(r"[^\w\u4e00-\u9fa5.\-]", "_", base).strip("._")
    return (base or "download")[:120]


_EXT_BY_TYPE = {
    "application/pdf": ".pdf",
    "text/html": ".html",
    "text/plain": ".txt",
    "text/csv": ".csv",
    "application/json": ".json",
    "application/zip": ".zip",
    "application/octet-stream": ".bin",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "video/mp4": ".mp4",
}


def _ext_from_content_type(content_type: str) -> str:
    """按 Content-Type 推断扩展名；推断不出返回空串（保持无扩展名）。"""
    ct = str(content_type or "").split(";")[0].strip().lower()
    return _EXT_BY_TYPE.get(ct, "")


def _guard_public_url(url: str) -> str:
    """只允许公网 http(s) 直链，阻断回环/内网/保留地址（防 SSRF）。"""
    parsed = _urlsplit(str(url or "").strip())
    if parsed.scheme not in ("http", "https"):
        return "仅支持 http/https 直链"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return "URL 缺少主机名"
    if host in ("localhost", "localhost.localdomain"):
        return "不允许访问本机回环地址"
    try:
        ip = _ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved):
        return "不允许访问内网/保留地址"
    return ""


def _download_sync(url: str, dest: str) -> dict:
    """同步下载到 dest，返回 {ok, size, content_type, error}。"""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) HCQ/1.0",
            "Accept": "*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=_DL_TIMEOUT) as resp:
        ctype = resp.headers.get("Content-Type", "")
        total = 0
        tmp = dest + ".part"
        with open(tmp, "wb") as fh:
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_FILE_BYTES:
                    fh.close()
                    os.remove(tmp)
                    return {"ok": False, "error": "文件超过 200MB 上限，已中止"}
                fh.write(chunk)
        os.replace(tmp, dest)
    return {"ok": True, "size": total, "content_type": ctype}
