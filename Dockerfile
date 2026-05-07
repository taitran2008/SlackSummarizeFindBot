# Multi-stage build keeps the runtime image small.
# ---- builder ------------------------------------------------------------
FROM python:3.11-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

# Some chromadb backends compile native extensions; install build tools
# only in this stage so they don't bloat the runtime image.
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        gcc \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --prefix=/install --no-cache-dir -r requirements.txt


# ---- runtime ------------------------------------------------------------
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    RAG_DATA_DIR=/data/chroma

WORKDIR /app

# Copy installed Python packages from the builder
COPY --from=builder /install /usr/local

# App source
COPY app.py summarizer.py embeddings.py rag_store.py ingest.py ./

# Non-root user, writable data dir for the Chroma index
RUN useradd -m -u 1000 bot \
    && mkdir -p /data/chroma \
    && chown -R bot:bot /app /data
USER bot

VOLUME ["/data"]

# `-u` keeps logs unbuffered so `docker logs -f` is responsive.
CMD ["python", "-u", "app.py"]
