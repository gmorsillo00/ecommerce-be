# CLAUDE.md — ecommerce-be

> API backend di un e-commerce custom (FastAPI + SQLModel + PostgreSQL), con drop
> temporali, carrello/checkout, pagamenti e area admin.

## Cos'è

Backend HTTP dello store "Aurelia/Alba" (progetto personale). Espone un'API REST
versionata sotto `/api/v1` che copre catalogo, drop temporali (vendite ad apertura
programmata con sala d'attesa su Redis), carrello, checkout, pagamenti (provider
`mock` di default, dietro un registry estendibile), ordini con macchina a stati,
profilo cliente e un'area admin (catalogo, ordini, clienti, statistiche). Tutti gli
importi sono interi in centesimi, date ISO-8601 UTC, aliquote in basis point. Il
frontend è il repo gemello `ecommerce-fe` (Angular 22 SSR, "storefront"), che
consuma questa API (vedi `CORS_ORIGINS`).

## Stack

- **Python >= 3.12**, **FastAPI** + **Starlette**, server **uvicorn[standard]**.
- **SQLModel** su **SQLAlchemy 2.x**, driver **psycopg 3** (binary), **PostgreSQL**.
- **Alembic** per le migrazioni (revisioni con data in testa, `sqlalchemy.url`
  impostata a runtime da `alembic/env.py` leggendo `DATABASE_URL`).
- **Redis** per stato condiviso (sala d'attesa dei drop, rate limit, cache).
- **PyJWT** + **bcrypt** per auth; **pydantic** / **pydantic-settings**;
  `python-slugify`, `email-validator`, `httpx`.
- Dev/tooling: **pytest** + **pytest-cov**, **ruff** (lint+format), **uv** (gestione
  dipendenze, genera `requirements.txt` da `pyproject.toml`). Build: **hatchling**.

## Sviluppo locale

Prerequisiti: Python 3.12, `uv`, un **PostgreSQL** raggiungibile e (opzionale) un
**Redis**. I test richiedono un database Postgres **reale** il cui nome finisce per
`_test` (niente SQLite: la suite usa `SELECT ... FOR UPDATE`, JSONB, full-text, test
di concorrenza con due connessioni reali).

```bash
# ambiente e dipendenze (incluse le dev)
uv venv && uv pip install -e ".[dev]"

# migrazioni e avvio in locale
export DATABASE_URL=postgresql+psycopg://ecommerce:ecommerce@localhost:5432/ecommerce
alembic upgrade head
python -m app.seed.run            # dati dimostrativi (idempotente); --reset / --quiet
uvicorn app.main:app --reload     # API su :8000, docs su /docs, health su /health

# lint e test
ruff check .
createdb ecommerce_test           # oppure imposta TEST_DATABASE_URL
pytest                            # usa TEST_DATABASE_URL (default …/ecommerce_test)

# avvio containerizzato (podman/docker): wait-for-db + alembic + seed + uvicorn
#   l'immagine gira come utente non-root, espone :8000, ha un HEALTHCHECK su /health
podman build -t ecommerce-api .
```

Variabili d'ambiente (SOLO nomi; definite in `app/core/config.py`, override via env o
`.env` — il modello atteso è `../.env.example`, **non presente nel repo: da chiarire**):

- Ambiente/app: `ENV`, `DEBUG`, `VERSION`, `API_V1_PREFIX`, `TZ_STORE`
- Database: `DATABASE_URL`, `DB_ECHO`, `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`
- Sicurezza/CORS: `JWT_SECRET`, `JWT_ALGORITHM`, `ACCESS_TOKEN_TTL_SECONDS`,
  `REFRESH_TOKEN_TTL_SECONDS`, `COOKIE_SECURE`, `COOKIE_DOMAIN`, `CORS_ORIGINS`
- Negozio: `STORE_NAME`, `CURRENCY`, `DEFAULT_TAX_RATE_BP`, `SHIPPING_FLAT_CENTS`,
  `SHIPPING_EXPRESS_CENTS`, `FREE_SHIPPING_THRESHOLD_CENTS`, `SUPPORT_EMAIL`,
  `CART_TTL_DAYS`, `STOCK_RESERVATION_MINUTES`
- Redis/drop: `REDIS_URL`, `REDIS_ENABLED`, `DROP_CACHE_TTL_SECONDS`,
  `DROP_ADMISSION_TTL_SECONDS`
- Pagamenti: `PAYMENT_PROVIDER`, `PAYMENT_WEBHOOK_SECRET`, `PAYMENT_WEBHOOK_URL`,
  `PAYMENT_WEBHOOK_TOLERANCE_SECONDS` (nei test anche `PAYMENT_MOCK_SYNC_WEBHOOK`)
