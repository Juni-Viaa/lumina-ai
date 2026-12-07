"""
retrieval.py — pgvector similarity search + sparse FTS search + RRF fusion + BGE reranking + RAG generation
(LUMINA-9, LUMINA-10, LUMINA-11).

Native pgvector similarity search on the `chunks.embedding` column (dense),
PostgreSQL FTS on the `chunks.search_vector` column (sparse), Reciprocal Rank
Fusion (RRF k=60) to merge top 20 candidates, and BGE Reranker v2 M3 to produce
the top 7 chunks for the LLM context.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from django.contrib.postgres.search import SearchQuery
from django.db import transaction
from django.db.models import F, FloatField, Func, Q

from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import StrOutputParser

from core.models import Answer, Chunk, Document as DocumentModel, History, Query
from monitoring.services import estimate_tokens, record_request_log, record_token_usage
from monitoring.token_usage import (
    UsageCaptureCallback,
    add_token_counts,
    resolve_token_counts,
)
from . import config
from .reranker import rerank_chunks
from .services import get_embeddings

logger = logging.getLogger(__name__)

# FTS config harus SAMA dengan config saat search_vector dibuat di
# ingest/services.py (`pg_catalog.simple`). Memakai default `english` membuat
# stemmer Inggris mengubah kata Indonesia (mis. "Tugas" -> "tuga"), sehingga
# query tidak pernah cocok dengan tsvector.
SPARSE_FTS_CONFIG = "pg_catalog.simple"

# Kata fungsi yang dibuang pada fallback OR agar tidak mendominasi ts_rank.
_SPARSE_STOPWORDS = frozenset({
    "apa", "apakah", "bagaimana", "berapa", "kapan", "mana", "siapa", "mengapa",
    "yang", "dan", "atau", "di", "ke", "dari", "dengan", "untuk", "pada", "oleh",
    "adalah", "ini", "itu", "saja", "semua", "harus", "dapat", "akan", "sudah",
    "telah", "juga", "dalam", "setelah", "sebelum", "saat", "bagi", "atas",
})


class RagPipelineError(Exception):
    """Kesalahan yang terjadi di dalam pipeline RAG.

    `user_message` adalah pesan Bahasa Indonesia yang aman ditampilkan ke user,
    sedangkan detail teknis tetap dicatat lewat logger (English).
    """

    def __init__(self, user_message: str, http_status: int = 500):
        super().__init__(user_message)
        self.user_message = user_message
        self.http_status = http_status


def _similarity_search(
    question_vector: list[float], top_k: int, user_id: int | None = None
) -> list[Chunk]:
    """
    Native pgvector similarity search (cosine distance) over chunks.embedding.
    Returns the top-k Chunk objects ordered by similarity.

    Metadata filtering WAJIB (kontrol keamanan):
    - Chunk dibatasi ke dokumen milik user yang bertanya ATAU dokumen yang
      diunggah oleh admin/staff (diperlakukan sebagai knowledge base bersama).
    - Hanya dokumen dengan status `indexed` yang dipertimbangkan.
    """
    from pgvector.django import CosineDistance

    qs = Chunk.objects.filter(embedding__isnull=False, deleted_at__isnull=True).select_related("document")
    if user_id is not None:
        qs = qs.filter(
            Q(document__user_id=user_id) | Q(document__user__role="admin")
        )
    qs = (
        qs.filter(document__status=DocumentModel.Status.INDEXED, document__deleted_at__isnull=True)
        .annotate(distance=CosineDistance("embedding", question_vector))
        .order_by("distance")[:top_k]
    )
    return list(qs)

def _sparse_search(
    query_text: str, top_k: int, user_id: int | None = None
) -> list[Chunk]:
    """
    PostgreSQL Full-Text Search (sparse retrieval) over chunks.search_vector.
    Returns the top-k Chunk objects ordered by ts_rank relevance score.

    Metadata filtering WAJIB (kontrol keamanan):
    - Chunk dibatasi ke dokumen milik user yang bertanya ATAU dokumen yang
      diunggah oleh admin/staff (diperlakukan sebagai knowledge base bersama).
    - Hanya dokumen dengan status `indexed` yang dipertimbangkan.
    - Chunk yang sudah soft-deleted diabaikan.
    """
    qs = (
        Chunk.objects
        .filter(search_vector__isnull=False, deleted_at__isnull=True)
        .select_related("document")
    )
    if user_id is not None:
        qs = qs.filter(
            Q(document__user_id=user_id) | Q(document__user__role="admin")
        )
    qs = qs.filter(
        document__status=DocumentModel.Status.INDEXED,
        document__deleted_at__isnull=True,
    )

    def _search(search_query: SearchQuery) -> list[Chunk]:
        # Panggil ts_rank langsung. SearchRank bawaan Django mengubah
        # search_vector menjadi teks lalu to_tsvector(config default
        # `english`), sehingga skor kata Indonesia menjadi 0.
        rank = Func(
            F("search_vector"),
            search_query,
            function="ts_rank",
            output_field=FloatField(),
        )
        return list(
            qs.filter(search_vector=search_query)
            .annotate(rank=rank)
            .order_by("-rank")[:top_k]
        )

    search_query = SearchQuery(
        query_text, search_type="plain", config=SPARSE_FTS_CONFIG
    )
    results = _search(search_query)
    if results:
        return results

    # Kalimat tanya panjang terlalu ketat karena plain tsquery meng-AND-kan
    # semua term. Fallback: OR-kan term bermakna agar sparse tetap memberi
    # kandidat, tanpa melonggarkan filter metadata/akses di atas.
    terms = [
        term
        for term in re.findall(r"[^\W_]+", query_text.lower(), flags=re.UNICODE)
        if len(term) >= 3 and term not in _SPARSE_STOPWORDS
    ]
    if not terms:
        return []

    or_query = SearchQuery(
        " | ".join(f'"{term}"' for term in terms),
        search_type="raw",
        config=SPARSE_FTS_CONFIG,
    )
    fallback_results = _search(or_query)
    logger.info(
        "Sparse strict query returned no match; OR fallback with %d terms "
        "returned %d chunks",
        len(terms),
        len(fallback_results),
    )
    return fallback_results


def _rrf_fusion(
    dense_results: list[Chunk],
    sparse_results: list[Chunk],
    k: int = config.RRF_K,
    top_k: int = config.TOP_K,
) -> list[Chunk]:
    """
    Reciprocal Rank Fusion (RRF) untuk menggabungkan hasil Dense (pgvector) dan Sparse (PostgreSQL FTS).
    Formula: RRF_Score(d) = sum(1 / (k + rank_i(d)))

    Setiap chunk yang dikembalikan akan memiliki atribut `rrf_score` yang menyimpan nilai RRF score.
    """
    scores: dict[int, float] = {}
    chunk_map: dict[int, Chunk] = {}

    for rank, chunk in enumerate(dense_results, start=1):
        chunk_map[chunk.id] = chunk
        scores[chunk.id] = scores.get(chunk.id, 0.0) + (1.0 / (k + rank))

    for rank, chunk in enumerate(sparse_results, start=1):
        chunk_map[chunk.id] = chunk
        scores[chunk.id] = scores.get(chunk.id, 0.0) + (1.0 / (k + rank))

    sorted_chunk_ids = sorted(scores.keys(), key=lambda cid: scores[cid], reverse=True)

    top_chunks = []
    for cid in sorted_chunk_ids[:top_k]:
        chunk = chunk_map[cid]
        chunk.rrf_score = scores[cid]
        top_chunks.append(chunk)

    return top_chunks


def _expand_visual_pairs(chunks: list[Chunk], user_id: int) -> list[Chunk]:
    """Include the OCR/Vision counterpart for a retrieved image, within user scope."""
    expanded = list(chunks)
    seen_ids = {chunk.id for chunk in chunks}
    seen_pairs: set[tuple[int, str, str]] = set()
    for chunk in chunks:
        metadata = chunk.metadata or {}
        source_type = metadata.get("source_type")
        image_ref = metadata.get("image_ref")
        if source_type not in {"ocr", "vision"} or not isinstance(image_ref, str):
            continue
        counterpart = "vision" if source_type == "ocr" else "ocr"
        pair = (chunk.document_id, image_ref, counterpart)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        siblings = Chunk.objects.filter(
            document_id=chunk.document_id,
            document__status=DocumentModel.Status.INDEXED,
            document__deleted_at__isnull=True,
            metadata__image_ref=image_ref,
            metadata__source_type=counterpart,
            deleted_at__isnull=True,
        ).filter(
            Q(document__user_id=user_id) | Q(document__user__role="admin")
        ).select_related("document")[:2]
        for sibling in siblings:
            if sibling.id not in seen_ids:
                expanded.append(sibling)
                seen_ids.add(sibling.id)
    return expanded


def _format_context(chunks: list[Chunk]) -> str:
    """Format retrieved chunks into the context block for the LLM prompt."""
    parts = []
    for i, chunk in enumerate(chunks, 1):
        source = chunk.document.document_name
        page = chunk.page
        loc = source + (f", hal. {int(page)}" if page is not None else "")
        metadata = chunk.metadata or {}
        if page is None and metadata.get("section") is not None:
            loc += f", bagian {int(metadata['section']) + 1}"
        origin = {
            "document_text": "teks dokumen",
            "ocr": "OCR",
            "vision": "Gemini Vision",
        }.get(metadata.get("source_type"), "asal belum tercatat")
        if metadata.get("image_ref"):
            origin += f", gambar {metadata['image_ref']}"
        if metadata.get("source_type") == "ocr" and metadata.get("ocr_confidence") is not None:
            origin += f", keyakinan OCR {metadata['ocr_confidence']:.2f}"
        header = f"[Excerpt {i} — {loc}; asal: {origin}]"
        parts.append(f"{header}\n{chunk.chunk_text}")
    return "\n\n---\n\n".join(parts)



def _build_llm(streaming: bool = False) -> ChatGoogleGenerativeAI:
    return ChatGoogleGenerativeAI(
        model=config.GEMINI_MODEL,
        google_api_key=config.GEMINI_API_KEY,
        temperature=config.GEMINI_TEMPERATURE,
        max_output_tokens=config.GEMINI_MAX_TOKENS,
        streaming=streaming,
    )


def _is_transient_llm_error(exc: BaseException) -> bool:
    """Return True for connection failures and retryable upstream responses."""
    transient_error_names = {
        "ConnectError",
        "ConnectTimeout",
        "ReadError",
        "ReadTimeout",
        "RemoteProtocolError",
    }
    current: BaseException | None = exc
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if current.__class__.__name__ in transient_error_names:
            return True

        status_code = getattr(current, "status_code", None)
        try:
            if status_code is not None and int(status_code) >= 500:
                return True
        except (TypeError, ValueError):
            pass

        current = current.__cause__ or current.__context__
    return False


def _invoke_llm_with_retry(
    chain: Any,
    payload: dict[str, str],
    capture: UsageCaptureCallback | None = None,
) -> str:
    """Invoke Gemini and retry once for transient transport failures.

    `capture` (bila diberikan) menangkap usage_metadata dari response LLM
    supaya jumlah token aktual bisa dicatat, bukan hanya estimasi lokal.
    """
    invoke_kwargs = {"config": {"callbacks": [capture]}} if capture else {}
    for attempt in range(1, config.GEMINI_MAX_ATTEMPTS + 1):
        try:
            return chain.invoke(payload, **invoke_kwargs)
        except Exception as exc:
            if (
                attempt >= config.GEMINI_MAX_ATTEMPTS
                or not _is_transient_llm_error(exc)
            ):
                raise
            logger.warning(
                "Transient LLM error on attempt %s/%s; retrying in %.1fs: %s",
                attempt,
                config.GEMINI_MAX_ATTEMPTS,
                config.GEMINI_RETRY_DELAY_SECONDS,
                exc,
            )
            time.sleep(config.GEMINI_RETRY_DELAY_SECONDS)

    raise RuntimeError("LLM invocation exhausted without a result")


def _stream_with_usage(
    chain: Any,
    payload: dict[str, str],
    capture: UsageCaptureCallback,
):
    """Stream Gemini sambil menangkap usage_metadata dari chunk terakhir."""
    return chain.stream(payload, config={"callbacks": [capture]})


def _save_answer(query: Query, answer_text: str, sources: list[dict]) -> int:
    """Persist the answer and link it to the query via History."""
    with transaction.atomic():
        answer = Answer.objects.create(
            query=query,
            answer_text=answer_text,
            sources=sources,
        )
        History.objects.create(
            user=query.user,
            query=query,
            answer=answer,
        )
    return answer.id


def check_groundedness(
    answer_text: str,
    context: str,
    capture: UsageCaptureCallback | None = None,
) -> bool:
    """Verifikasi apakah klaim dalam jawaban didukung oleh konteks dokumen (AGENTS.md §4.10)."""
    if not config.GROUNDEDNESS_ENABLED:
        return True
    if not (answer_text or "").strip() or not (context or "").strip():
        return False

    # ponytail: binary YES/NO check via LLM. Upgrade to claim-level NLI model if hallucination edge cases need granular scoring.
    prompt = ChatPromptTemplate.from_messages([
        ("system", config.GROUNDEDNESS_SYSTEM_PROMPT),
        ("human", "KONTEKS:\n{context}\n\nJAWABAN:\n{answer}"),
    ])
    chain = prompt | _build_llm() | StrOutputParser()
    try:
        verdict = _invoke_llm_with_retry(
            chain, {"context": context, "answer": answer_text}, capture=capture
        )
        is_grounded = verdict.strip().upper().startswith("YES")
        if not is_grounded:
            logger.warning("Groundedness check failed. LLM verdict: %s", verdict.strip())
        return is_grounded
    except Exception:
        logger.exception("Groundedness verification failed due to LLM invocation error")
        return False


def _run_hybrid_search(
    question_vector: list[float],
    question: str,
    user_id: int,
    dense_top_k: int,
    sparse_top_k: int,
    rrf_k: int,
    reranker_input_k: int,
) -> list[Chunk]:
    """Jalankan hybrid retrieval (dense pgvector + sparse PostgreSQL FTS) dan RRF fusion."""
    dense_chunks = _similarity_search(question_vector, dense_top_k, user_id=user_id)
    sparse_chunks = _sparse_search(question, sparse_top_k, user_id=user_id)
    return _rrf_fusion(dense_chunks, sparse_chunks, k=rrf_k, top_k=reranker_input_k)


def _build_rag_chain(streaming: bool = False):
    """Buat LangChain runnable chain untuk RAG dengan prompt baku Lumina."""
    llm = _build_llm(streaming=streaming)
    prompt = ChatPromptTemplate.from_messages([
        ("system", config.RAG_SYSTEM_PROMPT),
        ("human", "{question}"),
    ])
    return prompt | llm | StrOutputParser()


def _format_sources(chunks: list[Chunk]) -> list[dict[str, Any]]:
    """Format daftar chunk dokumen yang terambil menjadi daftar sumber sitasi terstruktur."""
    return [
        {
            "source": chunk.document.document_name,
            "page": chunk.page,
            "score": round(float(chunk.rerank_score), 6) if hasattr(chunk, "rerank_score") else (
                round(float(chunk.rrf_score), 6) if hasattr(chunk, "rrf_score") else (
                    round(float(1.0 - chunk.distance), 4) if hasattr(chunk, "distance") else None
                )
            ),
            "excerpt": chunk.chunk_text[:200],
            "source_type": (chunk.metadata or {}).get("source_type"),
            "image_ref": (chunk.metadata or {}).get("image_ref"),
            "ocr_confidence": (chunk.metadata or {}).get("ocr_confidence"),
        }
        for chunk in chunks
    ]


def _record_query_metrics(
    query: Query,
    context: str,
    question: str,
    answer_text: str,
    endpoint: str,
    elapsed_ms: int,
    answer_usage: dict[str, Any] | None = None,
    groundedness_usage: dict[str, Any] | None = None,
) -> None:
    """Catat penggunaan token dan log request untuk analitik kuota & performa.

    Jumlah token diambil dari usage_metadata LLM (jawaban + groundedness check).
    Estimasi lokal dipakai hanya sebagai fallback saat metadata tidak ada.
    """
    answer_counts = resolve_token_counts(
        answer_usage,
        estimate_tokens(f"{config.RAG_SYSTEM_PROMPT}\n{context}\n{question}"),
        estimate_tokens(answer_text),
        label="answer",
    )
    counts = [answer_counts]
    if config.GROUNDEDNESS_ENABLED:
        counts.append(resolve_token_counts(
            groundedness_usage,
            estimate_tokens(
                f"{config.GROUNDEDNESS_SYSTEM_PROMPT}\n{context}\n{answer_text}"
            ),
            estimate_tokens("YES"),
            label="groundedness",
        ))
    total = add_token_counts(*counts)
    logger.info(
        "Recorded token usage for query %s: input=%s output=%s source=%s",
        query.id,
        total.input_tokens,
        total.output_tokens,
        total.source,
    )

    record_token_usage(
        query.user,
        input_tokens=total.input_tokens,
        output_tokens=total.output_tokens,
    )
    record_request_log(
        user=query.user,
        endpoint=endpoint,
        query=query,
        input_tokens=total.input_tokens,
        output_tokens=total.output_tokens,
        status_code=200,
        response_time_ms=elapsed_ms,
    )


def run_rag_query(query_id: int, question: str, top_k: int | None = None) -> dict[str, Any]:
    """
    Run the full RAG pipeline for a user question:
    embed question → hybrid search (dense + sparse) → RRF fusion (top 20) →
    BGE Reranker v2 M3 (top 7) → build context → Gemini → save.

    Returns a dict with answer, sources, response_time_ms, and answer_id.
    Raises RagPipelineError dengan pesan Bahasa Indonesia bila pipeline gagal.
    """
    top_k = top_k or config.TOP_K
    dense_top_k = config.DENSE_TOP_K
    sparse_top_k = config.SPARSE_TOP_K
    reranker_input_k = config.RERANKER_INPUT_K
    rrf_k = config.RRF_K

    try:
        query = Query.objects.get(pk=query_id)
    except Query.DoesNotExist:
        raise RagPipelineError("Pertanyaan tidak ditemukan.", http_status=404)

    if not config.GEMINI_API_KEY:
        logger.error("GEMINI_API_KEY is not set")
        raise RagPipelineError(
            "Server belum dikonfigurasi untuk menghasilkan jawaban "
            "(API key LLM belum tersedia). Hubungi administrator.",
            http_status=503,
        )

    start = time.time()

    # 1. Embed the question with E5 query prefix
    query.current_step = "embedding"
    query.save(update_fields=["current_step", "updated_at"])
    embeddings = get_embeddings()
    question_vector = embeddings.embed_query(f"query: {question}")

    # 2. Hybrid search (Dense pgvector + Sparse PostgreSQL FTS) + RRF Fusion (Top 20 candidates)
    query.current_step = "similarity_search"
    query.save(update_fields=["current_step", "updated_at"])
    candidate_chunks = _run_hybrid_search(
        question_vector, question, query.user_id, dense_top_k, sparse_top_k, rrf_k, reranker_input_k
    )

    if not candidate_chunks:
        raise RagPipelineError(
            "Belum ada dokumen terindeks yang bisa dijadikan sumber jawaban. "
            "Silakan unggah dokumen terlebih dahulu atau tunggu proses "
            "pengindeksan selesai.",
            http_status=409,
        )

    # 3. Rerank candidate chunks with BGE Reranker v2 M3 (Top 20 -> Top 7)
    query.current_step = "reranking"
    query.save(update_fields=["current_step", "updated_at"])
    chunks, rerank_ms, fallback_used = rerank_chunks(
        query=question,
        chunks=candidate_chunks,
        top_k=top_k,
    )
    logger.info(
        "Reranking completed for query %s: %d chunks selected in %.2f ms (fallback: %s)",
        query_id,
        len(chunks),
        rerank_ms,
        fallback_used,
    )

    chunks = _expand_visual_pairs(chunks, user_id=query.user_id)

    # 4. Build context
    query.current_step = "context"
    query.save(update_fields=["current_step", "updated_at"])
    context = _format_context(chunks)

    # 5. Generate answer with Gemini
    query.current_step = "generate"
    query.save(update_fields=["current_step", "updated_at"])

    chain = _build_rag_chain(streaming=False)
    answer_capture = UsageCaptureCallback()
    try:
        answer_text = _invoke_llm_with_retry(
            chain, {"context": context, "question": question}, capture=answer_capture
        )
    except Exception as exc:
        logger.exception("LLM generation failed")
        raise RagPipelineError(
            "Gagal menghasilkan jawaban saat ini. Silakan coba beberapa saat lagi.",
            http_status=502,
        ) from exc

    if not (answer_text or "").strip():
        logger.warning("LLM returned an empty answer for query %s", query_id)
        raise RagPipelineError(
            "Jawaban tidak dapat dibuat untuk pertanyaan ini. "
            "Silakan coba ulangi pertanyaan Anda.",
            http_status=502,
        )

    # 5.5. Groundedness check
    query.current_step = "groundedness_check"
    query.save(update_fields=["current_step", "updated_at"])
    groundedness_capture = UsageCaptureCallback()
    if not check_groundedness(answer_text, context, capture=groundedness_capture):
        logger.warning("Groundedness check failed for query %s", query_id)
        raise RagPipelineError(
            "Jawaban yang dihasilkan tidak dapat diverifikasi terhadap dokumen yang tersedia. "
            "Silakan coba ajukan pertanyaan dengan cara lain.",
            http_status=422,
        )

    elapsed = round((time.time() - start) * 1000)

    # 6. Build sources from the retrieved chunks
    sources = _format_sources(chunks)

    # 7. Persist answer + history, update query status
    answer_id = _save_answer(query, answer_text, sources)
    query.status = Query.Status.ANSWERED
    query.response_time_ms = elapsed
    query.current_step = "done"
    query.save(update_fields=["status", "response_time_ms", "current_step", "updated_at"])

    # 8. Record token usage & request log
    _record_query_metrics(
        query,
        context,
        question,
        answer_text,
        "/api/ask/",
        elapsed,
        answer_usage=answer_capture.usage_metadata,
        groundedness_usage=groundedness_capture.usage_metadata,
    )

    return {
        "success": True,
        "query_id": query_id,
        "answer_id": answer_id,
        "answer": answer_text,
        "response_time_ms": elapsed,
        "sources": sources,
    }


def _is_query_stopped(query_id: int) -> bool:
    # ponytail: direct DB check. Upgrade to Redis key if DB query per chunk adds noticeable latency.
    return Query.objects.filter(pk=query_id, status=Query.Status.STOPPED).exists()


def stream_rag_query(query_id: int, question: str, top_k: int | None = None):
    """
    Generator that executes the RAG pipeline step-by-step and yields progress events,
    tokens, and final answer with sources.
    """
    top_k = top_k or config.TOP_K
    dense_top_k = config.DENSE_TOP_K
    sparse_top_k = config.SPARSE_TOP_K
    reranker_input_k = config.RERANKER_INPUT_K
    rrf_k = config.RRF_K

    try:
        query = Query.objects.get(pk=query_id)
    except Query.DoesNotExist:
        yield {"type": "error", "message": "Pertanyaan tidak ditemukan."}
        return

    if not config.GEMINI_API_KEY:
        logger.error("GEMINI_API_KEY is not set")
        yield {
            "type": "error",
            "message": "Server belum dikonfigurasi untuk menghasilkan jawaban (API key LLM belum tersedia).",
        }
        return

    start = time.time()

    if _is_query_stopped(query_id):
        return

    # 1. Embed query
    yield {"type": "step", "step": "embedding", "message": "Embedding query..."}
    query.current_step = "embedding"
    query.save(update_fields=["current_step", "updated_at"])
    try:
        embeddings = get_embeddings()
        question_vector = embeddings.embed_query(f"query: {question}")
    except Exception as exc:
        logger.exception("Embedding failed")
        yield {"type": "error", "message": "Gagal memproses embedding pertanyaan."}
        return

    if _is_query_stopped(query_id):
        return

    # 2. Hybrid search (Dense pgvector + Sparse PostgreSQL FTS) + RRF Fusion
    yield {"type": "step", "step": "retrieval", "message": "Retrieve context..."}
    query.current_step = "similarity_search"
    query.save(update_fields=["current_step", "updated_at"])
    try:
        candidate_chunks = _run_hybrid_search(
            question_vector, question, query.user_id, dense_top_k, sparse_top_k, rrf_k, reranker_input_k
        )
    except Exception as exc:
        logger.exception("Retrieval search failed")
        yield {"type": "error", "message": "Gagal melakukan pencarian dokumen."}
        return

    if not candidate_chunks:
        yield {
            "type": "error",
            "message": "Belum ada dokumen terindeks yang bisa dijadikan sumber jawaban. Silakan unggah dokumen terlebih dahulu.",
        }
        return

    if _is_query_stopped(query_id):
        return

    # 3. Rerank candidate chunks with BGE Reranker v2 M3
    yield {"type": "step", "step": "reranking", "message": "Reranking context..."}
    query.current_step = "reranking"
    query.save(update_fields=["current_step", "updated_at"])
    try:
        chunks, rerank_ms, fallback_used = rerank_chunks(
            query=question,
            chunks=candidate_chunks,
            top_k=top_k,
        )
        chunks = _expand_visual_pairs(chunks, user_id=query.user_id)
    except Exception as exc:
        logger.exception("Reranker failed")
        chunks = candidate_chunks[:top_k]

    if _is_query_stopped(query_id):
        return

    # 4. Build context
    query.current_step = "context"
    query.save(update_fields=["current_step", "updated_at"])
    context = _format_context(chunks)

    if _is_query_stopped(query_id):
        return

    # 5. Generate answer with Gemini
    yield {"type": "step", "step": "generating", "message": "AI generating answer..."}
    query.current_step = "generate"
    query.save(update_fields=["current_step", "updated_at"])

    chain = _build_rag_chain(streaming=True)
    answer_capture = UsageCaptureCallback()

    answer_text = ""
    try:
        for chunk in _stream_with_usage(
            chain, {"context": context, "question": question}, answer_capture
        ):
            if _is_query_stopped(query_id):
                logger.info("Stream interrupted by stop for query %s", query_id)
                return
            if chunk:
                answer_text += chunk
                yield {"type": "token", "token": chunk}
    except Exception as exc:
        if _is_query_stopped(query_id):
            return
        logger.warning("Streaming LLM failed, trying non-streaming invoke: %s", exc)
        try:
            answer_text = _invoke_llm_with_retry(
                chain,
                {"context": context, "question": question},
                capture=answer_capture,
            )
            if _is_query_stopped(query_id):
                return
            yield {"type": "token", "token": answer_text}
        except Exception as retry_exc:
            if _is_query_stopped(query_id):
                return
            logger.exception("LLM generation failed completely")
            yield {"type": "error", "message": "Gagal menghasilkan jawaban. Silakan coba lagi."}
            return

    if _is_query_stopped(query_id):
        return

    if not (answer_text or "").strip():
        yield {"type": "error", "message": "Jawaban tidak dapat dibuat untuk pertanyaan ini."}
        return

    # 5.5. Groundedness check
    yield {"type": "step", "step": "groundedness_check", "message": "Verifikasi faktual..."}
    query.current_step = "groundedness_check"
    query.save(update_fields=["current_step", "updated_at"])
    groundedness_capture = UsageCaptureCallback()
    if not check_groundedness(answer_text, context, capture=groundedness_capture):
        logger.warning("Groundedness check failed for query %s in stream", query_id)
        query.status = Query.Status.FAILED
        query.current_step = "error"
        query.save(update_fields=["status", "current_step", "updated_at"])
        History.objects.get_or_create(user=query.user, conversation=query.conversation, query=query)
        yield {
            "type": "error",
            "message": "Jawaban yang dihasilkan tidak dapat diverifikasi terhadap dokumen yang tersedia.",
        }
        return

    elapsed = round((time.time() - start) * 1000)

    # 6. Format sources
    sources = _format_sources(chunks)

    if _is_query_stopped(query_id):
        return

    # 7. Persist answer + history
    answer_id = _save_answer(query, answer_text, sources)
    query.status = Query.Status.ANSWERED
    query.response_time_ms = elapsed
    query.current_step = "done"
    query.save(update_fields=["status", "response_time_ms", "current_step", "updated_at"])

    # 8. Record token usage & request log
    _record_query_metrics(
        query,
        context,
        question,
        answer_text,
        "/api/ask/stream/",
        elapsed,
        answer_usage=answer_capture.usage_metadata,
        groundedness_usage=groundedness_capture.usage_metadata,
    )

    yield {
        "type": "done",
        "data": {
            "success": True,
            "query_id": query_id,
            "answer_id": answer_id,
            "answer": answer_text,
            "response_time_ms": elapsed,
            "sources": sources,
        },
    }