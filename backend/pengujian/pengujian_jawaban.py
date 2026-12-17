from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

# Bootstrap Django agar model & modul ingest dapat dipakai dari CLI
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "lumina.settings")

import django

django.setup()

from core.models import Chunk, Document, User
from ingest import config
from ingest.retrieval import (
    _build_rag_chain,
    _expand_visual_pairs,
    _format_context,
    _invoke_llm_with_retry,
    _rrf_fusion,
    _similarity_search,
    _sparse_search,
    check_groundedness,
)
from ingest.reranker import rerank_chunks
from ingest.services import get_embeddings
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from monitoring.token_usage import UsageCaptureCallback

logger = logging.getLogger(__name__)

# Konstanta
INPUT_FILENAME = "questions.csv"
OUTPUT_FILENAME = "hasil_evaluasi_jawaban.csv"

EXPECTED_HEADER = ["qid", "gold_doc", "question", "gold_page", "reference"]

FIELDNAMES = [
    "QID",
    "Pertanyaan",
    "Jawaban Referensi",
    "Jawaban Sistem",
    "Faithfulness",
    "Answer Relevancy",
    "Semantic Similarity",
    "Total Klaim",
    "Klaim Didukung",
]

# Konstanta evaluasi (bisa dikalibrasi tanpa mengubah logika fungsi)
MAX_CLAIMS = 25
EVAL_AR_JUDGE_WEIGHT = 0.7
EVAL_AR_EMBED_WEIGHT = 0.3
EVAL_AR_PENALTY_STEP = 0.15

# CATATAN: system message sengaja TIDAK memakai variabel LangChain selain yang
# dikirim invoke(). Kurung kurawal literal pada contoh JSON harus ditulis dobel
# ({{ ... }}) agar tidak dibaca sebagai placeholder oleh ChatPromptTemplate.

# Ekstraksi klaim faktual atomik untuk Faithfulness.
CLAIM_EXTRACTION_PROMPT = """Kamu adalah analis fakta. Ekstrak klaim-klaim faktual dari JAWABAN.

Aturan:
1. Satu klaim = satu fakta yang dapat diverifikasi mandiri (apa/siapa/kapan/dimana/berapa/bagaimana).
2. Jangan sertakan sitasi dokumen, label bagian, atau komentar meta seperti "berdasarkan dokumen".
3. Jangan menggabungkan beberapa fakta menjadi satu klaim; pisahkan menjadi beberapa klaim.
4. Jika jawaban hanya menyatakan informasi tidak ditemukan, kembalikan array kosong.
5. Maksimal 25 klaim, ambil yang paling penting.

Balas HANYA dengan array JSON berisi string, tanpa teks lain. Contoh:
["Jurusan melakukan monitoring dan evaluasi.", "Hasil evaluasi menjadi dasar perubahan standar."]"""

# Verifikasi klaim terhadap konteks (batch, satu panggilan untuk semua klaim).
CLAIM_VERIFICATION_PROMPT = """Kamu adalah evaluator fakta. Verifikasi apakah setiap klaim didukung oleh KONTEKS dokumen.

Untuk setiap klaim berikan salah satu verdict:
- YES: seluruh informasi klaim didukung eksplisit oleh konteks.
- PARTIAL: sebagian informasi klaim didukung, sebagian tidak ada di konteks.
- NO: klaim tidak didukung atau bertentangan dengan konteks.

Balas HANYA dengan array JSON, satu objek per klaim, berisi kunci "id" (nomor klaim), "verdict" (YES/PARTIAL/NO), dan "alasan" (singkat). Contoh:
[{{"id": 1, "verdict": "YES", "alasan": "Tertulis di paragraf dua."}}, {{"id": 2, "verdict": "NO", "alasan": "Tidak disebut dalam konteks."}}]

Jika tidak ada klaim, balas: []"""

