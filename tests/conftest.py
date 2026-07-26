"""Impianto della suite di test del backend.

Scelte e vincoli (in ordine di importanza):

1. **Database reale.** Lo schema è quello di produzione applicato con Alembic su
   `ecommerce_test`, sullo stesso Postgres del container. Niente SQLite: perderemmo
   `SELECT ... FOR UPDATE`, `JSONB`, `generate_series`, i `CHECK` e la ricerca full-text
   italiana — cioè esattamente le cose che questa suite deve verificare.

2. **La variabile d'ambiente si imposta prima di importare `app`.** `app.core.config`
   costruisce `settings` a import-time e `app.db.session` crea l'`engine` sulla base di
   `settings.DATABASE_URL`: se `os.environ` non è già a posto, i test scriverebbero sul
   database di sviluppo. Per questo il blocco di configurazione è in testa al file, prima
   di qualunque `import app...`, ed esiste una guardia che rifiuta di partire se l'URL
   non punta a un database il cui nome finisce per `_test`.

3. **Isolamento con TRUNCATE, non con rollback.** I servizi fanno `commit()` al loro
   interno (carrello, auth, recensioni, catalogo admin) e i test di concorrenza usano
   **due connessioni reali** con commit veri: una transazione esterna con rollback li
   renderebbe impossibili. `TRUNCATE ... RESTART IDENTITY CASCADE` prima di ogni test
   costa poco e rende ogni test indipendente dall'ordine.

4. **Webhook del provider mock catturati, non consegnati via HTTP.** Il mock, di suo,
   consegnerebbe l'evento firmato a `PAYMENT_WEBHOOK_URL` — che in questo ambiente è
   l'API di sviluppo, collegata al database di sviluppo. Il sink li accumula: il test
   decide **quando** consegnarli, e li consegna al `TestClient` passando dal vero
   endpoint `POST /api/v1/webhooks/payments` (firma inclusa). Così il percorso del
   webhook è quello di produzione e la delivery resta deterministica.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Iterator

# ---------------------------------------------------------------------------------------------
# Configurazione dell'ambiente: DEVE precedere ogni import di `app`.
# ---------------------------------------------------------------------------------------------

TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://ecommerce:ecommerce@localhost:5432/ecommerce_test",
)

if not TEST_DATABASE_URL.rstrip("/").endswith("_test"):  # pragma: no cover - guardia
    raise RuntimeError(
        "I test devono puntare a un database il cui nome finisce per «_test». "
        f"Ricevuto: {TEST_DATABASE_URL}"
    )

os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["ENV"] = "test"
os.environ["DEBUG"] = "false"
os.environ["JWT_SECRET"] = "test-only-secret-abbastanza-lungo-per-hmac-sha256"
os.environ["PAYMENT_WEBHOOK_SECRET"] = "test-webhook-secret"
# Consegna sincrona degli eventi del mock: nessun thread, nessuna attesa.
os.environ["PAYMENT_MOCK_SYNC_WEBHOOK"] = "1"
# Rete di sicurezza: se un evento sfuggisse al sink non deve finire sull'API di sviluppo.
os.environ["PAYMENT_WEBHOOK_URL"] = "http://127.0.0.1:9/mai-raggiungibile"
os.environ["EMAIL_ENABLED"] = "false"
os.environ["SEED_ON_START"] = "false"
# I test non devono inciampare nel rate limit di login/registrazione.
os.environ["RATE_LIMIT_LOGIN_PER_MINUTE"] = "100000"
os.environ["RATE_LIMIT_REGISTER_PER_HOUR"] = "100000"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlmodel import Session  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.security import create_access_token, sign_webhook  # noqa: E402
from app.db.session import SessionFactory, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import User  # noqa: E402
from app.services import auth as auth_service  # noqa: E402
from app.services.payments import mock as payments_mock  # noqa: E402

if engine.url.database != "ecommerce_test":  # pragma: no cover - guardia
    raise RuntimeError(f"engine collegato a «{engine.url.database}», non a ecommerce_test")

#: Prefisso dell'API (il contratto lo fissa a `/api/v1`).
V1 = settings.API_V1_PREFIX

#: Percorso del webhook dei pagamenti.
WEBHOOK_PATH = f"{V1}/webhooks/payments"


# ---------------------------------------------------------------------------------------------
# Isolamento
# ---------------------------------------------------------------------------------------------

_TABLES: tuple[str, ...] | None = None


def _all_tables() -> tuple[str, ...]:
    global _TABLES
    if _TABLES is None:
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            ).scalars()
            _TABLES = tuple(sorted(t for t in rows if t != "alembic_version"))
    return _TABLES


def truncate_all() -> None:
    """Svuota ogni tabella e riporta la sequenza dei numeri d'ordine a 1."""
    tables = ", ".join(f'"{t}"' for t in _all_tables())
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE TABLE {tables} RESTART IDENTITY CASCADE"))
        conn.execute(text("ALTER SEQUENCE order_number_seq RESTART WITH 1"))


