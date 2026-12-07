"""Test untuk rekonsiliasi token aktual dari LLM vs estimasi lokal."""

import unittest

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from monitoring.token_usage import (
    UsageCaptureCallback,
    extract_usage_counts,
    resolve_token_counts,
)


class ExtractUsageCountsTest(unittest.TestCase):
    def test_membaca_jumlah_token_dari_usage_metadata_langchain(self):
        usage = {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150}

        self.assertEqual(extract_usage_counts(usage), (120, 30))

    def test_menolak_usage_metadata_tidak_valid(self):
        for usage in (None, {}, "token", {"input_tokens": 10}, {"input_tokens": -1, "output_tokens": 5},
                      {"input_tokens": True, "output_tokens": 5}, {"input_tokens": 5.5, "output_tokens": 5}):
            with self.subTest(usage=usage):
                self.assertIsNone(extract_usage_counts(usage))


class ResolveTokenCountsTest(unittest.TestCase):
    def test_memakai_token_aktual_llm_bukan_estimasi(self):
        usage = {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150}

        counts = resolve_token_counts(usage, estimated_input_tokens=10, estimated_output_tokens=5)

        self.assertEqual((counts.input_tokens, counts.output_tokens), (120, 30))
        self.assertEqual(counts.source, "llm")
        self.assertEqual(counts.total_tokens, 150)

    def test_fallback_ke_estimasi_saat_usage_tidak_tersedia(self):
        counts = resolve_token_counts(None, estimated_input_tokens=10, estimated_output_tokens=5)

        self.assertEqual((counts.input_tokens, counts.output_tokens), (10, 5))
        self.assertEqual(counts.source, "estimate")

    def test_estimasi_negatif_dibersihkan_menjadi_nol(self):
        counts = resolve_token_counts(None, estimated_input_tokens=-10, estimated_output_tokens=-5)

        self.assertEqual((counts.input_tokens, counts.output_tokens), (0, 0))

    def test_mencatat_warning_saat_selisih_estimasi_terlalu_besar(self):
        usage = {"input_tokens": 1000, "output_tokens": 20, "total_tokens": 1020}
        with self.assertLogs("monitoring.token_usage", level="WARNING") as logs:
            counts = resolve_token_counts(usage, estimated_input_tokens=10, estimated_output_tokens=5)

        self.assertEqual(counts.source, "llm")
        self.assertTrue(any("estimate" in message.lower() for message in logs.output))


class UsageCaptureCallbackTest(unittest.TestCase):
    def test_menangkap_usage_metadata_dari_on_llm_end(self):
        capture = UsageCaptureCallback()
        usage = {"input_tokens": 42, "output_tokens": 7, "total_tokens": 49}
        response = LLMResult(generations=[[ChatGeneration(
            message=AIMessage(content="jawaban", usage_metadata=usage)
        )]])

        capture.on_llm_end(response)

        self.assertEqual(capture.usage_metadata, usage)
