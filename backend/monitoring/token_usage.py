"""Rekonsiliasi jumlah token aktual dari LLM dengan estimasi lokal.

LangChain mengekspos jumlah token yang benar-benar ditagih provider melalui
``AIMessage.usage_metadata`` (``input_tokens`` / ``output_tokens``). Modul ini
menangkap metadata tersebut lewat callback, memvalidasinya, lalu memakainya
sebagai sumber kebenaran. Estimasi lokal (``estimate_tokens``) dipakai hanya
sebagai fallback saat provider tidak mengirim usage metadata.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult

logger = logging.getLogger(__name__)

# Jika angka aktual menyimpang lebih dari ratio ini dari estimasi lokal,
# catat warning agar drift tokenizer bisa diaudit (bukan menolak data LLM).
ESTIMATE_MISMATCH_RATIO = 3.0


@dataclass(frozen=True)
class TokenCounts:
    """Jumlah token input/output yang sudah tervalidasi beserta sumbernya."""

    input_tokens: int
    output_tokens: int
    source: str  # "llm" atau "estimate"

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class UsageCaptureCallback(BaseCallbackHandler):
    """Menangkap ``usage_metadata`` dari pemanggilan LLM (invoke maupun stream)."""

    def __init__(self) -> None:
        self.usage_metadata: dict[str, Any] | None = None

    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        generations = response.generations or []
        if not generations or not generations[0]:
            return
        message = getattr(generations[0][0], "message", None)
        usage = getattr(message, "usage_metadata", None)
        if usage is not None:
            self.usage_metadata = usage


def _safe_count(value: Any) -> int | None:
    """Terima hanya integer non-negatif; bool dan string ditolak."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def extract_usage_counts(usage_metadata: Any) -> tuple[int, int] | None:
    """Ambil (input_tokens, output_tokens) dari usage_metadata LangChain."""
    if not isinstance(usage_metadata, Mapping):
        return None
    input_tokens = _safe_count(usage_metadata.get("input_tokens"))
    output_tokens = _safe_count(usage_metadata.get("output_tokens"))
    if input_tokens is None or output_tokens is None:
        return None
    return input_tokens, output_tokens


def _log_estimate_mismatch(label: str, kind: str, actual: int, estimated: int) -> None:
    if estimated <= 0:
        return
    ratio = max(actual / estimated, estimated / max(actual, 1))
    if ratio > ESTIMATE_MISMATCH_RATIO:
        logger.warning(
            "Token estimate diverged for %s (%s): estimated %s, LLM reported %s",
            label,
            kind,
            estimated,
            actual,
        )


def resolve_token_counts(
    usage_metadata: Any,
    estimated_input_tokens: int,
    estimated_output_tokens: int,
    *,
    label: str = "llm",
) -> TokenCounts:
    """Validasi usage LLM; fallback ke estimasi bila tidak tersedia/tidak valid."""
    estimated_input = _safe_count(estimated_input_tokens) or 0
    estimated_output = _safe_count(estimated_output_tokens) or 0

    actual = extract_usage_counts(usage_metadata)
    if actual is None:
        logger.warning(
            "LLM usage_metadata missing or invalid for %s; using local estimate",
            label,
        )
        return TokenCounts(estimated_input, estimated_output, "estimate")

    input_tokens, output_tokens = actual
    _log_estimate_mismatch(label, "input", input_tokens, estimated_input)
    _log_estimate_mismatch(label, "output", output_tokens, estimated_output)
    return TokenCounts(input_tokens, output_tokens, "llm")


def add_token_counts(*counts: TokenCounts) -> TokenCounts:
    """Gabungkan beberapa TokenCounts (jawaban + groundedness check, dll)."""
    input_tokens = sum(count.input_tokens for count in counts)
    output_tokens = sum(count.output_tokens for count in counts)
    source = "llm" if any(count.source == "llm" for count in counts) else "estimate"
    return TokenCounts(input_tokens, output_tokens, source)
