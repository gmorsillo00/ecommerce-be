"""Registro dei provider: un solo punto in cui si sceglie l'implementazione.

Aggiungere Stripe = scrivere `stripe.py` con una classe che soddisfa
`PaymentProvider`, registrarla qui e cambiare `PAYMENT_PROVIDER` nell'ambiente.
Nessun chiamante cambia.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from app.core.config import settings
from app.core.errors import AppError
from app.services.payments.base import PaymentProvider
from app.services.payments.mock import MockProvider

logger = logging.getLogger("app.payments")

#: name → factory. Le istanze sono senza stato, quindi si possono riusare.
_FACTORIES: dict[str, Callable[[], PaymentProvider]] = {
    "mock": MockProvider,
}

_instances: dict[str, PaymentProvider] = {}


def register_provider(name: str, factory: Callable[[], PaymentProvider]) -> None:
    """Aggiunge (o sostituisce) un provider. Usato dai test e dai provider reali."""
    _FACTORIES[name.strip().lower()] = factory
    _instances.pop(name.strip().lower(), None)


def available_providers() -> tuple[str, ...]:
    return tuple(sorted(_FACTORIES))


def get_provider(name: str | None = None) -> PaymentProvider:
    """Provider richiesto, o quello di configurazione (`PAYMENT_PROVIDER`).

    Un nome sconosciuto è un errore di configurazione, non un 4xx del cliente:
    in sviluppo si ricade sul mock con un log esplicito, in produzione si solleva.
    """
    key = (name or settings.PAYMENT_PROVIDER or "mock").strip().lower()
    if key in _instances:
        return _instances[key]
    factory = _FACTORIES.get(key)
    if factory is None:
        if settings.is_production:
            raise AppError(
                "PAYMENT_PROVIDER_UNKNOWN",
                f"Provider di pagamento «{key}» non registrato.",
                500,
                {"available": list(available_providers())},
            )
        logger.error("Provider di pagamento «%s» non registrato: uso il mock.", key)
        key, factory = "mock", MockProvider
    provider = factory()
    _instances[key] = provider
    return provider


__all__ = ["available_providers", "get_provider", "register_provider"]
