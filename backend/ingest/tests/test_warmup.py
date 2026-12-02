"""Tests for the startup model warmup helper."""

from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

import warmup


class WarmupTests(SimpleTestCase):
    @patch("ingest.ocr_service.get_ocr_engine")
    def test_warmup_ocr_runs_prediction(self, get_engine_mock):
        engine = MagicMock()
        get_engine_mock.return_value = engine

        warmup.warmup_ocr()

        engine.predict.assert_called_once()
        self.assertTrue(str(engine.predict.call_args.args[0]).endswith("warmup.png"))

    @patch("warmup.os.makedirs")
    @patch("ingest.reranker.get_reranker")
    @patch("ingest.services.get_embeddings")
    @patch("warmup.warmup_ocr")
    @patch("ingest.config.OCR_ENABLED", False)
    def test_warmup_skips_ocr_when_disabled(
        self, ocr_mock, _embed_mock, _reranker_mock, _makedirs_mock
    ):
        warmup.warmup_models()

        ocr_mock.assert_not_called()
