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
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import PrivateAttr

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
from monitoring.models import UserTokenUsage
from monitoring.services import estimate_tokens


class _UsageChatModel(BaseChatModel):
    """Chat model palsu yang menghasilkan usage_metadata seperti Gemini."""

    responses: list[tuple[str, dict | None]]
    _index: int = PrivateAttr(default=0)

    @property
    def _llm_type(self) -> str:
        return "test-usage"

    def _next(self) -> tuple[str, dict | None]:
        text, usage = self.responses[min(self._index, len(self.responses) - 1)]
        self._index += 1
        return text, usage

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        text, usage = self._next()
        return ChatResult(generations=[ChatGeneration(
            message=AIMessage(content=text, usage_metadata=usage)
        )])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        text, usage = self._next()
        yield ChatGenerationChunk(message=AIMessageChunk(content=text, usage_metadata=usage))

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
# 4. Retrieval & Similarity Search Unit Tests
# ─────────────────────────────────────────────────────────────────────────────

class RetrievalUnitTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="qa_user@example.com",
            username="qa_user",
            password="testpass123",
            role=User.Role.ADMIN,
        )
        self.doc = DocumentModel.objects.create(
            user=self.user,
            document_name="Panduan PBL.pdf",
            path_file="/path/pbl.pdf",
            file_type="pdf",
            size=2048,
            status=DocumentModel.Status.INDEXED,
        )
        self.chunk1 = Chunk.objects.create(
            document=self.doc,
            chunk_text="Bab 1: Pendahuluan dan Latar Belakang PBL.",
            page=1,
            embedding=get_mock_1024d_embedding(0.1),
        )
        self.chunk2 = Chunk.objects.create(
            document=self.doc,
            chunk_text="Bab 2: Kriteria Penilaian dan Evaluasi Mahasiswa.",
            page=2,
            embedding=get_mock_1024d_embedding(0.2),
        )

    def test_similarity_search_and_format_context(self):
        results = _similarity_search(get_mock_1024d_embedding(0.1), top_k=2, user_id=self.user.id)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].id, self.chunk1.id)

        context = _format_context(results)
        self.assertIn("[Excerpt 1 — Panduan PBL.pdf, hal. 1", context)
        self.assertIn("Bab 1: Pendahuluan", context)

    def test_rrf_fusion(self):
        # Create a 3rd chunk
        chunk3 = Chunk.objects.create(
            document=self.doc,
            chunk_text="Bab 3: Jadwal Pelaksanaan Proyek.",
            page=3,
            embedding=get_mock_1024d_embedding(0.3),
        )
        # Dense ranking: chunk1 (rank 1), chunk2 (rank 2)
        dense_results = [self.chunk1, self.chunk2]
        # Sparse ranking: chunk3 (rank 1), chunk1 (rank 2)
        sparse_results = [chunk3, self.chunk1]

        # RRF with k=60
        # chunk1 score: 1/(60+1) + 1/(60+2) = 1/61 + 1/62 = 0.016393 + 0.016129 = 0.032522
        # chunk3 score: 1/(60+1) = 1/61 = 0.016393
        # chunk2 score: 1/(60+2) = 1/62 = 0.016129
        fused = _rrf_fusion(dense_results, sparse_results, k=60, top_k=20)
        self.assertEqual(len(fused), 3)
        self.assertEqual(fused[0].id, self.chunk1.id)
        self.assertEqual(fused[1].id, chunk3.id)
        self.assertEqual(fused[2].id, self.chunk2.id)

        expected_chunk1_score = (1.0 / 61) + (1.0 / 62)
        self.assertAlmostEqual(fused[0].rrf_score, expected_chunk1_score, places=5)

        # Test top_k limiting
        limited = _rrf_fusion(dense_results, sparse_results, k=60, top_k=2)
        self.assertEqual(len(limited), 2)
        self.assertEqual(limited[0].id, self.chunk1.id)
        self.assertEqual(limited[1].id, chunk3.id)

    def test_sparse_search_and_metadata_filtering(self):
        # Trigger generates search_vector upon chunk creation in PostgreSQL
        # Refresh chunk1 & chunk2 to pick up the updated search_vector
        self.chunk1.refresh_from_db()
        self.chunk2.refresh_from_db()

        # Search for keyword present in chunk1
        results = _sparse_search("Pendahuluan", top_k=5, user_id=self.user.id)
        self.assertGreaterEqual(len(results), 1)
        self.assertEqual(results[0].id, self.chunk1.id)

        # Search for keyword present in chunk2
        results2 = _sparse_search("Kriteria Penilaian", top_k=5, user_id=self.user.id)
        self.assertGreaterEqual(len(results2), 1)
        self.assertEqual(results2[0].id, self.chunk2.id)

        # Metadata filtering: unauthorized user cannot see other user's indexed docs if not staff
        other_user = User.objects.create_user(
            email="other_student@example.com",
            username="other_student",
            password="testpass123",
            role=User.Role.MAHASISWA,
        )
        # Create doc for regular student
        student_doc = DocumentModel.objects.create(
            user=other_user,
            document_name="Private Student Doc.pdf",
            path_file="/path/student.pdf",
            file_type="pdf",
            size=1024,
            status=DocumentModel.Status.INDEXED,
        )
        student_chunk = Chunk.objects.create(
            document=student_doc,
            chunk_text="Rahasia proyek mahasiswa: algoritma optimasi genetika.",
            page=1,
            embedding=get_mock_1024d_embedding(0.3),
        )

        # Another student cannot search student_chunk
        another_student = User.objects.create_user(
            email="another@example.com",
            username="another",
            password="testpass123",
            role=User.Role.MAHASISWA,
        )
        res_unauthorized = _sparse_search("genetika", top_k=5, user_id=another_student.id)
        self.assertEqual(len(res_unauthorized), 0)

        # The owner student can search student_chunk
        res_authorized = _sparse_search("genetika", top_k=5, user_id=other_user.id)
        self.assertEqual(len(res_authorized), 1)
        self.assertEqual(res_authorized[0].id, student_chunk.id)

        # Non-indexed doc or soft-deleted doc is excluded
        student_doc.status = DocumentModel.Status.PROCESSING
        student_doc.save()
        self.assertEqual(len(_sparse_search("genetika", top_k=5, user_id=other_user.id)), 0)

    def test_save_answer(self):
        query = Query.objects.create(
            user=self.user,
            query_title="Apa itu PBL?",
            query_text="Jelaskan mengenai konsep PBL.",
        )
        sources = [{"source": "Panduan PBL.pdf", "page": 1, "score": 0.95, "excerpt": "Bab 1"}]
        answer_id = _save_answer(query, "PBL adalah Project Based Learning.", sources)
        self.assertIsNotNone(answer_id)

        answer = Answer.objects.get(pk=answer_id)
        self.assertEqual(answer.answer_text, "PBL adalah Project Based Learning.")
        self.assertTrue(History.objects.filter(query=query, answer=answer, user=self.user).exists())

    @patch("ingest.retrieval.get_embeddings")
    @patch("ingest.retrieval._build_llm")
    @patch("ingest.retrieval.check_groundedness", return_value=True)
    def test_run_rag_query_success(self, mock_groundedness, mock_build_llm, mock_get_embeddings):
        mock_emb = MagicMock()
        mock_emb.embed_query.return_value = get_mock_1024d_embedding(0.1)
        mock_get_embeddings.return_value = mock_emb

        mock_llm = MagicMock()
        mock_chain = MagicMock()
        mock_chain.invoke.return_value = "PBL adalah metode pembelajaran berbasis proyek."
        
        # Patch prompt | llm | parser pipeline and reranker
        with patch("ingest.retrieval.ChatPromptTemplate.from_messages", return_value=MagicMock(__or__=lambda self, other: MagicMock(__or__=lambda self, other: mock_chain))):
            with patch("ingest.retrieval.rerank_chunks") as mock_rerank:
                mock_rerank.side_effect = lambda query, chunks, top_k: (chunks[:top_k], 15.0, False)
                with patch.object(config, "GEMINI_API_KEY", "fake-api-key"):
                    query = Query.objects.create(
                        user=self.user,
                        query_title="Apa itu PBL?",
                        query_text="Apa itu PBL?",
                    )
                    res = run_rag_query(query.id, "Apa itu PBL?", top_k=2)
                    self.assertTrue(res["success"])
                    self.assertIn("PBL adalah metode", res["answer"])
                    self.assertEqual(len(res["sources"]), 2)

                    query.refresh_from_db()
                    self.assertEqual(query.status, Query.Status.ANSWERED)
                    self.assertEqual(query.current_step, "done")
                    self.assertTrue(mock_rerank.called)

    @patch("ingest.retrieval.get_embeddings")
    @patch("ingest.retrieval._build_llm")
    def test_run_rag_query_llm_failure_and_empty_response(self, mock_build_llm, mock_get_embeddings):
        mock_emb = MagicMock()
        mock_emb.embed_query.return_value = get_mock_1024d_embedding(0.1)
        mock_get_embeddings.return_value = mock_emb

        query = Query.objects.create(
            user=self.user,
            query_title="Apa itu PBL?",
            query_text="Apa itu PBL?",
        )

        # 1. LLM exception
        mock_chain_fail = MagicMock()
        mock_chain_fail.invoke.side_effect = Exception("API rate limited")
        with patch("ingest.retrieval.ChatPromptTemplate.from_messages", return_value=MagicMock(__or__=lambda self, other: MagicMock(__or__=lambda self, other: mock_chain_fail))):
            with patch.object(config, "GEMINI_API_KEY", "fake-api-key"):
                with self.assertRaises(RagPipelineError) as ctx:
                    run_rag_query(query.id, "Apa itu PBL?", top_k=2)
                self.assertEqual(ctx.exception.http_status, 502)

        # 2. LLM empty response
        mock_chain_empty = MagicMock()
        mock_chain_empty.invoke.return_value = "   "
        with patch("ingest.retrieval.ChatPromptTemplate.from_messages", return_value=MagicMock(__or__=lambda self, other: MagicMock(__or__=lambda self, other: mock_chain_empty))):
            with patch.object(config, "GEMINI_API_KEY", "fake-api-key"):
                with self.assertRaises(RagPipelineError) as ctx:
                    run_rag_query(query.id, "Apa itu PBL?", top_k=2)
                self.assertEqual(ctx.exception.http_status, 502)

    @patch("ingest.retrieval.get_embeddings")
    def test_run_rag_query_no_chunks_found(self, mock_get_embeddings):
        mock_emb = MagicMock()
        mock_emb.embed_query.return_value = get_mock_1024d_embedding(0.1)
        mock_get_embeddings.return_value = mock_emb

        # Delete all chunks
        Chunk.objects.all().delete()
        query = Query.objects.create(
            user=self.user,
            query_title="Apa itu PBL?",
            query_text="Apa itu PBL?",
        )
        with patch.object(config, "GEMINI_API_KEY", "fake-api-key"):
            with self.assertRaises(RagPipelineError) as ctx:
                run_rag_query(query.id, "Apa itu PBL?", top_k=2)
            self.assertEqual(ctx.exception.http_status, 409)

    def test_run_rag_query_errors(self):
        # Nonexistent query
        with self.assertRaises(RagPipelineError) as ctx:
            run_rag_query(99999, "test")
        self.assertEqual(ctx.exception.http_status, 404)

        # Missing Gemini API Key
        query = Query.objects.create(user=self.user, query_title="Q", query_text="Q")
        with patch.object(config, "GEMINI_API_KEY", ""):
            with self.assertRaises(RagPipelineError) as ctx:
                run_rag_query(query.id, "test")
            self.assertEqual(ctx.exception.http_status, 503)

    @patch.object(config, "GROUNDEDNESS_ENABLED", False)
    def test_check_groundedness_disabled(self):
        self.assertTrue(check_groundedness("apa pun", "konteks apa pun"))

    def test_check_groundedness_empty_input(self):
        self.assertFalse(check_groundedness("", "konteks"))
        self.assertFalse(check_groundedness("jawaban", ""))
        self.assertFalse(check_groundedness("   ", "   "))

    @patch("ingest.retrieval._build_llm")
    @patch("ingest.retrieval._invoke_llm_with_retry", return_value="YES")
    def test_check_groundedness_grounded_answer(self, mock_invoke, mock_build_llm):
        self.assertTrue(check_groundedness("PBL berbasis proyek.", "Proyek adalah inti PBL."))

    @patch("ingest.retrieval._build_llm")
    @patch("ingest.retrieval._invoke_llm_with_retry", return_value="NO")
    def test_check_groundedness_hallucinated_answer(self, mock_invoke, mock_build_llm):
        self.assertFalse(check_groundedness("PBL ditemukan tahun 1800 oleh Einstein.", "Proyek adalah inti PBL."))

    @patch("ingest.retrieval._build_llm")
    @patch("ingest.retrieval._invoke_llm_with_retry", side_effect=RuntimeError("LLM down"))
    def test_check_groundedness_llm_exception(self, mock_invoke, mock_build_llm):
        self.assertFalse(check_groundedness("jawaban", "konteks"))

    @patch("ingest.retrieval.get_embeddings")
    @patch("ingest.retrieval._build_llm")
    @patch("ingest.retrieval.check_groundedness", return_value=False)
    def test_run_rag_query_fails_on_ungrounded_answer(self, mock_groundedness, mock_build_llm, mock_get_embeddings):
        mock_emb = MagicMock()
        mock_emb.embed_query.return_value = get_mock_1024d_embedding(0.1)
        mock_get_embeddings.return_value = mock_emb

        mock_chain = MagicMock()
        mock_chain.invoke.return_value = "Jawaban yang ternyata halusinasi."
        with patch("ingest.retrieval.ChatPromptTemplate.from_messages", return_value=MagicMock(__or__=lambda self, other: MagicMock(__or__=lambda self, other: mock_chain))):
            with patch("ingest.retrieval.rerank_chunks", side_effect=lambda query, chunks, top_k: (chunks[:top_k], 10.0, False)):
                with patch.object(config, "GEMINI_API_KEY", "fake-api-key"):
                    query = Query.objects.create(
                        user=self.user,
                        query_title="Apa itu PBL?",
                        query_text="Apa itu PBL?",
                    )
                    with self.assertRaises(RagPipelineError) as ctx:
                        run_rag_query(query.id, "Apa itu PBL?", top_k=2)
                    self.assertEqual(ctx.exception.http_status, 422)
                    self.assertIn("tidak dapat diverifikasi", ctx.exception.user_message)

    @patch("ingest.retrieval.get_embeddings")
    @patch("ingest.retrieval._build_llm")
    @patch("ingest.retrieval.check_groundedness", return_value=False)
    def test_stream_rag_query_fails_on_ungrounded_answer(self, mock_groundedness, mock_build_llm, mock_get_embeddings):
        mock_emb = MagicMock()
        mock_emb.embed_query.return_value = get_mock_1024d_embedding(0.1)
        mock_get_embeddings.return_value = mock_emb

        mock_chain = MagicMock()
        mock_chain.stream.return_value = ["Halusinasi ", "tanpa bukti."]
        with patch("ingest.retrieval.ChatPromptTemplate.from_messages", return_value=MagicMock(__or__=lambda self, other: MagicMock(__or__=lambda self, other: mock_chain))):
            with patch("ingest.retrieval.rerank_chunks", side_effect=lambda query, chunks, top_k: (chunks[:top_k], 10.0, False)):
                with patch.object(config, "GEMINI_API_KEY", "fake-api-key"):
                    query = Query.objects.create(
                        user=self.user,
                        query_title="Apa itu PBL?",
                        query_text="Apa itu PBL?",
                    )
                    events = list(stream_rag_query(query.id, "Apa itu PBL?", top_k=2))
                    error_events = [e for e in events if e.get("type") == "error"]
                    self.assertTrue(len(error_events) > 0)
                    self.assertIn("tidak dapat diverifikasi", error_events[0]["message"])
                    query.refresh_from_db()
                    self.assertEqual(query.status, Query.Status.FAILED)

    def test_build_llm(self):
        from ingest.retrieval import _build_llm
        llm = _build_llm()
        self.assertEqual(llm.model, config.GEMINI_MODEL)