- Email: `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`, `SMTP_USER`, `SMTP_PASSWORD`,
  `EMAIL_ENABLED`
- Seed: `SEED_ON_START`, `ADMIN_EMAIL`, `ADMIN_PASSWORD`, `DEMO_CUSTOMER_EMAIL`,
  `DEMO_CUSTOMER_PASSWORD`
- Rate limit: `RATE_LIMIT_LOGIN_PER_MINUTE`, `RATE_LIMIT_REGISTER_PER_HOUR`
- Solo entrypoint del container: `DB_WAIT_TIMEOUT`, `RUN_MIGRATIONS`, `SEED_FAIL_FAST`,
  `APP_HOST`, `APP_PORT`, `UVICORN_WORKERS`, `UVICORN_RELOAD`, `LOG_LEVEL`
- Solo test: `TEST_DATABASE_URL`

## Struttura del repo

- `app/main.py` — cablaggio FastAPI; carica i router elencati in `ROUTER_MODULES`.
- `app/api/v1/` — router HTTP: `auth`, `catalog`, `drops`, `cart`, `checkout`,
  `payments`, `orders`, `profile`, `system` + area admin (`admin_catalog`,
  `admin_orders`, `admin_customers`, `admin_stats`) e `deps.py`.
- `app/services/` — logica di dominio (carts, checkout, orders, inventory, pricing,
  drops, catalog, analytics, auth, mailer) + `payments/` (base, mock, registry).
- `app/models/` — modelli SQLModel; `app/schemas/` — schemi Pydantic I/O.
- `app/core/` — `config.py` (settings), `security.py`, `errors.py`, `money.py`,
  `idempotency.py`, `redis_client.py`; `app/db/session.py` — engine/sessione.
- `app/seed/` — dati dimostrativi (`run.py`, `data.py`), idempotenti.
- `alembic/` + `alembic.ini` — migrazioni; `tests/` — suite pytest (Postgres reale,
  isolamento via TRUNCATE); `scripts/drop_contention.py` — prova di contesa sui drop.
- `Dockerfile` (multi-stage, utente non-root), `docker-entrypoint.sh`,
  `.dockerignore`, `pyproject.toml`, `requirements.txt`.

## Deploy

Da chiarire. L'immagine è pronta (`Dockerfile` + `docker-entrypoint.sh`: attende il
DB, applica le migrazioni, esegue il seed opzionale, avvia uvicorn con HEALTHCHECK su
`/health`) e i commenti citano un `docker-compose`, ma **nessun compose né manifest di
deploy è versionato in questo repo**. L'infra personale `~/projects/personal/hetzner/`
ospita altri servizi ma al momento non referenzia questo backend. Target di deploy
effettivo: da chiarire.

## CI / versioning / branch

- **CI: nessuna** — nessun `.github/workflows` né `bitbucket-pipelines.yml` nel repo
  (da predisporre se serve pipeline su Bitbucket). Lint/test si lanciano a mano
  (`ruff check .`, `pytest`).
- Versione applicativa `1.0.0` (`pyproject.toml` / `VERSION`). Nessun tag git presente.
- Branch di default: **`main`**. Storico attuale: un solo commit iniziale.

## Contesto

- Remote: GitHub `gmorsillo00/ecommerce-be` (`origin`); copia su Bitbucket `morsillo/personal-ecommerce-be` come remote `bitbucket`, secondario.
- Repo gemello frontend: `ecommerce-fe` (Angular 22 SSR "storefront", Tailwind) in
  `~/projects/personal/aurelia/frontend/`, consuma questa API.
- Parte dell'infrastruttura personale in `~/projects/personal/` (vedi README lì) e
  descritta nel README di `~/projects/personal/`.
- Segreti/credenziali: SOLO in `~/projects/personal/secrets/`, mai nel repo.
- Nota: `app/core/config.py` contiene **default di solo sviluppo** (es. `JWT_SECRET`,
  `ADMIN_PASSWORD`, `DEMO_CUSTOMER_PASSWORD`, secret dei webhook) usati come fallback
  quando la env non è impostata. Non sono credenziali reali e non c'è alcun file di
  segreti committato, ma in produzione vanno sovrascritti via ambiente (`JWT_SECRET`
  ha già una guardia che impedisce l'avvio in prod col valore di default).
- Il codice cita `docs/API_CONTRACT.md` e `docs/ORDER_STATE_MACHINE.md`, ma la
  cartella `docs/` non è presente nel repo: da chiarire.
