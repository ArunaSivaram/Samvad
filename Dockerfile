# ─────────────────────────────────────────────────────────────────────────────
# Dockerfile for the Samvad backend (FastAPI + rag.py)
#
# Why single-stage: the image is CPU-only Python with a modestly-sized ML
# dependency (sentence-transformers + torch CPU + faiss-cpu). Multi-stage
# would save ~200MB; single-stage keeps the Dockerfile readable and the
# portfolio story simple. We can tighten later if HF Spaces complains.
#
# The one optimisation that matters: pre-downloading MiniLM at build time
# so container cold-start doesn't hit the Hugging Face Hub (which has rate
# limits and occasional outages). This step runs once at build; the weights
# are baked into the image.
#
# Port 7860 is HF Spaces' expected port for Docker Spaces. uvicorn binds
# there; HF does the public HTTPS termination in front.
# ─────────────────────────────────────────────────────────────────────────────

FROM python:3.12-slim

# System packages needed to compile a few wheels (faiss, pydantic-core, etc.)
# on slim. `--no-install-recommends` keeps the image lean.
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python deps first so this layer is cached when only source changes.
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt

# Pre-download the MiniLM weights into the image. SentenceTransformer caches
# to ~/.cache/huggingface/ by default; baking it here means the first user
# request after a cold start doesn't wait on a download.
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('all-MiniLM-L6-v2')"

# Copy only what the backend needs at runtime. This deliberately excludes
# evals/, web/, docs/, tests/ — none of them are hit when serving requests.
# We copy build_index.py too so the FAISS index can be rebuilt in the image.
COPY rag.py api.py build_index.py ./
COPY data/ ./data/

# Rebuild the FAISS index from data/gita_besant.json. The index is a derived
# artefact (not in git — HF Spaces rejects binary pushes without Xet/LFS).
# This step is quick because MiniLM is already cached from the previous layer.
RUN python build_index.py

# HF Spaces convention. uvicorn binds here; HF Spaces proxies :443 → :7860.
EXPOSE 7860

# `--host 0.0.0.0` so the server is reachable from outside the container.
# `--workers 1` for now; our FAISS + MiniLM are not threadsafe to share
# across workers without extra care, and portfolio traffic doesn't need it.
CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "7860", "--workers", "1"]
