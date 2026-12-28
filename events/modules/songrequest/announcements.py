"""点歌公告文件：扩展名校验与正文提取。

PDF 用 pypdf，Word（.docx）用 docx2txt；旧版 .doc 先保留原文件下载，不阻塞
上传。提取失败不拒绝公告——学生仍能打开原文件，管理员能看到提取说明。
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".doc"}
MAX_BYTES = 20 * 1024 * 1024
MAX_TEXT = 200_000


def file_extension(name: str) -> str:
    return Path(str(name or "")).suffix.lower()


def _clean_text(text: str) -> str:
    # PostgreSQL text 不允许 NUL（0x00）；PDF 提取偶尔会带出来，入库前剔除。
    text = str(text or "").replace("\x00", "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.strip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:MAX_TEXT]


def extract_text(uploaded_file, extension: str) -> tuple[str, str]:
    """返回 ``(正文, 提取说明)``；任何失败都降级为空正文 + 可展示说明。"""
    if extension == ".doc":
        return "", "旧版 .doc 暂不支持提取正文，学生可下载原文件查看"

    try:
        uploaded_file.seek(0)
        if extension == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(uploaded_file)
            parts = []
            remaining = MAX_TEXT
            for page in reader.pages:
                page_text = _clean_text(page.extract_text() or "")
                if not page_text:
                    continue
                parts.append(page_text[:remaining])
                remaining -= len(parts[-1]) + 1
                if remaining <= 0:
                    break
            text = "\n".join(parts)
        elif extension == ".docx":
            import docx2txt

            with tempfile.NamedTemporaryFile(delete=False, suffix=".docx") as handle:
                path = handle.name
                for chunk in uploaded_file.chunks():
                    handle.write(chunk)
            try:
                text = docx2txt.process(path)
            finally:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        else:
            return "", "不支持提取该文件格式的正文，学生可下载原文件查看"
    except Exception as exc:  # noqa: BLE001 —— 公告提取失败不能阻塞上传
        logger.info("songrequest announcement extract failed: %s (%s)", extension, exc)
        return "", f"公告正文提取失败（{type(exc).__name__}），学生可下载原文件查看"

    cleaned = _clean_text(text)
    if not cleaned:
        return "", "未提取到文字（可能是扫描件），学生可下载原文件查看"
    return cleaned, ""
