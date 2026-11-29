import os
import shutil
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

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
# 5. Serializer Unit Tests
# ─────────────────────────────────────────────────────────────────────────────

class SerializerUnitTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="serializer_test@example.com",
            username="serializer_test",
            password="testpass123",
            role=User.Role.ADMIN,
        )

    def test_serializer_valid_docx_and_txt(self):
        from ingest.serializers import IngestUploadSerializer

        # Valid DOCX
        docx_file = SimpleUploadedFile("sample.docx", b"PK\x03\x04 dummy zip header", content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        s1 = IngestUploadSerializer(data={"document": docx_file})
        self.assertTrue(s1.is_valid(), s1.errors)

        # Invalid DOCX header
        bad_docx = SimpleUploadedFile("sample.docx", b"NOT_A_ZIP", content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        s2 = IngestUploadSerializer(data={"document": bad_docx})
        self.assertFalse(s2.is_valid())
        error_text = str(s2.errors)
        self.assertTrue(
            "bukan dokumen Word" in error_text or "MIME type tidak sesuai" in error_text,
            f"Expected validation error about invalid DOCX, got: {error_text}",
        )

        # Valid TXT
        txt_file = SimpleUploadedFile("sample.txt", b"plain text content here", content_type="text/plain")
        s3 = IngestUploadSerializer(data={"document": txt_file})
        self.assertTrue(s3.is_valid(), s3.errors)

    def test_serializer_file_size_exceeded(self):
        from ingest.serializers import IngestUploadSerializer

        oversized_file = SimpleUploadedFile("huge.pdf", b"%PDF-1.4" + b"0" * 100, content_type="application/pdf")
        oversized_file.size = 105 * 1024 * 1024  # 105 MB
        s = IngestUploadSerializer(data={"document": oversized_file})
        self.assertFalse(s.is_valid())
        self.assertIn("melebihi batas", str(s.errors))

    def test_serializer_document_id_validations(self):
        from ingest.serializers import IngestUploadSerializer

        pdf_file = SimpleUploadedFile("sample.pdf", SAMPLE_1PAGE_PDF_BYTES, content_type="application/pdf")
        
        # Valid document_id=None
        s_none = IngestUploadSerializer(data={"document": pdf_file, "document_id": None})
        self.assertTrue(s_none.is_valid())

        # Invalid document_id string
        pdf_file.seek(0)
        s_invalid_type = IngestUploadSerializer(data={"document": pdf_file, "document_id": "not-a-number"})
        self.assertFalse(s_invalid_type.is_valid())


