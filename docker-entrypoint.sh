#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# Avvio dell'API dentro il container.
#
#   1. attende che PostgreSQL accetti connessioni (connessione vera in loop,
#      non `sleep` a caso: il DB può richiedere 2 o 20 secondi)
#   2. `alembic upgrade head`
#   3. seed dimostrativo se SEED_ON_START è vero (idempotente, non blocca l'avvio)
#   4. `exec uvicorn` — PID 1, così SIGTERM arriva a uvicorn e lo stop è pulito
#
# Con argomenti esegue quelli invece di uvicorn, dopo l'attesa del DB:
#   podman run --rm ecommerce-api alembic current
#
# Variabili riconosciute:
#   DATABASE_URL        DSN SQLAlchemy (postgresql+psycopg://…)
#   DB_WAIT_TIMEOUT     secondi di attesa massima del DB      (default 90)
#   RUN_MIGRATIONS      applica le migrazioni all'avvio       (default true)
#   SEED_ON_START       carica i dati dimostrativi            (default false)
#   SEED_FAIL_FAST      un seed fallito ferma l'avvio         (default false)
#   APP_HOST APP_PORT   bind di uvicorn                       (default 0.0.0.0:8000)
#   UVICORN_WORKERS     numero di worker                      (default 1)
#   UVICORN_RELOAD      ricarica automatica                   (default false)
#   LOG_LEVEL           livello di log di uvicorn             (default info)
# ─────────────────────────────────────────────────────────────────────────────
set -Eeuo pipefail

DATABASE_URL="${DATABASE_URL:-postgresql+psycopg://ecommerce:ecommerce@db:5432/ecommerce}"
export DATABASE_URL
DB_WAIT_TIMEOUT="${DB_WAIT_TIMEOUT:-90}"
RUN_MIGRATIONS="${RUN_MIGRATIONS:-true}"
SEED_ON_START="${SEED_ON_START:-false}"
SEED_FAIL_FAST="${SEED_FAIL_FAST:-false}"
APP_HOST="${APP_HOST:-0.0.0.0}"
APP_PORT="${APP_PORT:-8000}"
UVICORN_WORKERS="${UVICORN_WORKERS:-1}"
UVICORN_RELOAD="${UVICORN_RELOAD:-false}"
LOG_LEVEL="${LOG_LEVEL:-info}"

log()  { printf '%s [entrypoint] %s\n'        "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*"; }
warn() { printf '%s [entrypoint] ATTENZIONE: %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*" >&2; }
die()  { printf '%s [entrypoint] ERRORE: %s\n'     "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*" >&2; exit 1; }

# Accetta true/1/yes/on in qualunque combinazione di maiuscole.
truthy() {
  case "$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|y|on) return 0 ;;
    *) return 1 ;;
  esac
}

# Host:porta del DB, solo per i messaggi di log (mai la password).
db_target() {
  python - "$DATABASE_URL" <<'PY' 2>/dev/null || echo "sconosciuto"
import sys
from urllib.parse import urlsplit
p = urlsplit(sys.argv[1])
print(f"{p.hostname or '?'}:{p.port or 5432}{p.path or ''}")
PY
}

# Una connessione reale + SELECT 1. Esce 0 solo se il DB è davvero pronto:
# `pg_isready` direbbe sì anche durante l'inizializzazione del cluster.
db_ready() {
  python - "$DATABASE_URL" <<'PY'
import sys
from urllib.parse import urlsplit, urlunsplit

import psycopg

# Il DSN è in forma SQLAlchemy (postgresql+psycopg://…): libpq vuole postgresql://…
parts = urlsplit(sys.argv[1])
dsn = urlunsplit((parts.scheme.split("+", 1)[0], parts.netloc, parts.path, parts.query, parts.fragment))
with psycopg.connect(dsn, connect_timeout=3) as conn:
    conn.execute("SELECT 1").fetchone()
PY
}

wait_for_db() {
  local target elapsed=0 step=2
  target="$(db_target)"
  log "attendo PostgreSQL su ${target} (timeout ${DB_WAIT_TIMEOUT}s)…"
  until db_ready >/dev/null 2>&1; do
    if [ "$elapsed" -ge "$DB_WAIT_TIMEOUT" ]; then
      warn "ultimo tentativo di connessione, con l'errore per intero:"
      db_ready || true
      die "PostgreSQL non raggiungibile su ${target} dopo ${DB_WAIT_TIMEOUT}s"
    fi
    sleep "$step"
    elapsed=$((elapsed + step))
    [ $((elapsed % 10)) -eq 0 ] && log "…ancora in attesa del database (${elapsed}s)"
  done
  log "PostgreSQL pronto dopo ${elapsed}s"
}

run_migrations() {
  if ! truthy "$RUN_MIGRATIONS"; then
    log "RUN_MIGRATIONS disattivato: salto le migrazioni"
    return 0
  fi
  log "alembic upgrade head…"
  alembic upgrade head || die "migrazioni fallite: lo schema non è allineato, non avvio l'API"
  log "schema allineato (revisione: $(alembic current 2>/dev/null | tail -n1 || echo '?'))"
}

run_seed() {
  if ! truthy "$SEED_ON_START"; then
    log "SEED_ON_START disattivato: nessun dato dimostrativo"
    return 0
  fi
  # Il modulo del seed appartiene a un altro agent: se non c'è ancora, si prosegue.
  if ! python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('app.seed.run') else 1)" 2>/dev/null; then
    warn "modulo 'app.seed.run' non trovato: salto il seed"
    return 0
  fi
  log "seed dimostrativo (idempotente): python -m app.seed.run"
  if python -m app.seed.run; then
    log "seed completato"
  elif truthy "$SEED_FAIL_FAST"; then
    die "seed fallito e SEED_FAIL_FAST attivo"
  else
    # Un seed già eseguito, o incompleto, non deve impedire l'avvio dell'API.
    warn "seed fallito: proseguo comunque (SEED_FAIL_FAST=false)"
  fi
}

start_api() {
  local -a cmd=(uvicorn app.main:app --host "$APP_HOST" --port "$APP_PORT" --log-level "$LOG_LEVEL")
  if truthy "$UVICORN_RELOAD"; then
    cmd+=(--reload)
  elif [ "$UVICORN_WORKERS" -gt 1 ] 2>/dev/null; then
    cmd+=(--workers "$UVICORN_WORKERS")
  fi
  log "avvio: ${cmd[*]}"
  exec "${cmd[@]}"
}

main() {
  wait_for_db

  # Con argomenti si delega a loro (utile per alembic/psql/shell one-shot).
  if [ "$#" -gt 0 ]; then
    log "eseguo il comando richiesto: $*"
    exec "$@"
  fi

  run_migrations
  run_seed
  start_api
}

main "$@"
