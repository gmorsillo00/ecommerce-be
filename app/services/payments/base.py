"""Astrazione del provider di pagamento.

Il resto dell'applicazione conosce **solo** questi tipi: aggiungere Stripe domani
significa scrivere una nuova classe che soddisfa `PaymentProvider` e registrarla in
`registry.py`, senza toccare i chiamanti.

Regole di sicurezza applicate qui:
- `CardInput` non finisce **mai** nei log: `__repr__`/`__str__` mostrano solo brand e
  ultimi 4 (il PAN completo esiste solo nella memoria della richiesta);
- gli importi sono interi in centesimi;
- gli eventi in uscita (webhook emessi dal mock) sono dati inerti (`OutboundEvent`):
  chi li produce non fa I/O, li consegna il chiamante **dopo il commit**.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from app.models import PaymentStatus, RefundStatus, utcnow
from app.models.order import Order
from app.models.payment import Payment

# --- tipi di evento (nomi in stile Stripe: il codice a valle non cambierà) -------------------

EVENT_SUCCEEDED = "payment_intent.succeeded"
EVENT_FAILED = "payment_intent.payment_failed"
EVENT_REQUIRES_ACTION = "payment_intent.requires_action"
EVENT_PROCESSING = "payment_intent.processing"
EVENT_CANCELED = "payment_intent.canceled"
EVENT_REFUND_SUCCEEDED = "refund.succeeded"
EVENT_REFUND_FAILED = "refund.failed"

#: Da tipo di evento a stato del pagamento. `None` = evento informativo, nessuno stato.
EVENT_STATUS_MAP: dict[str, PaymentStatus | None] = {
    EVENT_SUCCEEDED: PaymentStatus.SUCCEEDED,
    EVENT_FAILED: PaymentStatus.FAILED,
    EVENT_REQUIRES_ACTION: PaymentStatus.REQUIRES_ACTION,
    EVENT_PROCESSING: PaymentStatus.PROCESSING,
    EVENT_CANCELED: PaymentStatus.CANCELED,
    EVENT_REFUND_SUCCEEDED: None,
    EVENT_REFUND_FAILED: None,
}

# --- carta ----------------------------------------------------------------------------------

_NON_DIGITS = re.compile(r"[^0-9]")


def digits_only(value: str) -> str:
    return _NON_DIGITS.sub("", value or "")


def luhn_valid(number: str) -> bool:
    """Checksum di Luhn. Filtro di sanità, non una garanzia di incasso."""
    pan = digits_only(number)
    if len(pan) < 12 or len(pan) > 19:
        return False
    total = 0
    for index, char in enumerate(reversed(pan)):
        digit = ord(char) - 48
        if index % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def detect_brand(number: str) -> str:
    """Brand dedotto dai primi digit (IIN). Solo per mostrarlo in interfaccia."""
    pan = digits_only(number)
    if not pan:
        return "unknown"
    two = int(pan[:2]) if len(pan) >= 2 else 0
    four = int(pan[:4]) if len(pan) >= 4 else 0
    if pan[0] == "4":
        return "visa"
    if 51 <= two <= 55 or 2221 <= four <= 2720:
        return "mastercard"
    if two in (34, 37):
        return "amex"
    if pan.startswith("6011") or two == 65 or 644 <= int(pan[:3] or 0) <= 649:
        return "discover"
    if two in (36, 38) or 300 <= int(pan[:3] or 0) <= 305:
        return "diners"
    if four in (3528, 3589) or pan.startswith("35"):
        return "jcb"
    return "unknown"


@dataclass(frozen=True)
class CardInput:
    """Dati di carta in transito. **Non persistere, non loggare.**"""

    number: str
    exp_month: int
    exp_year: int
    cvc: str = ""
    holder_name: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "number", digits_only(self.number))
        object.__setattr__(self, "cvc", digits_only(self.cvc))

    @property
    def last4(self) -> str:
        return self.number[-4:] if len(self.number) >= 4 else ""

    @property
    def brand(self) -> str:
        return detect_brand(self.number)

    @property
    def is_luhn_valid(self) -> bool:
        return luhn_valid(self.number)

    @property
    def is_expired(self) -> bool:
        now = utcnow()
        if not (1 <= self.exp_month <= 12):
            return True
        year = self.exp_year if self.exp_year > 99 else 2000 + self.exp_year
        if year < now.year:
            return True
        return year == now.year and self.exp_month < now.month

    def masked(self) -> str:
        return f"{self.brand}/****{self.last4}"

    # Un log accidentale (o un traceback) non deve mai contenere il PAN o il CVV.
    def __repr__(self) -> str:  # pragma: no cover - difensivo
        return f"CardInput({self.masked()}, exp={self.exp_month:02d}/{self.exp_year})"

    __str__ = __repr__


# --- risultati ------------------------------------------------------------------------------


@dataclass(frozen=True)
class OutboundEvent:
    """Evento webhook che il provider vuole far arrivare all'API.

    Costruito durante la transazione, **consegnato dopo il commit** (vedi
    `app.services.payments.deliver_events`).
    """

    payload: dict[str, Any]
    delay_seconds: float = 0.0


@dataclass(frozen=True)
class IntentResult:
    provider_ref: str
    status: PaymentStatus
    client_token: str
    next_action: dict[str, Any] | None = None


@dataclass(frozen=True)
class ConfirmResult:
    status: PaymentStatus
    next_action: dict[str, Any] | None = None
    card_brand: str | None = None
    card_last4: str | None = None
    failure_code: str | None = None
    failure_message: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    #: Eventi che il provider emetterà (il mock si autonotifica via webhook firmato).
    events: tuple[OutboundEvent, ...] = ()


@dataclass(frozen=True)
class RefundResult:
    provider_ref: str
    status: RefundStatus
    amount_cents: int
    failure_code: str | None = None
    failure_message: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    events: tuple[OutboundEvent, ...] = ()


@dataclass(frozen=True)
class ProviderEvent:
    """Evento del provider già normalizzato (l'esito del `parse_event`)."""

    event_id: str
    event_type: str
    status: PaymentStatus | None = None
    payment_id: uuid.UUID | None = None
    order_id: uuid.UUID | None = None
    provider_ref: str | None = None
    refund_id: uuid.UUID | None = None
    amount_cents: int | None = None
    currency: str = "EUR"
    card_brand: str | None = None
    card_last4: str | None = None
    failure_code: str | None = None
    failure_message: str | None = None
    occurred_at: datetime = field(default_factory=utcnow)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_refund(self) -> bool:
        return self.event_type.startswith("refund.")


# --- protocollo -----------------------------------------------------------------------------


@runtime_checkable
class PaymentProvider(Protocol):
    """Contratto minimo di un provider. Nessuna implementazione qui."""

    name: str

    def create_intent(self, *, order: Order, amount_cents: int, currency: str) -> IntentResult: ...

    def confirm(self, *, payment: Payment, card: CardInput) -> ConfirmResult: ...

    def refund(self, *, payment: Payment, amount_cents: int, reason: str | None) -> RefundResult: ...

    def parse_event(self, payload: bytes) -> ProviderEvent: ...

    def verify_webhook(self, payload: bytes, signature: str | None) -> bool: ...


__all__ = [
    "EVENT_CANCELED",
    "EVENT_FAILED",
    "EVENT_PROCESSING",
    "EVENT_REFUND_FAILED",
    "EVENT_REFUND_SUCCEEDED",
    "EVENT_REQUIRES_ACTION",
    "EVENT_STATUS_MAP",
    "EVENT_SUCCEEDED",
    "CardInput",
    "ConfirmResult",
    "IntentResult",
    "OutboundEvent",
    "PaymentProvider",
    "ProviderEvent",
    "RefundResult",
    "detect_brand",
    "digits_only",
    "luhn_valid",
]
