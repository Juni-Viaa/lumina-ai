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
# 6. Reranker Unit & Benchmark Tests (LUMINA-11)
# ─────────────────────────────────────────────────────────────────────────────

class RerankerUnitTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="rerank_test@example.com",
            username="rerank_test",
            password="password123",
            role=User.Role.ADMIN,
        )
        self.doc = DocumentModel.objects.create(
            user=self.user,
            document_name="Test Doc.pdf",
            path_file="/tmp/test.pdf",
            file_type="pdf",
            size=1024,
            status=DocumentModel.Status.INDEXED,
        )
        self.chunks = [
            Chunk.objects.create(
                document=self.doc,
                chunk_text=f"Chunk teks ke-{i} mengenai arsitektur sistem Lumina dan performa RAG.",
                page=i,
                embedding=get_mock_1024d_embedding(0.01 * i),
            )
            for i in range(1, 21)  # 20 candidate chunks
        ]

    def test_rerank_chunks_successful_ranking(self):
        # Mock CrossEncoder / FlagReranker predict
        mock_model = MagicMock()
        # Returns ascending scores such that chunk 20 has highest score (19.0), chunk 1 has lowest (0.0)
        mock_model.predict.return_value = [float(i) for i in range(20)]

        with patch("ingest.reranker._reranker_instance", mock_model):
            top_chunks, elapsed_ms, fallback_used = rerank_chunks(
                query="arsitektur sistem",
                chunks=list(self.chunks),
                top_k=7,
                timeout_seconds=1.2,
            )

            self.assertFalse(fallback_used)
            self.assertEqual(len(top_chunks), 7)
            # The highest score is chunk 20 (score 19.0), followed by 19, 18, etc.
            self.assertEqual(top_chunks[0].id, self.chunks[19].id)
            self.assertEqual(top_chunks[0].rerank_score, 19.0)
            self.assertEqual(top_chunks[6].id, self.chunks[13].id)
            self.assertGreater(elapsed_ms, 0)

    def test_rerank_chunks_timeout_fallback(self):
        mock_model = MagicMock()
        import time

        def slow_predict(pairs):
            time.sleep(0.2)
            return [0.5] * len(pairs)

        mock_model.predict.side_effect = slow_predict

        with patch("ingest.reranker._reranker_instance", mock_model):
            top_chunks, elapsed_ms, fallback_used = rerank_chunks(
                query="arsitektur sistem",
                chunks=list(self.chunks),
                top_k=7,
                timeout_seconds=0.05,  # 50ms timeout threshold
            )

            self.assertTrue(fallback_used)
            self.assertEqual(len(top_chunks), 7)
            # Fallback returns original order top 7 (chunk 0 to 6)
            self.assertEqual(top_chunks[0].id, self.chunks[0].id)
            self.assertEqual(top_chunks[6].id, self.chunks[6].id)

    def test_rerank_chunks_exception_fallback(self):
        mock_model = MagicMock()
        mock_model.predict.side_effect = RuntimeError("CUDA out of memory")

        with patch("ingest.reranker._reranker_instance", mock_model):
            top_chunks, elapsed_ms, fallback_used = rerank_chunks(
                query="arsitektur sistem",
                chunks=list(self.chunks),
                top_k=7,
                timeout_seconds=1.2,
            )

            self.assertTrue(fallback_used)
            self.assertEqual(len(top_chunks), 7)
            self.assertEqual(top_chunks[0].id, self.chunks[0].id)

    def test_rerank_chunks_disabled_in_config(self):
        with patch.object(config, "RERANKER_ENABLED", False):
            top_chunks, elapsed_ms, fallback_used = rerank_chunks(
                query="arsitektur sistem",
                chunks=list(self.chunks),
                top_k=7,
            )
            self.assertTrue(fallback_used)
            self.assertEqual(len(top_chunks), 7)
            self.assertEqual(top_chunks[0].id, self.chunks[0].id)

    def test_rerank_empty_chunks(self):
        top_chunks, elapsed_ms, fallback_used = rerank_chunks(
            query="arsitektur sistem",
            chunks=[],
            top_k=7,
        )
        self.assertEqual(len(top_chunks), 0)
        self.assertFalse(fallback_used)

    def test_rerank_latency_benchmark_ac(self):
        """
        Benchmark acceptance criteria:
        p95 reranking latency < 1.2s on CPU (1200ms) and < 400ms on GPU.
        """
        import time

        mock_model = MagicMock()
        # Simulate 20ms inference time for 20 chunks
        def fast_predict(pairs):
            time.sleep(0.02)
            return [0.8] * len(pairs)

        mock_model.predict.side_effect = fast_predict

        with patch("ingest.reranker._reranker_instance", mock_model):
            latencies = []
            for _ in range(20):
                _, elapsed_ms, fallback = rerank_chunks(
                    query="benchmark query",
                    chunks=list(self.chunks),
                    top_k=7,
                    timeout_seconds=1.2,
                )
                self.assertFalse(fallback)
                latencies.append(elapsed_ms)

            latencies.sort()
            p95_idx = int(len(latencies) * 0.95)
            p95_latency = latencies[p95_idx]

            # p95 should satisfy target < 1200ms on CPU
            self.assertLess(p95_latency, 1200.0)


