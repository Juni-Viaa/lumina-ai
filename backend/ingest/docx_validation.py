"""Validate DOCX page limits using the same LibreOffice layout as the ingest pipeline."""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import BinaryIO

import requests

from .pdf_validation import MAX_PDF_PAGES, validate_page_count

DOCX_RENDER_URL = "http://docx-renderer:3000/forms/libreoffice/convert"
DOCX_RENDER_TIMEOUT = (10, 130)
DOCX_PAGE_LIMIT_MESSAGE_LABEL = "Dokumen DOCX"
MAX_DOCX_PAGES = MAX_PDF_PAGES


def render_docx_to_pdf(source: BinaryIO, destination: Path) -> None:
    with requests.post(
        DOCX_RENDER_URL,
        files={"files": ("source.docx", source)},
        timeout=DOCX_RENDER_TIMEOUT,
        stream=True,
    ) as response:
        response.raise_for_status()
        with destination.open("wb") as output:
            for block in response.iter_content(65536):
                output.write(block)


def validate_docx_pages(source: BinaryIO) -> None:
    with tempfile.TemporaryDirectory(prefix="lumina-docx-validate-") as folder:
        rendered = Path(folder) / "layout.pdf"
        render_docx_to_pdf(source, rendered)
        validate_page_count(rendered, DOCX_PAGE_LIMIT_MESSAGE_LABEL)
