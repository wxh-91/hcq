# -*- coding: utf-8 -*-
"""lc_bridge 的 Bing HTML 搜索解析层（2026-12-26 从 lc_bridge.py 拆出）。

纯 stdlib：构造 Bing URL、HTTP GET、标签清理、跳转链接还原、结果解析。
`native_bing_search` / LangChain 适配与 AUP 包装仍留在 lc_bridge.py。
"""
from __future__ import annotations

import base64
import gzip
import html as html_lib
import re
import urllib.parse
import os
import urllib.request
from typing import Dict, List

_ROOT = os.environ.get("PROJECT_ROOT") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
_BING_ENDPOINT = "https://www.bing.com/search"
_MAX_QUERY_CHARS = 200
_MAX_RESULTS = 5
_MAX_PDF_BYTES = 30 * 1024 * 1024
_MAX_PDF_PAGES = 20
_MAX_FILE_CHARS = 10000
_SUPPORTED_FILE_EXTENSIONS = {
    ".py", ".sh", ".json", ".txt", ".md", ".csv", ".pdf", ".docx", ".xlsx",
}
_DEFAULT_USER_PDF_ROOT = _ROOT + "/data/users"
_DEFAULT_PUBLIC_PDF_ROOT = _ROOT + "/data/public_uploads"
_USER_ID_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
_HTTP_TIMEOUT = 8.0


class BridgeError(Exception):
    """桥接层内部错误；由 AUP 包装层收敛为 AUPError。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def _bing_url(query: str, max_results: int) -> str:
    params = {
        "q": query,
        "count": str(max(10, max_results * 2)),
        "setlang": "zh-Hans",
        "cc": "CN",
    }
    return _BING_ENDPOINT + "?" + urllib.parse.urlencode(params)


def _http_get(url: str, timeout: float = _HTTP_TIMEOUT) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _UA,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
        charset = resp.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, "replace")


def _strip_tags(value: str) -> str:
    text = re.sub(r"<[^>]+>", " ", value or "")
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _unwrap_bing_url(url: str) -> str:
    """把 Bing /ck/a 跳转链接还原为真实目标地址。"""
    if not url:
        return ""
    if url.startswith("/"):
        url = "https://www.bing.com" + url
    parsed = urllib.parse.urlparse(url)
    if parsed.netloc.endswith("bing.com") and parsed.path.startswith("/ck/a"):
        qs = urllib.parse.parse_qs(parsed.query)
        raw = (qs.get("u") or [""])[0]
        if raw.startswith("a1"):
            payload = raw[2:]
            payload += "=" * (-len(payload) % 4)
            try:
                target = base64.urlsafe_b64decode(payload).decode("utf-8", "replace")
            except Exception:
                target = ""
            if target.startswith("http"):
                return target
    return url


def parse_bing_results(html_text: str, max_results: int) -> List[Dict[str, str]]:
    """解析 Bing 结果页：标题/真实链接/摘要。仅依赖 stdlib。"""
    blocks = re.split(r'<li[^>]+class="[^"]*b_algo[^"]*"', html_text or "", flags=re.I)
    results: List[Dict[str, str]] = []
    seen = set()
    for block in blocks[1:]:
        block = re.split(r"</li>", block, maxsplit=1, flags=re.I)[0]
        m = re.search(
            r'<h2[^>]*>.*?<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
            block,
            flags=re.I | re.S,
        )
        if not m:
            continue
        href = html_lib.unescape(m.group(1)).strip()
        title = _strip_tags(m.group(2))
        url = _unwrap_bing_url(href)
        if not title or not url.startswith("http") or url in seen:
            continue
        snippet_match = re.search(
            r'<p[^>]*class="[^"]*b_lineclamp[^"]*"[^>]*>(.*?)</p>', block,
            flags=re.I | re.S,
        ) or re.search(r"<p[^>]*>(.*?)</p>", block, flags=re.I | re.S)
        snippet = _strip_tags(snippet_match.group(1)) if snippet_match else ""
        seen.add(url)
        results.append({"title": title[:300], "url": url[:1000], "snippet": snippet[:500]})
        if len(results) >= max_results:
            break
    return results
