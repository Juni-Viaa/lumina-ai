"""
pengujian_retrieval.py — Pipeline pengujian retrieval lengkap untuk SATU query.

Merekam hasil tiap tahap retrieval ke dalam satu berkas spreadsheet
("Implementasi retrieval.csv", Excel-friendly UTF-8 BOM):

    1. Dense  : rank, cosine similarity, isi chunk
    2. Sparse : rank, ts score, isi chunk
    3. RRF    : rank di RRF, isi chunk, rank di dense, rank di sparse, rrf score
    4. Rerank : rank, score reranker, isi chunk

Tiap tahap diurutkan dari rank 1. Pipeline ini MEMANFAATKAN fungsi produksi
di `ingest.retrieval` dan `ingest.reranker` supaya hasil pengujian identik
dengan perilaku aplikasi. Timeout reranker DINONAKTIFKAN (timeout_seconds=0)
karena perangkat pengujian memiliki resource terbatas.

Cara pakai (dari folder backend/):

    python pengujian/pengujian_retrieval.py
    python pengujian/pengujian_retrieval.py --user-id 1
    python pengujian/pengujian_retrieval.py --output results/implementasi.csv

Catatan: skrip ini HANYA MENULIS hasil ke berkas; ia tidak mengubah data
database dan tidak menjalankan generasi LLM / groundedness check.
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import sys
from pathlib import Path
from typing import Any

# ── Bootstrap Django agar model & modul ingest dapat dipakai dari CLI ─────────
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "lumina.settings")

import django  # noqa: E402

django.setup()

from core.models import Chunk, Document, User  # noqa: E402
from ingest import config  # noqa: E402
from ingest.retrieval import (  # noqa: E402
    _rrf_fusion,
    _similarity_search,
    _sparse_search,
)
from ingest.reranker import rerank_chunks  # noqa: E402
from ingest.services import get_embeddings  # noqa: E402

logger = logging.getLogger(__name__)

# ── Konstanta pengujian ───────────────────────────────────────────────────────
QUERY = (
    "Kapan jadwal perkuliahan, Asesmen Tengah Semester (ATS), "
    "dan Asesmen Akhir Semester (AAS) untuk masing-masing semester?"
)
OUTPUT_FILENAME = "Implementasi retrieval.csv"

COLUMNS = [
    "Tahap",
    "Rank",
    "Cosine Similarity",
    "TS Score",
    "Rank di RRF",
    "Rank di Dense",
    "Rank di Sparse",
    "RRF Score",
    "Score Reranker",
    "Isi Chunk",
]

# Urutan tahap di berkas keluaran.
STAGE_DENSE = "Dense"
STAGE_SPARSE = "Sparse"
STAGE_RRF = "RRF"
STAGE_RERANKER = "Reranker"


def _round_or_empty(value: Any, digits: int = 6) -> float | str:
    """Format angka metrik; kembalikan string kosong bila tidak tersedia."""
    if value is None:
        return ""
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return ""


def _resolve_user_id(requested_id: int | None) -> int | None:
    """Tentukan user scope untuk metadata filtering.

    Prioritas: argumen CLI -> user (admin lebih dulu) yang memiliki dokumen
    terindeks -> None (tanpa filter user, khusus pengujian lokal).
    """
    if requested_id is not None:
        return requested_id

    indexed_docs = Document.objects.filter(
        status=Document.Status.INDEXED,
        deleted_at__isnull=True,
    )
    users = User.objects.filter(
        documents__in=indexed_docs,
    ).order_by("role", "id").distinct()

    # Urutan leksikografis menaik: "admin" < "dosen" < "mahasiswa",
    # sehingga user admin (knowledge base bersama) dipilih lebih dulu.
    user = users.first()
    if user is not None:
        logger.info("Menggunakan scope user_id=%s (%s)", user.id, user.email)
        return user.id

    logger.warning(
        "Tidak ditemukan user dengan dokumen terindeks; "
        "pengujian dijalankan tanpa filter user_id."
    )
    return None


def _collect_dense_rows(chunks: list[Chunk]) -> list[dict[str, Any]]:
    """Catat rank, cosine similarity (= 1 - cosine distance), dan isi chunk."""
    rows: list[dict[str, Any]] = []
    for rank, chunk in enumerate(chunks, start=1):
        distance = getattr(chunk, "distance", None)
        cosine_similarity = 1.0 - float(distance) if distance is not None else None
        rows.append(
            {
                "Tahap": STAGE_DENSE,
                "Rank": rank,
                "Cosine Similarity": _round_or_empty(cosine_similarity),
                "Isi Chunk": chunk.chunk_text,
            }
        )
    return rows


def _collect_sparse_rows(chunks: list[Chunk]) -> list[dict[str, Any]]:
    """Catat rank, ts score (SearchRank), dan isi chunk."""
    rows: list[dict[str, Any]] = []
    for rank, chunk in enumerate(chunks, start=1):
        rows.append(
            {
                "Tahap": STAGE_SPARSE,
                "Rank": rank,
                "TS Score": _round_or_empty(getattr(chunk, "rank", None)),
                "Isi Chunk": chunk.chunk_text,
            }
        )
    return rows


def _collect_rrf_rows(
    chunks: list[Chunk],
    dense_rank_by_id: dict[int, int],
    sparse_rank_by_id: dict[int, int],
) -> list[dict[str, Any]]:
    """Catat rank di RRF, isi chunk, rank dense/sparse asal, dan rrf score."""
    rows: list[dict[str, Any]] = []
    for rank, chunk in enumerate(chunks, start=1):
        rows.append(
            {
                "Tahap": STAGE_RRF,
                "Rank di RRF": rank,
                "Rank di Dense": dense_rank_by_id.get(chunk.id, ""),
                "Rank di Sparse": sparse_rank_by_id.get(chunk.id, ""),
                "RRF Score": _round_or_empty(getattr(chunk, "rrf_score", None)),
                "Isi Chunk": chunk.chunk_text,
            }
        )
    return rows


def _collect_reranker_rows(chunks: list[Chunk]) -> list[dict[str, Any]]:
    """Catat rank, score reranker (BGE), dan isi chunk."""
    rows: list[dict[str, Any]] = []
    for rank, chunk in enumerate(chunks, start=1):
        rows.append(
            {
                "Tahap": STAGE_RERANKER,
                "Rank": rank,
                "Score Reranker": _round_or_empty(getattr(chunk, "rerank_score", None)),
                "Isi Chunk": chunk.chunk_text,
            }
        )
    return rows


def _write_spreadsheet(rows: list[dict[str, Any]], output_path: Path) -> None:
    """Tulis hasil ke CSV berkoma dengan BOM UTF-8 (langsung terbuka di Excel)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def run_pipeline(user_id: int | None, output_path: Path) -> int:
    """Jalankan satu query lengkap: embed -> dense -> sparse -> RRF -> rerank."""
    logger.info("Menjalankan pengujian retrieval untuk query: %s", QUERY)

    # 1. Embedding query dengan prefix E5 "query: ".
    embeddings = get_embeddings()
    question_vector = embeddings.embed_query(f"query: {QUERY}")

    # 2. Dense (pgvector cosine distance) & Sparse (PostgreSQL FTS ts_rank).
    dense_chunks = _similarity_search(
        question_vector, config.DENSE_TOP_K, user_id=user_id
    )
    sparse_chunks = _sparse_search(QUERY, config.SPARSE_TOP_K, user_id=user_id)

    if not dense_chunks and not sparse_chunks:
        raise SystemExit(
            "Tidak ada chunk terindeks yang ditemukan. Pastikan dokumen sudah "
            "diunggah, berstatus 'indexed', dan user_id yang dipakai sesuai."
        )

    dense_rank_by_id = {chunk.id: rank for rank, chunk in enumerate(dense_chunks, 1)}
    sparse_rank_by_id = {chunk.id: rank for rank, chunk in enumerate(sparse_chunks, 1)}

    # 3. RRF fusion (k=config.RRF_K) -> kandidat reranker.
    rrf_chunks = _rrf_fusion(
        dense_chunks,
        sparse_chunks,
        k=config.RRF_K,
        top_k=config.RERANKER_INPUT_K,
    )

    # 4. Reranker. timeout_seconds=0 -> nonaktifkan timeout sesuai instruksi
    #    pengujian (perangkat lambat tidak boleh memicu fallback).
    reranked_chunks, rerank_ms, fallback_used = rerank_chunks(
        query=QUERY,
        chunks=rrf_chunks,
        top_k=config.TOP_K,
        timeout_seconds=0,
    )
    if fallback_used:
        logger.warning(
            "Reranker fallback terpakai (%.2f ms); kolom Score Reranker kosong.",
            rerank_ms,
        )

    # 5. Kumpulkan baris per tahap, tiap tahap sudah terurut dari rank 1.
    rows: list[dict[str, Any]] = []
    rows.extend(_collect_dense_rows(dense_chunks))
    rows.extend(_collect_sparse_rows(sparse_chunks))
    rows.extend(_collect_rrf_rows(rrf_chunks, dense_rank_by_id, sparse_rank_by_id))
    rows.extend(_collect_reranker_rows(reranked_chunks))

    _write_spreadsheet(rows, output_path)

    logger.info(
        "Selesai: dense=%d, sparse=%d, rrf=%d, reranker=%d -> %s",
        len(dense_chunks),
        len(sparse_chunks),
        len(rrf_chunks),
        len(reranked_chunks),
        output_path,
    )
    return len(rows)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Pipeline pengujian retrieval lengkap untuk satu query."
    )
    parser.add_argument(
        "--user-id",
        type=int,
        default=None,
        help="Batasi retrieval ke user ini (default: deteksi otomatis).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parent / OUTPUT_FILENAME,
        help=f"Path berkas keluaran (default: {OUTPUT_FILENAME} di folder pengujian).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = parse_args(argv)
    user_id = _resolve_user_id(args.user_id)
    total_rows = run_pipeline(user_id, args.output)
    print(f"Berhasil menyimpan {total_rows} baris ke: {args.output}")


if __name__ == "__main__":
    main()
