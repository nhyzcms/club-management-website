"""点歌公告文件：扩展名校验与正文提取。

学生始终可以下载原文件。PDF 和 DOCX 由维护任务提取短正文。
"""
from __future__ import annotations

import logging
import re
from itertools import islice
from pathlib import Path
from xml.parsers import expat
from zipfile import ZipFile

from common.transaction_locks import transaction_key_lock

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".doc"}
MAX_BYTES = 20 * 1024 * 1024
MAX_TEXT = 200_000
MAX_PDF_PAGES = 100
MAX_DOCX_XML_BYTES = 8 * 1024 * 1024
PENDING_NOTE = "公告正文正在后台提取，可以先阅读原文件。"
LEGACY_DOC_NOTE = "旧版 .doc 暂不支持提取正文，学生可下载原文件查看"
FAILED_NOTE = "公告正文提取失败，学生可下载原文件查看"
_WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_WORD_BREAKS = {
    f"{_WORD_NS}tab": "\t",
    f"{_WORD_NS}br": "\n",
    f"{_WORD_NS}cr": "\n",
    f"{_WORD_NS}p": "\n\n",
}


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


def _docx_text(file) -> str:
    parts = []
    remaining = MAX_TEXT
    in_text = False

    def append(text):
        nonlocal remaining
        if text and remaining > 0:
            fragment = text[:remaining]
            parts.append(fragment)
            remaining -= len(fragment)

    def start_element(tag, _attributes):
        nonlocal in_text
        if tag == f"{_WORD_NS}t":
            in_text = True

    def end_element(tag):
        nonlocal in_text
        if tag == f"{_WORD_NS}t":
            in_text = False
        append(_WORD_BREAKS.get(tag, ""))

    def characters(text):
        if in_text:
            append(text)

    def reject_doctype(*_args):
        raise ValueError("DOCX XML must not declare a document type")

    with ZipFile(file) as archive:
        document = archive.getinfo("word/document.xml")
        headers = []
        footers = []
        for info in archive.infolist():
            if re.fullmatch(r"word/header\d+\.xml", info.filename):
                headers.append(info)
            elif re.fullmatch(r"word/footer\d+\.xml", info.filename):
                footers.append(info)
        entries = [*headers, document, *footers]
        if sum(entry.file_size for entry in entries) > MAX_DOCX_XML_BYTES:
            raise ValueError("DOCX text entries exceed extraction budget")
        for entry in entries:
            parser = expat.ParserCreate(namespace_separator="}")
            parser.StartElementHandler = start_element
            parser.EndElementHandler = end_element
            parser.CharacterDataHandler = characters
            parser.StartDoctypeDeclHandler = reject_doctype
            with archive.open(entry) as xml:
                for chunk in iter(lambda: xml.read(64 * 1024), b""):
                    parser.Parse(chunk, False)
                    if remaining <= 0:
                        return "".join(parts)
                parser.Parse(b"", True)
    return "".join(parts)


def extract_text(uploaded_file, extension: str) -> tuple[str, str]:
    """返回 ``(正文, 提取说明)``；任何失败都降级为空正文 + 可展示说明。"""
    if extension == ".doc":
        return "", LEGACY_DOC_NOTE

    try:
        uploaded_file.seek(0)
        if extension == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(uploaded_file)
            parts = []
            remaining = MAX_TEXT
            for page in islice(reader.pages, MAX_PDF_PAGES):
                page_text = _clean_text(page.extract_text() or "")
                if not page_text:
                    continue
                parts.append(page_text[:remaining])
                remaining -= len(parts[-1]) + 1
                if remaining <= 0:
                    break
            text = "\n".join(parts)
        elif extension == ".docx":
            text = _docx_text(uploaded_file)
        else:
            return "", "不支持提取该文件格式的正文，学生可下载原文件查看"
    except Exception as exc:  # noqa: BLE001 —— 公告提取失败不能阻塞上传
        logger.info("songrequest announcement extract failed: %s (%s)", extension, exc)
        return "", FAILED_NOTE

    cleaned = _clean_text(text)
    if not cleaned:
        return "", "未提取到文字（可能是扫描件），学生可下载原文件查看"
    return cleaned, ""


def extract_next_announcement() -> bool:
    """Process one committed upload. An interrupted job remains pending for the next run."""
    from .models import SongAnnouncement

    with transaction_key_lock("songrequest-announcement-extract"):
        pending = SongAnnouncement.objects.filter(extraction_pending=True)
        announcement = pending.only("file", "original_name").order_by("id").first()
        if announcement is None:
            return False
        try:
            if announcement.file.size > MAX_BYTES:
                raise OSError("公告文件超过最大处理大小")
            with announcement.file.open("rb") as file:
                text, note = extract_text(file, file_extension(announcement.original_name))
        except OSError:
            logger.exception("无法读取点歌公告文件 announcement_id=%s", announcement.pk)
            text, note = "", FAILED_NOTE
        return bool(pending.filter(pk=announcement.pk).update(
            extracted_text=text, extract_note=note, extraction_pending=False,
        ))
