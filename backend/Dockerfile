# syntax=docker/dockerfile:1.7
# One image for the API, the workers, migrations and the CLI; compose `command:` picks the role.
#   WITH_PADDLE=0 (default): Tesseract only, small image (dev).
#   WITH_PADDLE=1: also PaddleOCR (extra `ocr-paddle`); models are fetched into /opt/models.
ARG PYTHON_IMAGE=python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af

FROM ${UV_IMAGE} AS uv

# --- dependencies (no compilers reach the runtime image) ----------------------------------
FROM ${PYTHON_IMAGE} AS builder
ARG WITH_PADDLE=0
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ "$WITH_PADDLE" = "1" ]; then extra="--extra ocr-paddle"; else extra=""; fi; \
    uv sync --frozen --no-dev --no-install-project $extra

FROM builder AS builder-dev
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ "$WITH_PADDLE" = "1" ]; then extra="--extra ocr-paddle"; else extra=""; fi; \
    uv sync --frozen --no-install-project $extra

# --- models: baked in at build time so workers never download at runtime ------------------
FROM builder AS models
ARG WITH_PADDLE=0
# PaddleOCR and fastembed downloads (pinned versions + checksum check) are added with the
# pipeline (phase 2) and search (phase 3); until then the directory is intentionally empty.
RUN mkdir -p /opt/models

# --- runtime -----------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       tesseract-ocr tesseract-ocr-eng libmagic1 libgomp1 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --no-create-home \
       --shell /usr/sbin/nologin app \
    && mkdir -p /data/files /app/logs \
    && chown app:app /data/files /app/logs
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STORAGE_ROOT=/data/files
COPY --from=builder /opt/venv /opt/venv
COPY --from=models /opt/models /opt/models
WORKDIR /app
COPY alembic.ini ./
COPY app ./app
USER app
EXPOSE 8000
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", \
     "--no-server-header", "--no-access-log"]

# --- tests: runtime + dev dependencies + tests (docker-compose.test.yml) ------------------
FROM runtime AS test
COPY --from=builder-dev /opt/venv /opt/venv
COPY pyproject.toml ./
COPY tests ./tests
CMD ["pytest", "-p", "no:cacheprovider"]

# Default target when none is given.
FROM runtime AS release
