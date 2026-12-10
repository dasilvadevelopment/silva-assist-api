# Silva API — production image (used by docker-compose.prod.yml on the LXC).
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

# Tesseract for OCR of images when vision is off; curl for the health check.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-nld tesseract-ocr-eng curl \
    && rm -rf /var/lib/apt/lists/*

# Runs as uid/gid 1000 — in the unprivileged LXC that is host uid 101000,
# the owner of /datapool/silva/files (see INSTALL.md).
RUN groupadd --gid 1000 silva && useradd --uid 1000 --gid 1000 --create-home silva \
    && mkdir -p /data/files /models && chown -R silva:silva /data /models

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

# Dependencies first (cached while only the code changes).
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY . .
RUN uv sync --frozen --no-dev && chown -R silva:silva /app

# Model caches live in the `models` volume so they survive image rebuilds.
ENV PATH="/app/.venv/bin:$PATH" \
    STORAGE_ROOT=/data/files \
    VOICE_MODEL_DIR=/models/voice \
    FASTEMBED_CACHE_PATH=/models/fastembed \
    HF_HOME=/models/huggingface

USER silva
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=900s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
