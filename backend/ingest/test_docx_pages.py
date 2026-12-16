import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from pypdf import PdfWriter
from ingest.docx_validation import validate_docx_pages
from ingest.word_pages import word_location


def _pdf_bytes(page_count: int) -> bytes:
    writer = PdfWriter()
    for _ in range(page_count):
        writer.add_blank_page(width=72, height=72)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


class _FakeResponse:
    def __init__(self, content: bytes):
        self._content = content

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size: int):
        for start in range(0, len(self._content), chunk_size):
            yield self._content[start:start + chunk_size]


class DocxPageLimitTests(unittest.TestCase):
    def test_docx_with_100_pages_is_allowed(self):
        with patch("ingest.docx_validation.requests.post",
                   return_value=_FakeResponse(_pdf_bytes(100))):
            validate_docx_pages(BytesIO(b"docx"))

    def test_docx_with_more_than_100_pages_is_rejected(self):
        with patch("ingest.docx_validation.requests.post",
                   return_value=_FakeResponse(_pdf_bytes(101))):
            with self.assertRaisesRegex(
                ValueError,
                "Dokumen DOCX berisi 101 halaman, melebihi batas maksimal 100 halaman\\.",
            ):
                validate_docx_pages(BytesIO(b"docx"))


class DocxPageReferenceTests(unittest.TestCase):
    def test_libreoffice_ignores_legacy_word_offset(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'source.docx'
            path.with_suffix('.word-images.json').write_text('{"page-31-image-2":{"page":29}}')
            with patch.dict(os.environ, {'DOCX_PAGE_REFERENCE': 'libreoffice'}):
                self.assertEqual(word_location(path, 'page-31-image-2'),
                                 {'page': 31, 'imageNumber': 2})
                self.assertEqual(word_location(path, 'page-31'),
                                 {'page': 31, 'imageNumber': None})
                self.assertEqual(word_location(path, 'section-31-image-2'), {})
            with patch.dict(os.environ, {'DOCX_PAGE_REFERENCE': 'word'}):
                self.assertEqual(word_location(path, 'page-31-image-2'), {'page': 29})
