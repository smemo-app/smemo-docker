# syntax=docker/dockerfile:1
#
# Smemo-api-Image – holt den Projektcode IM Docker per Git.
#
#   docker build -t smemo/api:headless .
#   docker build -t smemo/api:headless --build-arg SMEMO_REF=v1.2.3 .
#   docker build -t smemo/api:headless --build-arg SMEMO_GIT_TOKEN=ghp_... .   # privates Repo
#   docker build -t smemo/api:headless --no-cache .                            # neuester Stand
#
# Das Projekt-Repository ist derzeit privat: dann SMEMO_GIT_TOKEN (GitHub-PAT
# mit Lesezugriff) übergeben. Sobald es öffentlich ist, funktioniert der Build
# ohne Token. Der Token wird nur für den Clone genutzt und danach mit dem
# .git-Verzeichnis aus dem Image entfernt.
#
# Jedes Image ist eigenständig: es klont das Projekt selbst, ein lokaler
# Projektordner als Build-Context ist nicht nötig.

ARG SMEMO_REPO=https://github.com/smemo-app/smemo-server.git
ARG SMEMO_REF=sst
# Basis-Image ist überschreibbar/pinnbar (Digest statt Tag empfohlen):
#   docker build --build-arg PYTHON_IMAGE=python:3.12.8-slim@sha256:...
ARG PYTHON_IMAGE=python:3.12-slim

FROM ${PYTHON_IMAGE} AS src
ARG SMEMO_REPO
ARG SMEMO_REF
ARG SMEMO_GIT_TOKEN=
# CACHEBUST invalidiert den Clone gezielt (neuer Upstream-Stand):
#   docker build --build-arg CACHEBUST=$(date +%s) .
ARG CACHEBUST=1
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN --mount=type=secret,id=git_token,required=false \
    echo "smemo: $SMEMO_REPO#$SMEMO_REF (cachebust $CACHEBUST)" \
 && TOKEN="$SMEMO_GIT_TOKEN" \
 && if [ -z "$TOKEN" ] && [ -f /run/secrets/git_token ]; then \
      TOKEN="$(cat /run/secrets/git_token)"; \
    fi \
 && URL="$SMEMO_REPO" \
 && if [ -n "$TOKEN" ]; then \
      URL="https://x-access-token:${TOKEN}@${SMEMO_REPO#https://}"; \
    fi \
 && git clone --depth 1 --branch "$SMEMO_REF" "$URL" /src \
 && rm -rf /src/.git

FROM ${PYTHON_IMAGE} AS base
# GPU-Support: mit SMEMO_CUDA=1 werden cuBLAS/cuDNN für CTranslate2 installiert.
ARG SMEMO_CUDA=0

# SMEMO_CUDA_BUILD hält fest, womit das Image gebaut wurde. control.py liest den
# Wert (docker image inspect) und baut das Image bei GPU-Betrieb neu, wenn noch
# keine CUDA-Bibliotheken enthalten sind – sonst findet CTranslate2 im Container
# keine GPU und Whisper fällt still auf die CPU zurück.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    SMEMO_CUDA_BUILD=${SMEMO_CUDA}

# ffmpeg für Format-Dekodierung (mp3/m4a/ogg/webm), libgomp für ctranslate2
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libgomp1 \
 && rm -rf /var/lib/apt/lists/*

# Nicht-root Benutzer (UID/GID fix, damit die Volumes kontrollierbar bleiben)
RUN groupadd --gid 10001 smemo \
 && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin smemo

WORKDIR /app

COPY --from=src /src/backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt \
 && if [ "$SMEMO_CUDA" = "1" ]; then \
      pip install --no-cache-dir "nvidia-cublas-cu12>=12.1,<13" "nvidia-cudnn-cu12>=9,<10"; \
    fi

# Gemeinsame Bibliotheks-Pfade der NVIDIA-Wheels (nur bei CUDA-Installation gefüllt).
ENV LD_LIBRARY_PATH=/usr/local/lib/python3.12/site-packages/nvidia/cublas/lib:/usr/local/lib/python3.12/site-packages/nvidia/cudnn/lib

COPY --from=src /src/backend/app ./app
COPY --from=src /src/backend/config.json ./config.json

# Proxy-Header (X-Forwarded-Proto) nur von vertrauenswürdigen Quellen lesen;
# Compose setzt FORWARDED_ALLOW_IPS bei Bedarf auf die Proxy-IP.
ENV SMEMO_HOST=0.0.0.0 \
    SMEMO_PORT=8080 \
    SMEMO_DATA_DIR=/data \
    SMEMO_MODELS_DIR=/models \
    SMEMO_CONFIG_FILE=/app/config.json \
    SMEMO_WHISPER_DOWNLOAD_ROOT=/models/whisper \
    FORWARDED_ALLOW_IPS=127.0.0.1 \
    HF_HOME=/models/hf \
    XDG_CACHE_HOME=/tmp/cache \
    TMPDIR=/tmp

RUN mkdir -p /data /models /tmp/cache && chown -R smemo:smemo /data /models /tmp/cache

USER smemo

EXPOSE 8080

# Fallback-Healthcheck (Compose überschreibt ihn mit Token, siehe docker-compose.yml)
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=4)"

CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--no-server-header", "--proxy-headers"]