# Judge Answer Relevancy: tiga sub-skor + penalti informasi tidak relevan.
ANSWER_RELEVANCY_JUDGE_PROMPT = """Kamu adalah evaluator kualitas jawaban. Nilai jawaban terhadap pertanyaan.

Berikan tiga skor integer 1-5 beserta alasan singkat:
- relevansi: seberapa langsung jawaban menjawab pertanyaan (1=tidak menjawab, 5=menjawab tepat).
- kelengkapan: seberapa lengkap jawaban mencakup semua aspek pertanyaan (1=sangat kurang, 5=lengkap).
- informasi_tidak_relevan: seberapa banyak informasi di luar topik pertanyaan (1=tidak ada, 5=sebagian besar).

Balas HANYA dengan objek JSON berkunci "relevansi", "kelengkapan", "informasi_tidak_relevan", dan "alasan". Contoh:
{{"relevansi": 4, "kelengkapan": 3, "informasi_tidak_relevan": 2, "alasan": "Menjawab sebagian aspek pertanyaan."}}"""


def load_dataset(path: Path) -> list[dict[str, str]]:
    """Baca questions.csv dan validasi header."""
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
            reference = (row.get("reference") or "").strip()
            if not qid or not gold_doc or not question or not reference:
                continue  # baris tidak lengkap, abaikan
            rows.append(
                {
                    "qid": qid,
                    "gold_doc": gold_doc,
                    "question": question,
                    "gold_page": (row.get("gold_page") or "").strip(),
                    "reference": reference,
                }
            )
    return rows


def resolve_gold_documents(
    rows: list[dict[str, str]],
) -> dict[str, Any]:
    """Map nama dokumen gold -> model Document (yang indexed & aktif)."""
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


def _build_eval_chain(max_output_tokens: int = 1024):
    """Build LLM chain untuk evaluasi (ekstraksi klaim, verifikasi, relevancy)."""
    from langchain_google_genai import ChatGoogleGenerativeAI
    llm = ChatGoogleGenerativeAI(
        model=config.GEMINI_MODEL,
        google_api_key=config.GEMINI_API_KEY,
        temperature=0.0,  # Deterministik untuk evaluasi
        max_output_tokens=max_output_tokens,
    )
    return llm | StrOutputParser()


def _strip_code_fence(raw: str) -> str:
    """Buang pembungkus ```json ... ``` bila ada."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _parse_json_array(raw: str) -> list[Any]:
    """Parse array JSON dari keluaran LLM; kembalikan [] bila gagal."""
    text = _strip_code_fence(raw)
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end <= start:
        return []
    try:
        parsed = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def _parse_json_object(raw: str) -> dict[str, Any]:
    """Parse objek JSON dari keluaran LLM; kembalikan {} bila gagal."""
    text = _strip_code_fence(raw)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return {}
    try:
        parsed = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _unit(vec: list[float]) -> list[float]:
    """L2-normalisasi vektor agar dot product berada di rentang [-1, 1]."""
    values = [float(x) for x in vec]
    norm = math.sqrt(sum(x * x for x in values))
    if norm == 0.0:
        return values
    return [x / norm for x in values]


def _dot(a: list[float], b: list[float]) -> float:
    """Perkalian skalar dua vektor."""
    return sum(float(x) * float(y) for x, y in zip(a, b))


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


def extract_claims(question: str, answer: str, eval_chain) -> list[str]:
    """LLM #1: ekstrak klaim faktual atomik dari jawaban."""
    prompt = ChatPromptTemplate.from_messages([
        ("system", CLAIM_EXTRACTION_PROMPT),
        ("human", "PERTANYAAN:\n{question}\n\nJAWABAN:\n{answer}"),
    ])
    raw = _invoke_llm_with_retry(
        prompt | eval_chain, {"question": question, "answer": answer}
    )
    claims = [str(item).strip() for item in _parse_json_array(raw) if str(item).strip()]
    return claims[:MAX_CLAIMS]


