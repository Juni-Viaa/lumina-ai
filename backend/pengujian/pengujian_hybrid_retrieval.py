"""
pengujian_hybrid_retrieval.py — Pipeline evaluasi kualitas hybrid retrieval Lumina.

Mencakup dense retrieval (pgvector), sparse retrieval (PostgreSQL FTS),
Reciprocal Rank Fusion (RRF), serta BGE reranking. Menghitung Recall@K,
Precision@K, dan Mean Reciprocal Rank (MRR) berdasarkan dataset
questions.csv (kolom: qid, gold_doc, question, gold_page, reference).

Hasil per (qid, metode, K) ditulis ke "Pengujian Hybrid Retrieval.csv"
(Excel-friendly UTF-8 BOM). Skrip ini HANYA membaca database dan tidak
menjalankan generasi LLM / groundedness check, sehingga GEMINI_API_KEY
tidak diperlukan.

Cara pakai (dari folder backend/):

    python pengujian/pengujian_hybrid_retrieval.py
    python pengujian/pengujian_hybrid_retrieval.py --input pengujian/questions.csv --output pengujian/Pengujian Hybrid Retrieval.csv
    python pengujian/pengujian_hybrid_retrieval.py --k 1,3,5,7,10 --limit 50

Prasyarat: service PostgreSQL + pgvector dari docker-compose harus aktif
(database pengujian tidak boleh diganti ke SQLite).
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

# ── Bootstrap Django agar model & modul ingest dapat dipakai dari CLI ─────────
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "lumina.settings")

import django  # noqa: E402

django.setup()

from core.models import Document  # noqa: E402
from ingest import config  # noqa: E402
from ingest.retrieval import (  # noqa: E402
    _rrf_fusion,
    _similarity_search,
    _sparse_search,
)
from ingest.reranker import rerank_chunks  # noqa: E402
from ingest.services import get_embeddings  # noqa: E402

logger = logging.getLogger(__name__)

# ── Konstanta ─────────────────────────────────────────────────────────────────
INPUT_FILENAME = "questions.csv"
OUTPUT_FILENAME = "Pengujian Hybrid Retrieval.csv"

# Header aktual questions.csv: qid,gold_doc,question,gold_page,reference.
EXPECTED_HEADER = ["qid", "gold_doc", "question", "gold_page", "reference"]
DEFAULT_KS = [1, 3, 5, 7, 10]
METHODS = ["dense", "sparse", "rrf", "reranked"]

FIELDNAMES = [
    "qid",
    "gold_doc",
    "question",
    "gold_page",
    "reference",
    "method",
    "k",
    "retrieved_docs",
    "retrieved_pages",
    "recall_at_k",
    "precision_at_k",
    "mrr",
    "rank_first_relevant",
    "gold_page_hit",
    "fallback_used",
    "note",
]


def parse_k_values(raw: str) -> list[int]:
    """Ubah string '1,3,5,7,10' menjadi list[int]; validasi minimal 1."""
    values: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            k = int(part)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"Nilai K tidak valid: {part!r}") from exc
        if k < 1:
            raise argparse.ArgumentTypeError("K harus lebih dari nol.")
        values.append(k)
    if not values:
        raise argparse.ArgumentTypeError("Minimal satu nilai K diperlukan.")
    return values


def load_dataset(path: Path) -> list[dict[str, str]]:
    """Baca questions.csv dan validasi header. Lewati baris tidak lengkap.

    Header aktual diharapkan: qid,question,gold_doc. Kolom gold_page dan
    reference tidak tersedia di berkas sumber, sehingga diisi string kosong
    agar skema output tetap konsisten.
    """
    rows: list[dict[str, str]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError("File questions.csv kosong atau tidak memiliki header.")
        normalized = [h.strip() for h in reader.fieldnames]
        missing = [c for c in EXPECTED_HEADER if c not in normalized]
        if missing:
            raise ValueError(
                f"Header questions.csv tidak lengkap. Kolom hilang: {missing}"
            )
        for row in reader:
            qid = (row.get("qid") or "").strip()
            gold_doc = (row.get("gold_doc") or "").strip()
            question = (row.get("question") or "").strip()
            if not qid or not gold_doc or not question:
                continue  # baris tidak lengkap, abaikan
            rows.append(
                {
                    "qid": qid,
                    "gold_doc": gold_doc,
                    "question": question,
                    "gold_page": (row.get("gold_page") or "").strip(),
                    "reference": (row.get("reference") or "").strip(),
                }
            )
    return rows


def resolve_gold_documents(
    rows: list[dict[str, str]],
) -> dict[str, Any]:
    """Map nama dokumen gold -> model Document (yang indexed & aktif).

    Jika nama dokumen duplikat, pilih yang updated_at terbaru dan catat
    di log. Hanya dokumen dengan status INDEXED dan deleted_at NULL yang
    dipertimbangkan (selaras dengan metadata filtering produksi).
    """
    doc_names = {r["gold_doc"] for r in rows}
    docs = Document.objects.filter(
        document_name__in=doc_names,
        status=Document.Status.INDEXED,
        deleted_at__isnull=True,
    ).select_related("user")

    by_name: dict[str, Any] = {}
    for doc in docs:
        existing = by_name.get(doc.document_name)
        if existing is None or doc.updated_at > existing.updated_at:
            by_name[doc.document_name] = doc
    return by_name


def dedupe_chunks_by_document(chunks: list[Any]) -> list[Any]:
    """Hapus duplikat dokumen; urutan kemunculan pertama dipertahankan."""
    seen: set[str] = set()
    result: list[Any] = []
    for chunk in chunks:
        name = chunk.document.document_name
        if name not in seen:
            seen.add(name)
            result.append(chunk)
    return result


def evaluate_method(
    chunks_dedupe: list[Any],
    gold_doc_name: str,
    gold_page: str,
    k: int,
    fallback_used: bool,
    note: str,
) -> dict[str, Any]:
    """Hitung Recall@K, Precision@K, MRR untuk satu (method, K)."""
    top_k_chunks = chunks_dedupe[:k]
    retrieved_docs = [c.document.document_name for c in top_k_chunks]
    retrieved_pages = [
        str(c.page) if c.page is not None else "" for c in top_k_chunks
    ]

    relevant_docs_set = {gold_doc_name}
    hit = [d for d in retrieved_docs if d in relevant_docs_set]

    recall = len(hit) / len(relevant_docs_set) if relevant_docs_set else 0.0
    precision = len(hit) / k if k > 0 else 0.0

    # MRR: posisi pertama dokumen relevan (1-indexed), 0 jika tidak ditemukan.
    rank_first: int | None = None
    for i, doc_name in enumerate(retrieved_docs, start=1):
        if doc_name in relevant_docs_set:
            rank_first = i
            break
    mrr = 1.0 / rank_first if rank_first else 0.0

    # gold_page_hit: dokumen relevan ada di top-K dan halamannya cocok gold_page.
    # gold_page boleh berisi multiple halaman dipisah ";", contoh "2;3;4".
    gold_page_hit = False
    if gold_page:
        try:
            gold_pages = {
                int(p.strip()) for p in gold_page.split(";") if p.strip()
            }
            if gold_pages:
                for chunk in top_k_chunks:
                    if (
                        chunk.document.document_name == gold_doc_name
                        and chunk.page is not None
                        and int(chunk.page) in gold_pages
                    ):
                        gold_page_hit = True
                        break
        except (TypeError, ValueError):
            pass

    return {
        "retrieved_docs": "|".join(retrieved_docs) if retrieved_docs else "-",
        "retrieved_pages": "|".join(p for p in retrieved_pages if p) or "-",
        "recall_at_k": round(recall, 6),
        "precision_at_k": round(precision, 6),
        "mrr": round(mrr, 6),
        "rank_first_relevant": rank_first if rank_first is not None else "-",
        "gold_page_hit": gold_page_hit,
        "fallback_used": fallback_used,
        "note": note,
    }


def run_pipeline(
    input_path: Path,
    output_path: Path,
    k_values: list[int],
    limit: int | None = None,
    dense_top_k: int | None = None,
    sparse_top_k: int | None = None,
    candidate_k: int | None = None,
    reranker_timeout: float | None = None,
    skip_rerank: bool = False,
) -> int:
    """Jalankan evaluasi untuk semua qid dan tulis hasil ke CSV."""
    rows = load_dataset(input_path)
    if limit is not None:
        rows = rows[:limit]

    doc_map = resolve_gold_documents(rows)
    embeddings = get_embeddings()

    out_rows: list[dict[str, Any]] = []

    for row in rows:
        qid = row["qid"]
        gold_doc_name = row["gold_doc"]
        question = row["question"]
        gold_page = row["gold_page"]
        reference = row["reference"]

        doc = doc_map.get(gold_doc_name)
        if doc is None:
            # Gold dokumen tidak ditemukan -> semua metrik nol.
            for method in METHODS:
                for k in k_values:
                    out_rows.append(
                        {
                            "qid": qid,
                            "gold_doc": gold_doc_name,
                            "question": question,
                            "gold_page": gold_page,
                            "reference": reference,
                            "method": method,
                            "k": k,
                            "retrieved_docs": "-",
                            "retrieved_pages": "-",
                            "recall_at_k": 0.0,
                            "precision_at_k": 0.0,
                            "mrr": 0.0,
                            "rank_first_relevant": "-",
                            "gold_page_hit": False,
                            "fallback_used": False,
                            "note": "gold_doc_tidak_ditemukan",
                        }
                    )
            continue

        user_id = doc.user_id
        note_parts: list[str] = []

        # 1. Embed query dengan prefix E5 "query: ".
        vector: list[float] | None = None
        try:
            vector = embeddings.embed_query(f"query: {question}")
        except Exception as exc:  # noqa: BLE001
            logger.exception("Embedding gagal untuk qid=%s", qid)
            note_parts.append(f"embed_error:{exc}")

        # 2. Dense & Sparse retrieval.
        dense_chunks: list[Any] = []
        sparse_chunks: list[Any] = []
        rrf_chunks: list[Any] = []
        fallback_used_rrf = False

        if vector is not None:
            try:
                dense_chunks = _similarity_search(
                    vector,
                    dense_top_k or config.DENSE_TOP_K,
                    user_id=user_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Dense search gagal untuk qid=%s", qid)
                note_parts.append(f"dense_error:{exc}")

            try:
                sparse_chunks = _sparse_search(
                    question,
                    sparse_top_k or config.SPARSE_TOP_K,
                    user_id=user_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Sparse search gagal untuk qid=%s", qid)
                note_parts.append(f"sparse_error:{exc}")

            try:
                rrf_chunks = _rrf_fusion(
                    dense_chunks,
                    sparse_chunks,
                    k=config.RRF_K,
                    top_k=candidate_k or max(
                        config.DENSE_TOP_K, config.SPARSE_TOP_K
                    ),
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("RRF fusion gagal untuk qid=%s", qid)
                note_parts.append(f"rrf_error:{exc}")

        # 3. Reranking terhadap kandidat RRF.
        reranked_chunks: list[Any] = []
        fallback_used_rerank = False
        if skip_rerank:
            logger.info("Melewati reranker untuk qid=%s (--skip-rerank aktif)", qid)
        else:
            try:
                if rrf_chunks:
                    reranked_chunks, _rerank_ms, fallback_used_rerank = rerank_chunks(
                        query=question,
                        chunks=rrf_chunks,
                        top_k=len(rrf_chunks),
                        timeout_seconds=reranker_timeout,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Reranker gagal untuk qid=%s", qid)
                note_parts.append(f"rerank_error:{exc}")

        method_data = {
            "dense": {
                "chunks": dedupe_chunks_by_document(dense_chunks),
                "fallback_used": False,
            },
            "sparse": {
                "chunks": dedupe_chunks_by_document(sparse_chunks),
                "fallback_used": False,
            },
            "rrf": {
                "chunks": dedupe_chunks_by_document(rrf_chunks),
                "fallback_used": fallback_used_rrf,
            },
            "reranked": {
                "chunks": dedupe_chunks_by_document(reranked_chunks),
                "fallback_used": fallback_used_rerank,
            },
        }

        note = "; ".join(note_parts)
        for method, data in method_data.items():
            chunks = data["chunks"]
            fallback_used = data["fallback_used"]
            for k in k_values:
                metrics = evaluate_method(
                    chunks, gold_doc_name, gold_page, k, fallback_used, note
                )
                out_rows.append(
                    {
                        "qid": qid,
                        "gold_doc": gold_doc_name,
                        "question": question,
                        "gold_page": gold_page,
                        "reference": reference,
                        "method": method,
                        "k": k,
                        **metrics,
                    }
                )

    # ── Tulis output CSV ──────────────────────────────────────────────────────
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDNAMES, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(out_rows)

    # ── Ringkasan rata-rata ke konsol ─────────────────────────────────────────
    agg: dict[tuple[str, int], list[float]] = defaultdict(list)
    for r in out_rows:
        agg[(r["method"], r["k"])].append(r["recall_at_k"])
    print(f"Pengujian selesai. {len(out_rows)} baris ditulis ke {output_path}")
    for key in sorted(agg.keys()):
        vals = agg[key]
        print(
            f"  {key[0]} K={key[1]}: recall_avg={sum(vals) / len(vals):.4f} "
            f"(n={len(vals)})"
        )
    return len(out_rows)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Evaluasi kualitas hybrid retrieval Lumina (Recall/Precision/MRR)."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=Path(__file__).resolve().parent / INPUT_FILENAME,
        help=f"Path questions.csv (default: {INPUT_FILENAME} di folder pengujian).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parent / OUTPUT_FILENAME,
        help=f"Path berkas keluaran (default: {OUTPUT_FILENAME} di folder pengujian).",
    )
    parser.add_argument(
        "--k",
        type=parse_k_values,
        default=DEFAULT_KS,
        help="Daftar K yang dievaluasi, dipisah koma (default: 1,3,5,7,10).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Batas jumlah qid yang dievaluasi (untuk uji coba cepat).",
    )
    parser.add_argument(
        "--dense-top-k",
        type=int,
        default=config.DENSE_TOP_K,
        help="Batas kandidat dense retrieval.",
    )
    parser.add_argument(
        "--sparse-top-k",
        type=int,
        default=config.SPARSE_TOP_K,
        help="Batas kandidat sparse retrieval.",
    )
    parser.add_argument(
        "--candidate-k",
        type=int,
        default=max(config.DENSE_TOP_K, config.SPARSE_TOP_K),
        help="Batas kandidat setelah RRF sebelum reranking.",
    )
    parser.add_argument(
        "--reranker-timeout",
        type=float,
        default=config.RERANKER_TIMEOUT_SECONDS,
        help="Timeout reranker dalam detik (0 = nonaktifkan timeout).",
    )
    parser.add_argument(
        "--skip-rerank",
        action="store_true",
        default=False,
        help="Lewati metode reranked (BGE reranker sangat lambat pada CPU).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = parse_args(argv)
    run_pipeline(
        input_path=args.input,
        output_path=args.output,
        k_values=args.k,
        limit=args.limit,
        dense_top_k=args.dense_top_k,
        sparse_top_k=args.sparse_top_k,
        candidate_k=args.candidate_k,
        reranker_timeout=args.reranker_timeout,
        skip_rerank=args.skip_rerank,
    )


if __name__ == "__main__":
    main()
