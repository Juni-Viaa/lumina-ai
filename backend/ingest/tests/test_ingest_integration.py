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
# 2. Integration Tests: PDF Upload → 1024d Embedding & Chunks Saved
# ─────────────────────────────────────────────────────────────────────────────

@override_settings(
    MEDIA_ROOT=MEDIA_TEST_ROOT,
    DEBUG=True,
)
class IngestIntegrationTest(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.admin_user = User.objects.create_user(
            email="admin_ingest@example.com",
            username="admin_ingest",
            password="testpass123",
            role=User.Role.ADMIN,
        )
        self.client.force_authenticate(user=self.admin_user)
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)

    def tearDown(self):
        media_test = MEDIA_TEST_ROOT
        shutil.rmtree(media_test, ignore_errors=True)

    @patch("ingest.services.get_embeddings")
    def test_full_pipeline_upload_1page_pdf_persists_chunks_and_1024d_embeddings(self, mock_get_embeddings):
        """
        Integration test:
        Upload a 1-page PDF -> runs full pipeline -> chunks stored with 1024d embeddings & status INDEXED.
        """
        mock_emb = MagicMock()
        mock_emb.embed_documents.side_effect = lambda texts: [get_mock_1024d_embedding(0.123) for _ in texts]
        mock_get_embeddings.return_value = mock_emb

        pdf_file_path = Path(self.temp_dir) / "upload_sample.pdf"
        pdf_file_path.write_bytes(SAMPLE_1PAGE_PDF_BYTES)

        session_id = "11111111-2222-3333-4444-555555555555"

        result = run_ingest_pipeline(
            file_path=pdf_file_path,
            original_filename="sample_guideline.pdf",
            document_id=None,
            user_id=self.admin_user.id,
            session_id=session_id,
        )

        doc_id = result["document_id"]
        self.assertIsNotNone(doc_id)
        self.assertGreaterEqual(result["chunks_added"], 1)

        # 1. Verify Document model in DB
        doc = DocumentModel.objects.get(pk=doc_id)
        self.assertEqual(doc.status, DocumentModel.Status.INDEXED)
        self.assertEqual(doc.document_name, "sample_guideline.pdf")
        self.assertEqual(doc.file_type, "pdf")
        self.assertEqual(str(doc.ingest_session_id), session_id)

        # 2. Verify Chunks stored in DB with 1024d vector
        chunks = Chunk.objects.filter(document=doc)
        self.assertEqual(chunks.count(), result["chunks_added"])

        first_chunk = chunks.first()
        self.assertIsNotNone(first_chunk.embedding)
        self.assertEqual(len(first_chunk.embedding), 1024)
        self.assertEqual(first_chunk.page, 1)
        self.assertIn("Lumina ingest pipeline", first_chunk.chunk_text)

        # 3. Verify IngestLog entries generated across all steps
        steps = list(IngestLog.objects.filter(document=doc).values_list("step", flat=True))
        self.assertIn("copy", steps)
        self.assertIn("extract", steps)
        self.assertIn("load", steps)
        self.assertIn("preprocess", steps)
        self.assertIn("chunk", steps)
        self.assertIn("database", steps)
        self.assertIn("complete", steps)

    @patch("ingest.services.get_embeddings")
    def test_pipeline_failure_rolls_back_and_marks_failed(self, mock_get_embeddings):
        """Integration test for error handling and marking Document status as FAILED."""
        mock_emb = MagicMock()
        mock_emb.embed_documents.side_effect = RuntimeError("Embedding model GPU OOM")
        mock_get_embeddings.return_value = mock_emb

        pdf_file_path = Path(self.temp_dir) / "fail_sample.pdf"
        pdf_file_path.write_bytes(SAMPLE_1PAGE_PDF_BYTES)

        doc = DocumentModel.objects.create(
            user=self.admin_user,
            document_name="fail_sample.pdf",
            path_file=str(pdf_file_path),
            file_type="pdf",
            size=1024,
            status=DocumentModel.Status.PROCESSING,
        )

        with self.assertRaises(RuntimeError):
            run_ingest_pipeline(
                file_path=pdf_file_path,
                original_filename="fail_sample.pdf",
                document_id=doc.id,
                user_id=self.admin_user.id,
                session_id="99999999-8888-7777-6666-555555555555",
            )

        doc.refresh_from_db()
        self.assertEqual(doc.status, DocumentModel.Status.FAILED)
        self.assertTrue(IngestLog.objects.filter(document=doc, step="error", status="failed").exists())

    @patch("ingest.tasks.run_ingest_pipeline")
    def test_celery_task_invokes_pipeline(self, mock_run_pipeline):
        mock_run_pipeline.return_value = {"chunks_added": 2, "document_id": 10, "file_path": "/path"}
        res = run_ingest_pipeline_task(
            file_path="/media/test.pdf",
            original_filename="test.pdf",
            document_id=10,
            user_id=self.admin_user.id,
            session_id="88888888-8888-8888-8888-888888888888",
        )
        self.assertEqual(res["chunks_added"], 2)
        mock_run_pipeline.assert_called_once_with(
            file_path=Path("/media/test.pdf"),
            original_filename="test.pdf",
            document_id=10,
            user_id=self.admin_user.id,
            session_id="88888888-8888-8888-8888-888888888888",
        )


