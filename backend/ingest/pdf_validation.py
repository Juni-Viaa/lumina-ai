"""Validate document page limits before OCR and visual analysis."""
from typing import BinaryIO
from pathlib import Path

from pypdf import PdfReader

MAX_PDF_PAGES = 100


def validate_page_count(source: str | Path | BinaryIO, label: str = "PDF") -> None:
    reader = PdfReader(source)
    count = len(reader.pages)
    if count == 0:
        raise ValueError(f"{label} tidak memiliki halaman.")
    if count > MAX_PDF_PAGES:
        raise ValueError(
            f"{label} berisi {count} halaman, melebihi batas maksimal {MAX_PDF_PAGES} halaman."
        )


def validate_pdf_pages(source: str | Path | BinaryIO) -> None:
    validate_page_count(source, "PDF")
