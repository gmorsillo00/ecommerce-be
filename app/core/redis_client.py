"""Client Redis con **degrado controllato**.

Redis serve per tre cose che con un solo processo non servivano e con i drop sì:

1. **sala d'attesa** — contatore di posizioni e finestra di ammissione condivisi fra i worker;
2. **rate limit** — quello in memoria di processo non limita nulla appena ci sono più worker;
3. **cache di lettura** — migliaia di countdown non devono interrogare Postgres.

Principio: **se Redis non c'è, il negozio non si ferma.** Ogni funzione qui degrada in modo
esplicito e documentato, perché una cache indisponibile non è una buona ragione per non
vendere. L'unica eccezione è la sala d'attesa: senza stato condiviso non si può ammettere a
scaglioni, quindi si passa in "porte aperte" e restano comunque attivi i controlli autorevoli
(finestra del drop, limite per cliente, UPDATE atomico sullo stock) che vivono in Postgres.
"""

import contextlib
import logging
from typing import Any

import redis

from app.core.config import settings

logger = logging.getLogger("app.redis")

_client: redis.Redis | None = None
_unavailable_logged = False


def get_client() -> redis.Redis | None:
    """Client condiviso, `None` se Redis è disattivato o non raggiungibile."""
    global _client, _unavailable_logged

    if not settings.REDIS_ENABLED:
        return None
    if _client is not None:
        return _client

    try:
        client = redis.Redis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
            # Sotto raffica una connessione morta non deve far cadere la richiesta.
            retry_on_timeout=False,
            health_check_interval=30,
        )
        client.ping()
    except Exception as exc:  # noqa: BLE001
        if not _unavailable_logged:
            logger.warning("Redis non raggiungibile (%s): funzioni degradate", exc)
            _unavailable_logged = True
        return None

    _client = client
    _unavailable_logged = False
    return client


def is_available() -> bool:
    return get_client() is not None


def reset_client() -> None:
    """Per i test: forza la riconnessione alla prossima chiamata."""
    global _client, _unavailable_logged
    _client = None
    _unavailable_logged = False


# --- cache di lettura -----------------------------------------------------------------------


def cache_get(key: str) -> str | None:
    client = get_client()
    if client is None:
        return None
    try:
        return client.get(key)
    except Exception:  # noqa: BLE001
        return None


def cache_set(key: str, value: str, ttl_seconds: int) -> None:
    client = get_client()
    if client is None:
        return
    # Una cache che non scrive non è un motivo per non vendere.
    with contextlib.suppress(Exception):
        client.setex(key, ttl_seconds, value)


def cache_delete(*keys: str) -> None:
    client = get_client()
    if client is None or not keys:
        return
    with contextlib.suppress(Exception):
        client.delete(*keys)


def cache_delete_prefix(prefix: str) -> int:
    """Invalidazione per prefisso con `SCAN` (mai `KEYS`: blocca il server)."""
    client = get_client()
    if client is None:
        return 0
    removed = 0
    try:
        for key in client.scan_iter(match=f"{prefix}*", count=200):
            client.delete(key)
            removed += 1
    except Exception:  # noqa: BLE001
        return removed
    return removed


# --- rate limit a finestra fissa -------------------------------------------------------------

_RATE_LIMIT_LUA = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return current
"""


def rate_limit_hit(key: str, window_seconds: int) -> int | None:
    """Incrementa il contatore della finestra e lo restituisce. `None` se Redis manca.

    `INCR` + `EXPIRE` in uno script: senza atomicità una raffica può creare una chiave
    senza scadenza e bloccare l'utente per sempre.
    """
    client = get_client()
    if client is None:
        return None
    try:
        return int(client.eval(_RATE_LIMIT_LUA, 1, key, window_seconds))
    except Exception:  # noqa: BLE001
        return None


# --- primitive per la sala d'attesa ---------------------------------------------------------


def queue_position(drop_slug: str, user_id: str) -> int | None:
    """Posizione stabile in coda: la prima richiesta la assegna, le successive la rileggono.

    `HSETNX` rende l'assegnazione idempotente: ricaricare la pagina non fa perdere il posto,
    che è esattamente ciò che l'utente teme durante un drop.
    """
    client = get_client()
    if client is None:
        return None
    positions_key = f"drop:{drop_slug}:positions"
    counter_key = f"drop:{drop_slug}:counter"
    try:
        existing = client.hget(positions_key, user_id)
        if existing is not None:
            return int(existing)
        position = int(client.incr(counter_key))
        if not client.hsetnx(positions_key, user_id, position):
            return int(client.hget(positions_key, user_id))
        return position
    except Exception:  # noqa: BLE001
        return None


def queue_admitted_count(drop_slug: str) -> int | None:
    client = get_client()
    if client is None:
        return None
    try:
        value = client.get(f"drop:{drop_slug}:admitted")
        return int(value or 0)
    except Exception:  # noqa: BLE001
        return None


def queue_admit(drop_slug: str, count: int) -> int | None:
    """Alza la soglia di ammissione di `count` posizioni. Chiamata dal ticker di apertura."""
    client = get_client()
    if client is None:
        return None
    try:
        return int(client.incrby(f"drop:{drop_slug}:admitted", count))
    except Exception:  # noqa: BLE001
        return None


def queue_reset(drop_slug: str) -> None:
    cache_delete(
        f"drop:{drop_slug}:positions",
        f"drop:{drop_slug}:counter",
        f"drop:{drop_slug}:admitted",
    )


def info() -> dict[str, Any]:
    """Diagnostica per /health."""
    client = get_client()
    if client is None:
        return {"available": False}
    try:
        raw = client.info(section="memory")
        return {"available": True, "used_memory_human": raw.get("used_memory_human")}
    except Exception:  # noqa: BLE001
        return {"available": False}
