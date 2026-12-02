import os
import shutil
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from langchain_core.documents import Document as LCDocument

from core.models import Answer, Chunk, Document as DocumentModel, History, IngestLog, Query
from ingest import config
from ingest.retrieval import (
    RagPipelineError,
    _format_context,
    _rrf_fusion,
    _save_answer,
    _similarity_search,
    _sparse_search,
    check_groundedness,
    run_rag_query,
    stream_rag_query,
)
from ingest.reranker import get_reranker, rerank_chunks
from ingest.services import (
    _chunk_documents,
    _copy_to_documents,
    _embed_and_persist,
    _load_document,
    _load_docx_hybrid,
    _load_pdf_hybrid,
    _log_ingest,
    _mark_failed,
    _mark_indexed,
    _preprocess_documents,
    get_embeddings,
    run_ingest_pipeline,
)
from ingest.tasks import run_ingest_pipeline_task

from .helpers import MEDIA_TEST_ROOT, SAMPLE_1PAGE_PDF_BYTES, get_mock_1024d_embedding

User = get_user_model()

# ─────────────────────────────────────────────────────────────────────────────
# 1. Unit Tests for Ingest Pipeline Services
# ─────────────────────────────────────────────────────────────────────────────

class IngestServicesUnitTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="researcher@example.com",
            username="researcher",
            password="password123",
            role=User.Role.ADMIN,
        )
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)

    def test_log_ingest_success_and_error_handling(self):
        doc = DocumentModel.objects.create(
            user=self.user,
            document_name="doc.pdf",
            path_file="/tmp/doc.pdf",
            file_type="pdf",
            size=1024,
        )
        _log_ingest(
            document_id=doc.id,
            step="load",
            message="Document loaded",
            session_id="12345678-1234-5678-1234-567812345678",
            status="success",
            metadata={"pages": 1},
        )
        log = IngestLog.objects.get(document=doc, step="load")
        self.assertEqual(log.status, "success")
        self.assertEqual(log.message, "Document loaded")
        self.assertEqual(log.metadata, {"pages": 1})

        # Test safe exception handling in _log_ingest
        with patch("core.models.IngestLog.objects.create", side_effect=Exception("DB connection error")):
            # Should not raise exception
            _log_ingest(document_id=doc.id, step="fail_test", message="error test")

    def test_mark_failed_and_mark_indexed(self):
        doc = DocumentModel.objects.create(
            user=self.user,
            document_name="fail_doc.pdf",
            path_file="/tmp/fail_doc.pdf",
            file_type="pdf",
            size=1024,
            status=DocumentModel.Status.PROCESSING,
        )
        session_id = "12345678-1234-5678-1234-567812345678"
        _mark_failed(doc.id, session_id, "Some pipeline error occurred")
        doc.refresh_from_db()
        self.assertEqual(doc.status, DocumentModel.Status.FAILED)
        self.assertTrue(IngestLog.objects.filter(document=doc, step="error", status="failed").exists())

        # Test _mark_failed with document_id=None
        _mark_failed(None, session_id, "No doc error")

        # Test _mark_indexed
        _mark_indexed(doc.id, session_id)
        doc.refresh_from_db()
        self.assertEqual(doc.status, DocumentModel.Status.INDEXED)
        self.assertTrue(IngestLog.objects.filter(document=doc, step="complete", status="success").exists())

    @patch("ingest.services._load_document", side_effect=SoftTimeLimitExceeded("soft limit reached"))
    def test_soft_time_limit_marks_failed_before_hard_kill(self, _load_mock):
        pdf_path = Path(self.temp_dir) / "soft_limit.pdf"
        pdf_path.write_bytes(SAMPLE_1PAGE_PDF_BYTES)
        doc = DocumentModel.objects.create(
            user=self.user,
            document_name="soft_limit.pdf",
            path_file=str(pdf_path),
            file_type="pdf",
            size=1024,
            status=DocumentModel.Status.PROCESSING,
        )

        with self.assertRaises(SoftTimeLimitExceeded):
            run_ingest_pipeline(
                file_path=pdf_path,
                original_filename="soft_limit.pdf",
                document_id=doc.id,
                user_id=self.user.id,
                session_id="12345678-1234-5678-1234-567812345678",
            )

        doc.refresh_from_db()
        self.assertEqual(doc.status, DocumentModel.Status.FAILED)
        error_log = IngestLog.objects.get(document=doc, step="error")
        self.assertIn("batas waktu", error_log.error_message)

    @patch("ingest.services.config.OCR_ENABLED", True)
    @patch("ingest.services.config.OCR_PDF_MAX_PAGES", 2)
    @patch("ingest.services._pdf_pages_requiring_ocr", return_value=[0, 1, 2])
    @patch("ingest.ocr_service.ocr_pdf_pages")
    @patch("ingest.services.PyPDFLoader")
    def test_pdf_ocr_page_limit_is_logged(self, loader_mock, ocr_mock, _pages_mock):
        loader_mock.return_value.load.return_value = [
            LCDocument(page_content="Teks digital halaman", metadata={"page": index})
            for index in range(3)
        ]
        ocr_mock.return_value = [{
            "page_num": 1,
            "text": "Teks hasil OCR",
            "confidence": 0.9,
            "visual_analysis": None,
            "visual_regions": [],
        }]
        doc = DocumentModel.objects.create(
            user=self.user,
            document_name="limit.pdf",
            path_file="/tmp/limit.pdf",
            file_type="pdf",
            size=1024,
        )

        _load_pdf_hybrid(
            Path("limit.pdf"),
            doc.id,
            "12345678-1234-5678-1234-567812345678",
        )

        self.assertEqual(len(ocr_mock.call_args.args[1]), 2)
        limit_log = IngestLog.objects.get(document=doc, step="ocr_limit")
        self.assertIn("OCR dibatasi 2 halaman", limit_log.message)

    @patch("ingest.services.config.OCR_ENABLED", False)
    @patch("ingest.ocr_service.ocr_pdf_pages")
    @patch("ingest.services._pdf_pages_requiring_ocr")
    @patch("ingest.services.PyPDFLoader")
    def test_pdf_ocr_skipped_when_disabled(self, loader_mock, pages_mock, ocr_mock):
        loader_mock.return_value.load.return_value = [
            LCDocument(page_content="Teks digital halaman", metadata={"page": 0})
        ]
        doc = DocumentModel.objects.create(
            user=self.user,
            document_name="skip.pdf",
            path_file="/tmp/skip.pdf",
            file_type="pdf",
            size=1024,
        )

        docs = _load_pdf_hybrid(Path("skip.pdf"), doc.id, None)

        pages_mock.assert_not_called()
        ocr_mock.assert_not_called()
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0].page_content, "Teks digital halaman")
        skip_log = IngestLog.objects.get(document=doc, step="ocr_skipped")
        self.assertIn("OCR dinonaktifkan", skip_log.message)

    @patch("ingest.services.config.OCR_ENABLED", False)
    @patch("ingest.ocr_service.ocr_document")
    def test_image_ocr_skipped_when_disabled(self, ocr_mock):
        image_path = Path(self.temp_dir) / "sample.png"
        image_path.write_bytes(b"\x89PNG\r\n\x1a\n fake png")
        doc = DocumentModel.objects.create(
            user=self.user,
            document_name="sample.png",
            path_file=str(image_path),
            file_type="png",
            size=128,
        )

        docs = _load_document(image_path, doc.id, None)

        ocr_mock.assert_not_called()
        self.assertEqual(docs, [])
        skip_log = IngestLog.objects.get(document=doc, step="ocr_skipped")
        self.assertIn("file gambar dilewati", skip_log.message)

    @patch("ingest.services.config.OCR_ENABLED", False)
    @patch("ingest.services._ocr_docx_images")
    @patch("ingest.services._select_docx_vision_relationships")
    def test_docx_ocr_skipped_when_disabled(self, select_mock, ocr_mock):
        from docx import Document as WordDocument

        docx_path = Path(self.temp_dir) / "skip.docx"
        word_document = WordDocument()
        word_document.add_paragraph("Teks paragraf DOCX pengujian Lumina.")
        word_document.save(docx_path)
        doc = DocumentModel.objects.create(
            user=self.user,
            document_name="skip.docx",
            path_file=str(docx_path),
            file_type="docx",
            size=1024,
        )

        docs = _load_docx_hybrid(docx_path, doc.id, None)

        select_mock.assert_not_called()
        ocr_mock.assert_not_called()
        self.assertEqual(len(docs), 1)
        self.assertIn("Teks paragraf", docs[0].page_content)
        self.assertEqual(docs[0].metadata["source_type"], "document_text")

    def test_copy_to_documents(self):
        test_file = Path(self.temp_dir) / "source.pdf"
        test_file.write_bytes(b"%PDF-1.4 sample content")

        with patch.object(config, "DOCUMENTS_DIR", Path(self.temp_dir) / "docs"):
            (Path(self.temp_dir) / "docs").mkdir(parents=True, exist_ok=True)
            copied = _copy_to_documents(test_file, "source.pdf", document_id=None, session_id=None)
            self.assertTrue(copied.exists())
            # Filename should be hash_prefix + uuid + suffix (UUID-based, not original name)
            self.assertRegex(copied.name, r"^[0-9a-f]{16}_[0-9a-f]{32}\.pdf$")

            # Copying same file when already at destination returns same path
            copied_again = _copy_to_documents(copied, "source.pdf", document_id=None, session_id=None)
            self.assertEqual(copied, copied_again)

            # Copying a different file with identical content should be deduplicated
            test_file2 = Path(self.temp_dir) / "source2.pdf"
            test_file2.write_bytes(b"%PDF-1.4 sample content")
            copied_duplicate = _copy_to_documents(test_file2, "source2.pdf", document_id=None, session_id=None)
            self.assertEqual(copied, copied_duplicate)

    def test_load_document_pdf(self):
        pdf_path = Path(self.temp_dir) / "test_1page.pdf"
        pdf_path.write_bytes(SAMPLE_1PAGE_PDF_BYTES)

        docs = _load_document(pdf_path, document_id=None, session_id=None)
        self.assertEqual(len(docs), 1)
        self.assertIn("Lumina ingest pipeline", docs[0].page_content)
        self.assertEqual(docs[0].metadata["source_file"], "test_1page.pdf")

    def test_load_document_docx(self):
        docx_path = Path(self.temp_dir) / "test.docx"
        docx_path.write_bytes(b"PK\x03\x04 dummy docx content")

        with patch("ingest.services._load_docx_hybrid") as mock_loader:
            mock_loader.return_value = [
                LCDocument(page_content="Isi dari file Word docx pengujian Lumina.", metadata={"source_file": "test.docx"})
            ]

            docs = _load_document(docx_path, document_id=None, session_id=None)
            self.assertEqual(len(docs), 1)
            self.assertEqual(docs[0].metadata["source_file"], "test.docx")

    def test_load_document_txt_utf8_and_latin1_fallback(self):
        # UTF-8 txt
        txt_path = Path(self.temp_dir) / "sample_utf8.txt"
        txt_path.write_text("Ini teks dokumen pengujian format TXT dengan UTF-8 Lumina.", encoding="utf-8")
        docs = _load_document(txt_path, document_id=None, session_id=None)
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0].metadata["source_file"], "sample_utf8.txt")

        # Latin-1 fallback
        txt_latin_path = Path(self.temp_dir) / "sample_latin.txt"
        txt_latin_path.write_bytes("Teks berkarakter khusus \xe9\xe8 latin-1 untuk pengujian Lumina.".encode("latin-1"))
        docs_latin = _load_document(txt_latin_path, document_id=None, session_id=None)
        self.assertEqual(len(docs_latin), 1)

    def test_load_document_unsupported_extension(self):
        invalid_path = Path(self.temp_dir) / "data.xyz"
        invalid_path.write_bytes(b"XYZ fake data")
        with self.assertRaises(ValueError) as ctx:
            _load_document(invalid_path, document_id=None, session_id=None)
        self.assertIn("Unsupported extension", str(ctx.exception))

    def test_load_document_page_limit_and_char_limit(self):
        txt_path = Path(self.temp_dir) / "huge.txt"
        txt_path.write_text("dummy", encoding="utf-8")

        # Exceeds 500 pages
        with patch("ingest.services.TextLoader") as mock_loader_cls:
            mock_loader = MagicMock()
            mock_loader.load.return_value = [LCDocument(page_content=f"page {i}") for i in range(501)]
            mock_loader_cls.return_value = mock_loader
            with self.assertRaises(ValueError) as ctx:
                _load_document(txt_path, document_id=None, session_id=None)
            self.assertIn("melebihi batas maksimal 500 halaman", str(ctx.exception))

        # Exceeds 2 million characters
        with patch("ingest.services.TextLoader") as mock_loader_cls:
            mock_loader = MagicMock()
            mock_loader.load.return_value = [LCDocument(page_content="A" * 2_000_001)]
            mock_loader_cls.return_value = mock_loader
            with self.assertRaises(ValueError) as ctx:
                _load_document(txt_path, document_id=None, session_id=None)
            self.assertIn("melebihi batas maksimal 2 juta", str(ctx.exception))

    def test_preprocess_documents(self):
        raw_docs = [
            LCDocument(
                page_content="Paragraf satu.\n\n\n\nParagraf dua   dengan   banyak   spasi. Teks ini harus lebih dari lima puluh karakter.",
                metadata={"page": 0},
            ),
            LCDocument(
                page_content="Teks pendek <= 50",  # less than 50 chars -> should be dropped
                metadata={"page": 1},
            ),
        ]
        cleaned = _preprocess_documents(raw_docs, document_id=None, session_id=None)
        self.assertEqual(len(cleaned), 1)
        self.assertNotIn("\n\n\n\n", cleaned[0].page_content)
        self.assertNotIn("   ", cleaned[0].page_content)
        self.assertEqual(cleaned[0].metadata["page"], 0)

    def test_chunk_documents(self):
        text = "Lumina RAG Document Ingest Chunking. " * 80
        docs = [LCDocument(page_content=text, metadata={"source_file": "doc.pdf", "page": 0})]
        chunks = _chunk_documents(docs, document_id=None, session_id=None)
        self.assertGreaterEqual(len(chunks), 1)
        self.assertIn("start_index", chunks[0].metadata)

    @patch("ingest.services.get_embeddings")
    def test_embed_and_persist_unit_with_mock_embedding(self, mock_get_embeddings):
        # Mock embedding model to return 1024d vectors
        mock_emb = MagicMock()
        mock_emb.embed_documents.return_value = [
            get_mock_1024d_embedding(0.1),
            get_mock_1024d_embedding(0.2),
        ]
        mock_get_embeddings.return_value = mock_emb

        doc = DocumentModel.objects.create(
            user=self.user,
            document_name="embed_test.pdf",
            path_file="/tmp/embed_test.pdf",
            file_type="pdf",
            size=2048,
        )
        # Create an old chunk to test deletion/re-ingest
        Chunk.objects.create(
            document=doc,
            chunk_text="Old chunk text",
            page=1,
            embedding=get_mock_1024d_embedding(0.0),
        )

        chunks_input = [
            LCDocument(page_content="Chunk satu konten pengujian embedding 1024d.", metadata={"page": 0}),
            LCDocument(page_content="Chunk dua konten pengujian embedding 1024d.", metadata={"page": 1}),
        ]

        file_path = Path(self.temp_dir) / "embed_test.pdf"
        saved_count = _embed_and_persist(doc, file_path, chunks_input, session_id="11111111-2222-3333-4444-555555555555")

        self.assertEqual(saved_count, 2)
        # Verify old chunk was deleted and only 2 new chunks exist
        chunks_in_db = Chunk.objects.filter(document=doc).order_by("page")
        self.assertEqual(chunks_in_db.count(), 2)

        chunk1 = chunks_in_db[0]
        self.assertEqual(chunk1.page, 1)  # 0 + 1
        self.assertEqual(chunk1.chunk_text, "Chunk satu konten pengujian embedding 1024d.")
        self.assertEqual(len(chunk1.embedding), 1024)

        chunk2 = chunks_in_db[1]
        self.assertEqual(chunk2.page, 2)  # 1 + 1
        self.assertEqual(len(chunk2.embedding), 1024)

        # Verify embedding model received texts with 'passage: ' prefix
        mock_emb.embed_documents.assert_called_once_with([
            "passage: Chunk satu konten pengujian embedding 1024d.",
            "passage: Chunk dua konten pengujian embedding 1024d.",
        ])

    def test_get_embeddings_singleton(self):
        with patch("ingest.services.HuggingFaceEmbeddings") as mock_hf:
            import ingest.services
            ingest.services._embeddings = None
            emb1 = get_embeddings()
            emb2 = get_embeddings()
            self.assertEqual(emb1, emb2)
            mock_hf.assert_called_once()
            ingest.services._embeddings = None