# ─────────────────────────────────────────────────────────────────────────────
# 4b. Pencatatan token aktual dari LLM
# ─────────────────────────────────────────────────────────────────────────────

class TokenUsageRecordingTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="token_usage@example.com",
            username="token_usage",
            password="testpass123",
            role=User.Role.MAHASISWA,
        )
        self.doc = DocumentModel.objects.create(
            user=self.user,
            document_name="Modul.pdf",
            path_file="/path/modul.pdf",
            file_type="pdf",
            size=2048,
            status=DocumentModel.Status.INDEXED,
        )
        self.chunks = [
            Chunk.objects.create(
                document=self.doc,
                chunk_text="Bab 1: Pendahuluan.",
                page=1,
                embedding=get_mock_1024d_embedding(0.1),
            ),
            Chunk.objects.create(
                document=self.doc,
                chunk_text="Bab 2: Evaluasi.",
                page=2,
                embedding=get_mock_1024d_embedding(0.2),
            ),
        ]

    def _create_query(self) -> Query:
        return Query.objects.create(
            user=self.user,
            query_title="Apa isi modul?",
            query_text="Apa isi modul?",
        )

    @patch("ingest.retrieval.get_embeddings")
    @patch("ingest.retrieval._build_llm")
    @patch("ingest.retrieval.check_groundedness", return_value=True)
    def test_run_rag_query_mencatat_token_aktual_dari_llm(
        self, mock_groundedness, mock_build_llm, mock_get_embeddings
    ):
        mock_get_embeddings.return_value.embed_query.return_value = get_mock_1024d_embedding(0.1)
        usage = {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150}
        mock_build_llm.return_value = _UsageChatModel(responses=[("Jawaban dari modul.", usage)])

        with patch("ingest.retrieval.rerank_chunks", side_effect=lambda query, chunks, top_k: (chunks[:top_k], 10.0, False)):
            with patch.object(config, "GEMINI_API_KEY", "fake-api-key"):
                with patch.object(config, "GROUNDEDNESS_ENABLED", False):
                    query = self._create_query()
                    result = run_rag_query(query.id, "Apa isi modul?", top_k=2)

        self.assertTrue(result["success"])
        recorded = UserTokenUsage.objects.get(user=self.user, date=timezone.localdate())
        self.assertEqual(recorded.input_tokens, 120)
        self.assertEqual(recorded.output_tokens, 30)
        self.assertEqual(recorded.total_tokens, 150)

    @patch("ingest.retrieval.get_embeddings")
    @patch("ingest.retrieval._build_llm")
    @patch("ingest.retrieval.check_groundedness", return_value=True)
    def test_run_rag_query_fallback_estimasi_saat_usage_tidak_ada(
        self, mock_groundedness, mock_build_llm, mock_get_embeddings
    ):
        mock_get_embeddings.return_value.embed_query.return_value = get_mock_1024d_embedding(0.1)
        mock_build_llm.return_value = _UsageChatModel(responses=[("Jawaban dari modul.", None)])

        with patch("ingest.retrieval.rerank_chunks", side_effect=lambda query, chunks, top_k: (chunks[:top_k], 10.0, False)):
            with patch.object(config, "GEMINI_API_KEY", "fake-api-key"):
                with patch.object(config, "GROUNDEDNESS_ENABLED", False):
                    with self.assertLogs("monitoring.token_usage", level="WARNING") as logs:
                        query = self._create_query()
                        run_rag_query(query.id, "Apa isi modul?", top_k=2)

        context = _format_context(self.chunks)
        expected_input = estimate_tokens(f"{config.RAG_SYSTEM_PROMPT}\n{context}\nApa isi modul?")
        expected_output = estimate_tokens("Jawaban dari modul.")
        recorded = UserTokenUsage.objects.get(user=self.user, date=timezone.localdate())
        self.assertEqual(recorded.input_tokens, expected_input)
        self.assertEqual(recorded.output_tokens, expected_output)
        self.assertTrue(any("using local estimate" in m.lower() for m in logs.output))

    @patch("ingest.retrieval.get_embeddings")
    @patch("ingest.retrieval._build_llm")
    @patch("ingest.retrieval.check_groundedness", return_value=True)
    def test_stream_rag_query_mencatat_token_aktual_dari_llm(
        self, mock_groundedness, mock_build_llm, mock_get_embeddings
    ):
        mock_get_embeddings.return_value.embed_query.return_value = get_mock_1024d_embedding(0.1)
        usage = {"input_tokens": 200, "output_tokens": 45, "total_tokens": 245}
        mock_build_llm.return_value = _UsageChatModel(responses=[("Jawaban streaming.", usage)])

        with patch("ingest.retrieval.rerank_chunks", side_effect=lambda query, chunks, top_k: (chunks[:top_k], 10.0, False)):
            with patch.object(config, "GEMINI_API_KEY", "fake-api-key"):
                with patch.object(config, "GROUNDEDNESS_ENABLED", False):
                    query = self._create_query()
                    events = list(stream_rag_query(query.id, "Apa isi modul?", top_k=2))

        self.assertTrue(any(event.get("type") == "done" for event in events))
        recorded = UserTokenUsage.objects.get(user=self.user, date=timezone.localdate())
        self.assertEqual((recorded.input_tokens, recorded.output_tokens), (200, 45))

    @patch("ingest.retrieval.get_embeddings")
    @patch("ingest.retrieval._build_llm")
    def test_token_groundedness_check_juga_terhitung(
        self, mock_build_llm, mock_get_embeddings
    ):
        mock_get_embeddings.return_value.embed_query.return_value = get_mock_1024d_embedding(0.1)
        answer_usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
        verdict_usage = {"input_tokens": 50, "output_tokens": 5, "total_tokens": 55}
        mock_build_llm.return_value = _UsageChatModel(responses=[
            ("Jawaban valid.", answer_usage),
            ("YES", verdict_usage),
        ])

        with patch("ingest.retrieval.rerank_chunks", side_effect=lambda query, chunks, top_k: (chunks[:top_k], 10.0, False)):
            with patch.object(config, "GEMINI_API_KEY", "fake-api-key"):
                query = self._create_query()
                result = run_rag_query(query.id, "Apa isi modul?", top_k=2)

        self.assertTrue(result["success"])
        recorded = UserTokenUsage.objects.get(user=self.user, date=timezone.localdate())
        self.assertEqual(recorded.input_tokens, 150)
        self.assertEqual(recorded.output_tokens, 25)