def verify_claims(claims: list[str], context: str, eval_chain) -> list[str]:
    """LLM #2: verifikasi semua klaim dalam satu panggilan (batch)."""
    if not claims:
        return []
    numbered = "\n".join(f"{idx}. {claim}" for idx, claim in enumerate(claims, start=1))
    prompt = ChatPromptTemplate.from_messages([
        ("system", CLAIM_VERIFICATION_PROMPT),
        ("human", "KONTEKS:\n{context}\n\nKLAIM:\n{claims}"),
    ])
    raw = _invoke_llm_with_retry(
        prompt | eval_chain, {"context": context, "claims": numbered}
    )

    by_id: dict[int, str] = {}
    for index, item in enumerate(_parse_json_array(raw), start=1):
        if isinstance(item, dict):
            try:
                claim_id = int(item.get("id", index))
            except (TypeError, ValueError):
                claim_id = index
            verdict = str(item.get("verdict", "")).strip().upper()
        else:
            claim_id, verdict = index, str(item).strip().upper()
        if verdict in ("YES", "PARTIAL", "NO"):
            by_id[claim_id] = verdict

    # Default NO untuk klaim tanpa verdict (konservatif).
    return [by_id.get(idx, "NO") for idx in range(1, len(claims) + 1)]


def evaluate_faithfulness(
    question: str, answer: str, context: str, eval_chain
) -> tuple[float, int, float]:
    """Faithfulness = bobot klaim didukung / total klaim (0-1).

    Returns: (skor, total_klaim, klaim_didukung_berbobot).
    """
    try:
        claims = extract_claims(question, answer, eval_chain)
        if not claims:
            # Jawaban penolakan tidak mengandung klaim faktual -> tidak berhalusinasi.
            return 1.0, 0, 0.0
        verdicts = verify_claims(claims, context, eval_chain)
        weights = {"YES": 1.0, "PARTIAL": 0.5, "NO": 0.0}
        supported = sum(weights[v] for v in verdicts)
        score = round(_clamp(supported / len(verdicts), 0.0, 1.0), 4)
        return score, len(verdicts), round(supported, 1)
    except Exception as exc:
        logger.warning("Faithfulness evaluation gagal, pakai fallback biner: %s", exc)
        try:
            grounded = check_groundedness(answer, context)
            return (1.0 if grounded else 0.0), 0, 0.0
        except Exception:
            logger.exception("Fallback groundedness juga gagal")
            return 0.0, 0, 0.0


def evaluate_answer_relevancy(
    question: str, answer: str, eval_chain, embeddings
) -> tuple[float, dict[str, Any]]:
    """Answer Relevancy (0-1): hybrid LLM judge + embedding, dengan penalti."""
    details: dict[str, Any] = {}

    # Komponen embedding: keselarasan semantik pertanyaan vs jawaban.
    try:
        q_vec = embeddings.embed_query(f"query: {question}")
        a_vec = embeddings.embed_query(f"query: {answer}")
        emb_cos = _dot(_unit(q_vec), _unit(a_vec))
    except Exception as exc:
        logger.warning("Embedding Answer Relevancy gagal: %s", exc)
        emb_cos = 0.0
    details["embedding_cosine"] = round(emb_cos, 4)

    # Komponen judge + penalti.
    try:
        prompt = ChatPromptTemplate.from_messages([
            ("system", ANSWER_RELEVANCY_JUDGE_PROMPT),
            ("human", "PERTANYAAN:\n{question}\n\nJAWABAN:\n{answer}"),
        ])
        raw = _invoke_llm_with_retry(
            prompt | eval_chain, {"question": question, "answer": answer}
        )
        data = _parse_json_object(raw)

        def sub_score(key: str) -> float:
            try:
                return _clamp(float(data.get(key, 1)), 1.0, 5.0)
            except (TypeError, ValueError):
                return 1.0

        relevansi = sub_score("relevansi")
        kelengkapan = sub_score("kelengkapan")
        irrelevant = sub_score("informasi_tidak_relevan")
        judge_score = (0.5 * relevansi + 0.5 * kelengkapan) / 5.0
        penalty = 1.0 - EVAL_AR_PENALTY_STEP * (irrelevant - 1.0)
        base = (
            EVAL_AR_JUDGE_WEIGHT * judge_score
            + EVAL_AR_EMBED_WEIGHT * max(0.0, emb_cos)
        )
        final = round(_clamp(base * penalty, 0.0, 1.0), 4)
        details.update({
            "relevansi": relevansi,
            "kelengkapan": kelengkapan,
            "informasi_tidak_relevan": irrelevant,
            "judge_score": round(judge_score, 4),
            "penalty": round(penalty, 4),
        })
        return final, details
    except Exception as exc:
        logger.warning("Answer Relevancy judge gagal, pakai embedding saja: %s", exc)
        return round(_clamp(max(0.0, emb_cos), 0.0, 1.0), 4), details


