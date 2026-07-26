# syntax=docker/dockerfile:1
# ─────────────────────────────────────────────────────────────────────────────
# API — FastAPI + SQLModel + PostgreSQL
#
# Due stage:
#   builder  → crea un virtualenv completo in /opt/venv da requirements.txt
#   runtime  → immagine slim che riceve solo il venv + il codice, utente non-root
#
# Ordine dei layer pensato per la cache: prima requirements.txt (cambia raramente),
# poi il codice (cambia a ogni commit). Modificare un file .py NON reinstalla le
# dipendenze.
#
# requirements.txt si rigenera con:
#   ~/.local/bin/uv pip compile pyproject.toml -o requirements.txt
# ─────────────────────────────────────────────────────────────────────────────

# ───────────────────────────── stage 1: builder ──────────────────────────────
FROM docker.io/library/python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_LINK_MODE=copy

# uv installa le dipendenze in parallelo: ~5x più veloce di pip su questo albero.
# Versione fissata per build riproducibili (è la stessa usata sull'host).
ARG UV_VERSION=0.11.23
RUN pip install --no-cache-dir "uv==${UV_VERSION}"

WORKDIR /build

# Solo il file delle dipendenze: questo layer resta in cache finché non cambia.
COPY requirements.txt ./

# Nessuna toolchain di compilazione necessaria: psycopg[binary] e bcrypt hanno
# wheel manylinux, quindi l'immagine resta senza gcc/libpq-dev.
RUN uv venv /opt/venv \
 && uv pip install --python /opt/venv/bin/python --no-cache -r requirements.txt \
 && /opt/venv/bin/python -c "import fastapi, sqlmodel, psycopg, alembic, bcrypt, jwt; print('venv ok')"

# ───────────────────────────── stage 2: runtime ──────────────────────────────
FROM docker.io/library/python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PATH="/opt/venv/bin:$PATH" \
    VIRTUAL_ENV=/opt/venv \
    APP_HOST=0.0.0.0 \
    APP_PORT=8000 \
    TZ=Europe/Rome

# Utente non-root. Nessun pacchetto extra da apt: bash e tzdata sono già in slim.
RUN useradd --create-home --uid 1001 --shell /bin/bash app

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app

# Prima le migrazioni e la configurazione (cambiano meno del codice applicativo).
COPY alembic.ini pyproject.toml ./
COPY alembic ./alembic
COPY app ./app
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN chmod +x /usr/local/bin/docker-entrypoint.sh \
 && chown -R app:app /app

USER app

EXPOSE 8000

# Healthcheck reale: interroga /health con la sola libreria standard.
# (docker-compose ne definisce uno identico; questo serve a `podman run` diretto.)
HEALTHCHECK --interval=10s --timeout=5s --start-period=40s --retries=12 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status==200 else 1)"]

# L'entrypoint attende il DB, applica le migrazioni, esegue il seed e avvia uvicorn.
# Con argomenti (`podman run … alembic current`) esegue quelli dopo l'attesa del DB.
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