@pytest.fixture(autouse=True)
def _clean_database() -> Iterator[None]:
    """Ogni test parte da un database vuoto: nessuna dipendenza dall'ordine."""
    truncate_all()
    auth_service.login_limiter.reset()
    auth_service.register_limiter.reset()
    yield


# ---------------------------------------------------------------------------------------------
# Sessione e client
# ---------------------------------------------------------------------------------------------


@pytest.fixture
def session() -> Iterator[Session]:
    """Sessione di test, separata da quella delle richieste HTTP.

    Deliberatamente **non** si sovrascrive `get_session`: le richieste usano una sessione
    propria, come in produzione. Il rovescio è che gli oggetti letti qui possono essere
    stantii dopo una chiamata HTTP (`expire_on_commit=False`): per questo esiste
    `refresh()` più sotto.
    """
    db = SessionFactory()
    try:
        yield db
    finally:
        db.rollback()
        db.close()


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def refresh(session: Session) -> Callable[..., None]:
    """`refresh(obj, ...)` rilegge gli oggetti dal database dopo una chiamata HTTP."""

    def _refresh(*objects: object) -> None:
        session.expire_all()
        for obj in objects:
            session.refresh(obj)  # type: ignore[arg-type]

    return _refresh


# ---------------------------------------------------------------------------------------------
# Autenticazione
# ---------------------------------------------------------------------------------------------


@pytest.fixture
def auth_headers() -> Callable[[User], dict[str, str]]:
    """Header `Authorization` per un utente, senza passare dal login.

    Firma un access token con le stesse primitive dell'applicazione: il percorso di
    verifica è quello reale, ma non si consumano tentativi di rate limit e non si
    inquinano le sessioni di refresh (che alcuni test contano).
    """

    def _headers(user: User) -> dict[str, str]:
        token, _ = create_access_token(subject=user.id, role=str(user.role))
        return {"Authorization": f"Bearer {token}"}

    return _headers


# ---------------------------------------------------------------------------------------------
# Eventi del provider di pagamento
# ---------------------------------------------------------------------------------------------


class CapturedEvents:
    """Eventi webhook emessi dal provider mock, in attesa di consegna.

    Il provider li firma davvero (`sign_webhook`), quindi consegnarli al `TestClient`
    esercita la verifica della firma esattamente come in produzione.
    """

    def __init__(self) -> None:
        self.pending: list[tuple[bytes, str]] = []
        self.delivered: list[tuple[bytes, str]] = []

    def __call__(self, body: bytes, signature: str) -> None:
        self.pending.append((body, signature))

    def __len__(self) -> int:
        return len(self.pending)

    def clear(self) -> None:
        self.pending.clear()
        self.delivered.clear()

    def deliver(self, client: TestClient, *, expected_status: int = 200) -> list[dict]:
        """Consegna tutti gli eventi pendenti al vero endpoint del webhook."""
        responses: list[dict] = []
        while self.pending:
            body, signature = self.pending.pop(0)
            response = client.post(
                WEBHOOK_PATH,
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Payment-Signature": signature,
                },
            )
            assert response.status_code == expected_status, response.text
            self.delivered.append((body, signature))
            responses.append(response.json())
        return responses

    def replay_last(self, client: TestClient) -> dict:
        """Riconsegna l'ultimo evento già consegnato (webhook duplicato)."""
        body, signature = self.delivered[-1]
        response = client.post(
            WEBHOOK_PATH,
            content=body,
            headers={"Content-Type": "application/json", "X-Payment-Signature": signature},
        )
        assert response.status_code == 200, response.text
        return response.json()


@pytest.fixture(autouse=True)
def events() -> Iterator[CapturedEvents]:
    """Dirotta gli eventi del mock in una lista, sempre (anche nei test che li ignorano)."""
    sink = CapturedEvents()
    payments_mock.set_event_sink(sink)
    try:
        yield sink
    finally:
        payments_mock.set_event_sink(None)


# ---------------------------------------------------------------------------------------------
# Utilità condivise
# ---------------------------------------------------------------------------------------------


def idem_key(label: str = "") -> str:
    """`Idempotency-Key` unica (il server ne pretende almeno 8 caratteri)."""
    return f"{label}-{uuid.uuid4()}" if label else str(uuid.uuid4())


def error_code(response) -> str:  # noqa: ANN001 - httpx.Response
    """Codice d'errore secondo API_CONTRACT (`{"error": {"code": ...}}`)."""
    payload = response.json()
    assert "error" in payload, payload
    return payload["error"]["code"]


def signed(body: bytes, *, secret: str | None = None, timestamp: int | None = None) -> dict[str, str]:
    """Header di firma per un corpo arbitrario (test del webhook)."""
    return {
        "Content-Type": "application/json",
        "X-Payment-Signature": sign_webhook(body, secret=secret, timestamp=timestamp),
    }


ADDRESS = {
    "first_name": "Mario",
    "last_name": "Rossi",
    "line1": "Via Roma 1",
    "city": "Milano",
    "province": "MI",
    "postal_code": "20121",
    "country_code": "IT",
}
