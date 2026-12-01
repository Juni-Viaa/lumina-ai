# ── Backend Dockerfile (Django) ──────────────────────────────────────────────
FROM python:3.12-slim

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=0 \
    HF_HOME=/app/models/huggingface \
    TRANSFORMERS_CACHE=/app/models/huggingface/hub \
    SENTENCE_TRANSFORMERS_HOME=/app/models/sentence_transformers \
    TORCH_HOME=/app/models/torch \
    EMBEDDING_MODEL_CACHE_DIR=/app/models \
    PADDLE_PDX_CACHE_HOME=/app/models/paddlex \
    PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True \
    CCACHE_DIR=/app/models/ccache

# Install system dependencies (psycopg2, build tools, OpenCV, Poppler, libmagic)
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    libgl1 \
    libglib2.0-0 \
    libsm6 \
    libice6 \
    poppler-utils \
    libmagic1 \
    ccache \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Set working directory
WORKDIR /app

# Copy requirements first for better layer caching
COPY requirements.txt .

# Install Python dependencies with pip caching enabled (CPU-only PyTorch to save ~5GB)
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --upgrade pip && \
    pip install torch --index-url https://download.pytorch.org/whl/cpu && \
    pip install -r requirements.txt

# Copy the rest of the application
COPY . .

# Guard: pastikan semua package app lokal ikut ter-salin ke image.
# Menjaga agar kesalahan .dockerignore terdeteksi saat build, bukan saat runtime.
RUN for app in accounts core documents chat ingest monitoring lumina; do \
      test -f "/app/$app/__init__.py" || { echo "Missing Django app package in image: $app" >&2; exit 1; }; \
    done

# Copy warmup script and entrypoint
COPY warmup.py .
COPY entrypoint.sh .

# Expose Django development server port
EXPOSE 8000

# Entrypoint: conditional warmup, then exec CMD
ENTRYPOINT ["sh", "/app/entrypoint.sh"]
CMD ["sh", "-c", "python manage.py migrate && python manage.py runserver 0.0.0.0:8000"]
