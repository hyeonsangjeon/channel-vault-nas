# syntax=docker/dockerfile:1

FROM python:3.12-slim AS sidecar

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

RUN groupadd --system --gid 10001 cvn \
    && useradd --system --uid 10001 --gid cvn --create-home --home-dir /home/cvn cvn

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

USER cvn

ENTRYPOINT ["cvn-transcript"]
CMD ["--help"]

FROM sidecar AS faster-whisper

USER root

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir ".[faster-whisper]"

USER cvn
