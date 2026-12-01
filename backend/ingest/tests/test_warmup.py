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
