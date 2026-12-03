"""
warmup.py — Preload AI models at container startup.
Run this before Django runserver / celery worker starts accepting requests.
"""
import logging
import os
import sys
import tempfile
from pathlib import Path

# Setup Django settings BEFORE importing ingest.config
# (config.py accesses settings.BASE_DIR at module level, so django.setup() must run first)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "lumina.settings")
import django
django.setup()

from ingest import config

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


def warmup_models():
    """Load embedding and reranker models into memory at startup."""
    # Ensure cache dir exists
    cache_dir = os.getenv("EMBEDDING_MODEL_CACHE_DIR", "/app/models")
    os.makedirs(cache_dir, exist_ok=True)

    # Load embedding model (singleton from services.py)
    from ingest.services import get_embeddings
    logger.info("Warming up embedding model: %s", os.getenv("EMBEDDING_MODEL", "intfloat/multilingual-e5-large"))
    embeddings = get_embeddings()

    # Test encode to ensure model is fully loaded (not just initialized)
    _ = embeddings.embed_query("query: warmup test")
    logger.info("Embedding model warmed up successfully")

    # Load reranker model (singleton from reranker.py)
    from ingest.reranker import get_reranker
    logger.info("Warming up reranker model: %s", os.getenv("RERANKER_MODEL", "BAAI/bge-reranker-v2-m3"))
    reranker = get_reranker()

    # Test compute to ensure reranker is fully loaded
    try:
        _ = reranker.compute_score([("warmup query", "warmup passage")], normalize=True)
    except Exception:
        # Fallback untuk CrossEncoder
        _ = reranker.predict([("warmup query", "warmup passage")])
    logger.info("Reranker model warmed up successfully")

    # PaddleOCR lazily loads detection/recognition weights on first predict().
    # Exercising it here makes the model ready in the parent process, so forked
    # Celery workers inherit it instead of recompiling/reloading per task.
    if not config.OCR_ENABLED:
        logger.info("OCR_ENABLED=False; melewati warmup PaddleOCR.")
    else:
        try:
            warmup_ocr()
        except Exception:
            # Keep the service up: OCR can still initialise lazily on first task.
            logger.exception("PaddleOCR warmup failed; OCR will retry on first task")


def warmup_ocr() -> None:
    """Load PaddleOCR and run a tiny prediction so all weights are materialised."""
    from PIL import Image

    from ingest.ocr_service import get_ocr_engine

    logger.info("Warming up PaddleOCR engine")
    engine = get_ocr_engine()
    with tempfile.TemporaryDirectory(prefix="lumina-ocr-warmup-") as temp_dir:
        image_path = Path(temp_dir) / "warmup.png"
        Image.new("RGB", (64, 64), "white").save(image_path)
        engine.predict(str(image_path))
    logger.info("PaddleOCR warmed up successfully")


if __name__ == "__main__":
    try:
        warmup_models()
    except Exception as e:
        logger.exception("Warmup failed")
        sys.exit(1)
