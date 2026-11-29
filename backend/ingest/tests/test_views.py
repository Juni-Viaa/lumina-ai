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
# 3. API View Tests: Upload, Status, Permissions & Serializer Validation
# ─────────────────────────────────────────────────────────────────────────────

@override_settings(
    MEDIA_ROOT=MEDIA_TEST_ROOT,
    DEBUG=True,
)
class IngestViewsTest(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.admin_user = User.objects.create_user(
            email="admin_view@example.com",
            username="admin_view",
            password="testpass123",
            role=User.Role.ADMIN,
        )
        self.regular_user = User.objects.create_user(
            email="student@example.com",
            username="student",
            password="testpass123",
            role=User.Role.MAHASISWA,
        )
        self.client.force_authenticate(user=self.admin_user)

    def tearDown(self):
        media_test = MEDIA_TEST_ROOT
        shutil.rmtree(media_test, ignore_errors=True)

    @patch("ingest.tasks.run_ingest_pipeline_task.delay")
    def test_upload_new_document_success(self, mock_delay):
        uploaded_file = SimpleUploadedFile(
            "guideline.pdf",
            SAMPLE_1PAGE_PDF_BYTES,
            content_type="application/pdf",
        )

        response = self.client.post(
            reverse("ingest-upload"),
            {"document": uploaded_file},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        data = response.json()
        self.assertIn("document_id", data)
        self.assertIn("session_id", data)
        self.assertEqual(data["status"], "processing")

        self.assertTrue(
            DocumentModel.objects.filter(
                user=self.admin_user,
                document_name="guideline.pdf",
                status=DocumentModel.Status.PROCESSING,
            ).exists()
        )
        self.assertEqual(mock_delay.call_count, 1)

    @patch("ingest.tasks.run_ingest_pipeline_task.delay")
    def test_re_ingest_existing_document_success(self, mock_delay):
        existing_doc = DocumentModel.objects.create(
            user=self.admin_user,
            document_name="original.pdf",
            path_file="/media/documents/original.pdf",
            file_type="pdf",
            size=1024,
            status=DocumentModel.Status.INDEXED,
            ingest_session_id="11111111-1111-1111-1111-111111111111",
        )

        uploaded_file = SimpleUploadedFile(
            "updated.pdf",
            SAMPLE_1PAGE_PDF_BYTES,
            content_type="application/pdf",
        )

        response = self.client.post(
            reverse("ingest-upload"),
            {"document": uploaded_file, "document_id": existing_doc.id},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.json()["document_id"], existing_doc.id)

        existing_doc.refresh_from_db()
        self.assertEqual(existing_doc.status, DocumentModel.Status.PROCESSING)
        self.assertEqual(mock_delay.call_count, 1)

    def test_upload_missing_file(self):
        response = self.client.post(
            reverse("ingest-upload"),
            {},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("document", response.json())

    def test_upload_invalid_extension(self):
        uploaded_file = SimpleUploadedFile(
            "program.exe",
            b"fake executable content",
            content_type="application/octet-stream",
        )
        response = self.client.post(
            reverse("ingest-upload"),
            {"document": uploaded_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Tipe file tidak didukung", str(response.json()))

    def test_upload_invalid_mime_type_or_magic_bytes(self):
        # File named .pdf but content is not PDF header
        uploaded_file = SimpleUploadedFile(
            "fake.pdf",
            b"not a valid pdf header",
            content_type="application/pdf",
        )
        response = self.client.post(
            reverse("ingest-upload"),
            {"document": uploaded_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        error_text = str(response.json())
        self.assertTrue(
            "bukan PDF yang valid" in error_text or "MIME type tidak sesuai" in error_text,
            f"Expected validation error about invalid PDF, got: {error_text}",
        )

    def test_upload_non_admin_forbidden(self):
        self.client.force_authenticate(user=self.regular_user)
        uploaded_file = SimpleUploadedFile(
            "test.pdf",
            SAMPLE_1PAGE_PDF_BYTES,
            content_type="application/pdf",
        )
        response = self.client.post(
            reverse("ingest-upload"),
            {"document": uploaded_file},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_re_ingest_nonexistent_and_unauthorized_document(self):
        uploaded_file_1 = SimpleUploadedFile(
            "test1.pdf",
            SAMPLE_1PAGE_PDF_BYTES,
            content_type="application/pdf",
        )
        # Nonexistent
        res404 = self.client.post(
            reverse("ingest-upload"),
            {"document": uploaded_file_1, "document_id": 99999},
            format="multipart",
        )
        self.assertEqual(res404.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Dokumen tidak ditemukan", str(res404.json()))

        # Unauthorized document belonging to another user
        other_doc = DocumentModel.objects.create(
            user=self.regular_user,
            document_name="other.pdf",
            path_file="/path/other.pdf",
            file_type="pdf",
            size=1024,
        )
        uploaded_file_2 = SimpleUploadedFile(
            "test2.pdf",
            SAMPLE_1PAGE_PDF_BYTES,
            content_type="application/pdf",
        )
        res_unauth = self.client.post(
            reverse("ingest-upload"),
            {"document": uploaded_file_2, "document_id": other_doc.id},
            format="multipart",
        )
        self.assertEqual(res_unauth.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("tidak memiliki akses", str(res_unauth.json()))

    def test_ingest_status_view(self):
        doc = DocumentModel.objects.create(
            user=self.admin_user,
            document_name="status_doc.pdf",
            path_file="/path/status_doc.pdf",
            file_type="pdf",
            size=1024,
            status=DocumentModel.Status.PROCESSING,
        )
        session_1 = "11111111-0000-0000-0000-000000000000"
        log1 = IngestLog.objects.create(
            document=doc,
            session_id=session_1,
            step="load",
            status="started",
            message="Loading started",
        )
        log2 = IngestLog.objects.create(
            document=doc,
            session_id=session_1,
            step="chunk",
            status="started",
            message="Chunking started",
        )

        # 1. Standard polling
        url = reverse("ingest-status", kwargs={"document_id": doc.id})
        res = self.client.get(url, {"session": session_1})
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.json()["logs"]), 2)
        self.assertEqual(res.json()["status"], "processing")

        # 2. Incremental polling with 'after'
        res_after = self.client.get(url, {"session": session_1, "after": log1.id})
        self.assertEqual(res_after.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res_after.json()["logs"]), 1)
        self.assertEqual(res_after.json()["logs"][0]["id"], log2.id)

        # 3. Nonexistent document
        res_404 = self.client.get(reverse("ingest-status", kwargs={"document_id": 88888}))
        self.assertEqual(res_404.status_code, status.HTTP_404_NOT_FOUND)

        # 4. Non-admin forbidden
        self.client.force_authenticate(user=self.regular_user)
        res_forbidden = self.client.get(url)
        self.assertEqual(res_forbidden.status_code, status.HTTP_403_FORBIDDEN)


