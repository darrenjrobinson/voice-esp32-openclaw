# Base image pinned by multi-arch index digest (python:3.12-slim, 2026-11-30).
# To update: docker buildx imagetools inspect python:3.12-slim
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WORKDIR /app
COPY requirements-server.lock .
# gcc + libflac-dev: pyflac has no wheel for this platform and builds from
# source; libflac stays for runtime linking, gcc is removed after the build.
# --require-hashes: every package (including transitive ones) must match the
# hash in requirements-server.lock, or the build fails.
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev libflac-dev \
    && pip install --no-cache-dir --require-hashes -r requirements-server.lock \
    && apt-get purge -y gcc libc6-dev && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*
COPY voicepipe/ voicepipe/
COPY server/ server/
# Unprivileged runtime user; out/ holds per-turn metrics (a tmpfs under compose).
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin voicebridge \
    && mkdir -p /app/out && chown 10001:10001 /app/out
USER 10001:10001
ENV PYTHONDONTWRITEBYTECODE=1
EXPOSE 10200 10300 10400
# Phase 1: TTS-only server for HA. Phase 2: swap CMD to server.pipeline_server.
CMD ["python", "-m", "server.tts_server", "--host", "0.0.0.0"]
