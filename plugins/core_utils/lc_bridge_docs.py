# -*- coding: utf-8 -*-
"""lc_bridge 的文本/DOCX/XLSX 提取层（2026-12-26 从 lc_bridge.py 拆出）。

纯 stdlib：不负责路径鉴权（仍由 lc_bridge._resolve_file_path 完成）。
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import List

def _read_text(real: str) -> str:
    raw = Path(real).read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _extract_docx_text(real: str) -> str:
    """stdlib 极简 DOCX 正文提取：读取 word/document.xml 的段落文本。"""
    with zipfile.ZipFile(real) as z:
        xml = z.read("word/document.xml")
    root = ET.fromstring(xml)
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    paragraphs: List[str] = []
    for para in root.findall(".//w:p", ns):
        texts = [node.text or "" for node in para.findall(".//w:t", ns)]
        text = "".join(texts).strip()
        if text:
            paragraphs.append(text)
    return "\n".join(paragraphs).strip()


def _extract_xlsx_text(real: str) -> str:
    """stdlib 极简 XLSX 提取：共享字符串 + 各 worksheet 单元格文本。"""
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    shared: List[str] = []
    with zipfile.ZipFile(real) as z:
        names = z.namelist()
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.findall(".//s:si", ns):
                shared.append("".join(n.text or "" for n in si.findall(".//s:t", ns)))
        sheets = sorted(n for n in names
                        if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
        parts: List[str] = []
        for index, sheet_name in enumerate(sheets, start=1):
            root = ET.fromstring(z.read(sheet_name))
            rows: List[str] = []
            for row in root.findall(".//s:row", ns):
                cells: List[str] = []
                for cell in row.findall(".//s:c", ns):
                    ref = cell.get("r") or ""
                    ctype = cell.get("t") or ""
                    value_node = cell.find("s:v", ns)
                    value = value_node.text if value_node is not None else ""
                    if ctype == "s" and value:
                        try:
                            value = shared[int(value)]
                        except (ValueError, IndexError):
                            pass
                    elif not value:
                        inline = cell.find(".//s:t", ns)
                        if inline is not None:
                            value = inline.text or ""
                    if value:
                        cells.append("%s=%s" % (ref, value))
                if cells:
                    rows.append(" | ".join(cells))
            if rows:
                parts.append("[Sheet%d]\n%s" % (index, "\n".join(rows)))
    return "\n\n".join(parts).strip()