def evaluate_semantic_similarity(reference: str, answer: str, embeddings) -> float:
    """Semantic Similarity = dot product vektor referensi & jawaban, rentang [-1, 1]."""
    try:
        ref_vec = embeddings.embed_query(f"query: {reference}")
        ans_vec = embeddings.embed_query(f"query: {answer}")
        score = _dot(_unit(ref_vec), _unit(ans_vec))
        return round(_clamp(score, -1.0, 1.0), 4)
    except Exception as exc:
        logger.warning("Semantic Similarity evaluation gagal: %s", exc)
        return 0.0


def run_rag_pipeline(
    question: str,
    user_id: int,
    top_k: int | None = None,
) -> tuple[str, list[Chunk], str]:
    """
    Jalankan full RAG pipeline untuk satu pertanyaan.
    Returns: (answer_text, chunks, context)

    Groundedness biner produksi tidak dipanggil di sini — Faithfulness dihitung
    terpisah memakai verifikasi klaim pada tahap evaluasi.
    """
    top_k = top_k or config.TOP_K
    dense_top_k = config.DENSE_TOP_K
    sparse_top_k = config.SPARSE_TOP_K
    reranker_input_k = config.RERANKER_INPUT_K
    rrf_k = config.RRF_K

    if not config.GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY belum tersedia")

    # 1. Embed query dengan prefix E5 "query: "
    embeddings = get_embeddings()
    question_vector = embeddings.embed_query(f"query: {question}")

    # 2. Hybrid search (Dense pgvector + Sparse PostgreSQL FTS) + RRF Fusion
    dense_chunks = _similarity_search(question_vector, dense_top_k, user_id=user_id)
    sparse_chunks = _sparse_search(question, sparse_top_k, user_id=user_id)
    candidate_chunks = _rrf_fusion(dense_chunks, sparse_chunks, k=rrf_k, top_k=reranker_input_k)

    if not candidate_chunks:
        raise RuntimeError("Tidak ada chunk terindeks yang ditemukan")

    # 3. Rerank candidate chunks with BGE Reranker v2 M3
    chunks, rerank_ms, fallback_used = rerank_chunks(
        query=question,
        chunks=candidate_chunks,
        top_k=top_k,
    )
    chunks = _expand_visual_pairs(chunks, user_id=user_id)

    # 4. Build context
    context = _format_context(chunks)

    # 5. Generate answer with Gemini
    chain = _build_rag_chain(streaming=False)
    answer_capture = UsageCaptureCallback()
    answer_text = _invoke_llm_with_retry(
        chain, {"context": context, "question": question}, capture=answer_capture
    )

    if not (answer_text or "").strip():
        raise RuntimeError("LLM returned empty answer")

    return answer_text, chunks, context


def _resolve_user_id() -> int | None:
    """Tentukan user scope untuk metadata filtering (prefer admin)."""
    indexed_docs = Document.objects.filter(
        status=Document.Status.INDEXED,
        deleted_at__isnull=True,
    )
    users = User.objects.filter(
        documents__in=indexed_docs,
    ).order_by("role", "id").distinct()

    user = users.first()
    if user is not None:
        logger.info("Menggunakan scope user_id=%s (%s, role=%s)", user.id, user.email, user.role)
        return user.id

    logger.warning("Tidak ditemukan user dengan dokumen terindeks.")
    return None


def run_pipeline(
    input_path: Path,
    output_path: Path,
    limit: int | None = None,
    top_k: int | None = None,
    qids: set[str] | None = None,
    merge: bool = False,
) -> int:
    """Jalankan evaluasi untuk qid tertentu (atau semua) dan tulis hasil ke CSV.

    Jika ``qids`` diberikan, hanya pertanyaan dengan QID tersebut yang diproses.
    Jika ``merge`` True dan berkas keluaran sudah ada, baris hasil baru
    menggantikan baris lama dengan QID sama, baris lain tetap dipertahankan —
    berguna untuk menjalankan ulang QID yang gagal tanpa mengulang seluruh run.
    """
    target_qids = {q.strip() for q in qids if q.strip()} if qids else None

    rows = load_dataset(input_path)
    if target_qids:
        rows = [r for r in rows if r["qid"] in target_qids]
        if not rows:
            raise ValueError(f"Tidak ada qid yang cocok: {sorted(target_qids)}")
    if limit is not None:
        rows = rows[:limit]

    doc_map = resolve_gold_documents(rows)

    # Resolve user_id sekali untuk semua query
    user_id = _resolve_user_id()
    if user_id is None:
        raise RuntimeError("Tidak ada user yang valid untuk scope retrieval. Pastikan ada dokumen terindeks.")

    # Build eval chain & embedding model sekali untuk seluruh dataset
    eval_chain = _build_eval_chain()
    embeddings = get_embeddings()

    out_rows: list[dict[str, Any]] = []

    for row in rows:
        qid = row["qid"]
        gold_doc_name = row["gold_doc"]
        question = row["question"]
        reference = row["reference"]

        doc = doc_map.get(gold_doc_name)
        if doc is None:
            logger.warning("Gold dokumen tidak ditemukan: %s", gold_doc_name)
            out_rows.append({
                "QID": qid,
                "Pertanyaan": question,
                "Jawaban Referensi": reference,
                "Jawaban Sistem": "ERROR: Gold dokumen tidak terindeks",
                "Faithfulness": 0.0,
                "Answer Relevancy": 0.0,
                "Semantic Similarity": 0.0,
                "Total Klaim": 0,
                "Klaim Didukung": 0,
            })
            continue

        # Gunakan user_id dari dokumen gold (owner dokumen) untuk retrieval
        # agar konsisten dengan metadata filtering produksi
        target_user_id = doc.user_id

        logger.info("Memproses %s: %s", qid, question[:60])
        start = time.time()

        try:
            answer_text, chunks, context = run_rag_pipeline(
                question, target_user_id, top_k
            )

            # 1. Faithfulness: klaim terverifikasi / total klaim (0-1)
            faithfulness, total_claims, supported_claims = evaluate_faithfulness(
                question, answer_text, context, eval_chain
            )

            # 2. Answer Relevancy: judge + embedding + penalti (0-1)
            relevancy_score, relevancy_details = evaluate_answer_relevancy(
                question, answer_text, eval_chain, embeddings
            )

            # 3. Semantic Similarity: dot product embedding (-1..1)
            similarity_score = evaluate_semantic_similarity(
                reference, answer_text, embeddings
            )

            elapsed = round((time.time() - start) * 1000)
            logger.info(
                "%s selesai dalam %d ms | Faithfulness=%.4f (%s/%s klaim) | "
                "Relevancy=%.4f (emb=%.4f, penalty=%.2f) | Similarity=%.4f",
                qid, elapsed, faithfulness, supported_claims, total_claims,
                relevancy_score, relevancy_details.get("embedding_cosine", 0.0),
                relevancy_details.get("penalty", 1.0), similarity_score,
            )

            out_rows.append({
                "QID": qid,
                "Pertanyaan": question,
                "Jawaban Referensi": reference,
                "Jawaban Sistem": answer_text,
                "Faithfulness": faithfulness,
                "Answer Relevancy": relevancy_score,
                "Semantic Similarity": similarity_score,
                "Total Klaim": total_claims,
                "Klaim Didukung": supported_claims,
            })

        except Exception as exc:
            logger.exception("Pipeline gagal untuk %s", qid)
            out_rows.append({
                "QID": qid,
                "Pertanyaan": question,
                "Jawaban Referensi": reference,
                "Jawaban Sistem": f"ERROR: {exc}",
                "Faithfulness": 0.0,
                "Answer Relevancy": 0.0,
                "Semantic Similarity": 0.0,
                "Total Klaim": 0,
                "Klaim Didukung": 0,
            })

    # ── Gabungkan dengan hasil lama bila diminta ─────────────────────────────
    if merge and output_path.exists():
        with output_path.open("r", encoding="utf-8-sig", newline="") as handle:
            existing = list(csv.DictReader(handle))
        by_qid: dict[str, dict[str, Any]] = {str(r.get("QID", "")): r for r in existing}
        order = [str(r.get("QID", "")) for r in existing]
        for new_row in out_rows:
            qid = str(new_row["QID"])
            if qid not in by_qid:
                order.append(qid)
            by_qid[qid] = new_row
        out_rows = [by_qid[qid] for qid in order]
        logger.info("Merge mode: %d baris total setelah update", len(out_rows))

    # Normalisasi tipe: baris hasil merge dibaca dari CSV sebagai string.
    # Pakai .get() agar CSV lama (7 kolom) tetap bisa di-merge.
    for row in out_rows:
        for key, low, high in (
            ("Faithfulness", 0.0, 1.0),
            ("Answer Relevancy", 0.0, 1.0),
            ("Semantic Similarity", -1.0, 1.0),
        ):
            try:
                row[key] = round(_clamp(float(row.get(key, 0)), low, high), 4)
            except (TypeError, ValueError):
                row[key] = 0.0
        for key in ("Total Klaim", "Klaim Didukung"):
            try:
                value = float(row.get(key, 0))
                row[key] = int(value) if value.is_integer() else round(value, 1)
            except (TypeError, ValueError):
                row[key] = 0

    # ── Tulis output CSV ──────────────────────────────────────────────────────
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDNAMES, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(out_rows)

    # Ringkasan
    valid_rows = [r for r in out_rows if not r["Jawaban Sistem"].startswith("ERROR")]
    if valid_rows:
        avg_faith = sum(r["Faithfulness"] for r in valid_rows) / len(valid_rows)
        avg_rel = sum(r["Answer Relevancy"] for r in valid_rows) / len(valid_rows)
        avg_sim = sum(r["Semantic Similarity"] for r in valid_rows) / len(valid_rows)
        print(f"\nEvaluasi selesai. {len(out_rows)} baris ditulis ke {output_path}")
        print(f"  Valid: {len(valid_rows)}, Error: {len(out_rows) - len(valid_rows)}")
        print(f"  Faithfulness avg: {avg_faith:.4f} (0-1)")
        print(f"  Answer Relevancy avg: {avg_rel:.4f} (0-1)")
        print(f"  Semantic Similarity avg: {avg_sim:.4f} (-1..1)")
    else:
        print(f"\nEvaluasi selesai. {len(out_rows)} baris ditulis ke {output_path} (semua error)")

    return len(out_rows)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Evaluasi kualitas jawaban RAG (Faithfulness, Answer Relevancy, Semantic Similarity)."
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
        "--limit",
        type=int,
        default=None,
        help="Batas jumlah qid yang dievaluasi (untuk uji coba cepat).",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=config.TOP_K,
        help=f"Jumlah chunk untuk context LLM (default: {config.TOP_K}).",
    )
    parser.add_argument(
        "--qid",
        type=str,
        default=None,
        help="Batasi evaluasi pada QID tertentu, dipisah koma (mis. Q008,Q010).",
    )
    parser.add_argument(
        "--merge",
        action="store_true",
        help="Gabungkan hasil baru dengan CSV yang sudah ada (berguna bersama --qid).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = parse_args(argv)
    if not config.GEMINI_API_KEY:
        raise SystemExit(
            "GEMINI_API_KEY belum tersedia. Set di backend/.env sebelum menjalankan evaluasi."
        )
    qids = {q for q in (args.qid or "").split(",") if q.strip()} or None
    run_pipeline(
        input_path=args.input,
        output_path=args.output,
        limit=args.limit,
        top_k=args.top_k,
        qids=qids,
        merge=args.merge,
    )


if __name__ == "__main__":
    main()