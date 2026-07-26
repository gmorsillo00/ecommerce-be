"""Provider mock: deterministico, pilotato dal numero di carta.

Serve a due scopi:
1. il frontend può provare **ogni** scenario senza toccare un PSP reale;
2. il percorso del webhook è quello di produzione — il mock firma davvero l'evento con
   `app.core.security.sign_webhook` e lo consegna a `PAYMENT_WEBHOOK_URL`, quindi il
   codice che verifica la firma non è mai «solo per i test».

Carte di test (vedi docs/API_CONTRACT.md § 5):

| numero              | esito                                                  |
|---------------------|--------------------------------------------------------|
| 4242424242424242    | successo immediato                                     |
| 4000000000000002    | rifiutata (`card_declined`)                            |
| 4000000000000995 / 4000000000009995 | fondi insufficienti (`insufficient_funds`) |
| 4000000000003220    | 3DS: `requires_action` + `next_action.redirect_url`    |
| altro numero valido per Luhn | successo                                      |
| numero non valido per Luhn | rifiutata (`invalid_number`)                    |
| data scaduta        | rifiutata (`expired_card`)                             |

Consegna dell'evento: thread demone (non blocca la risposta HTTP) con fallback
**in-process** se la chiamata HTTP non riesce, così l'ordine non resta mai appeso.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from typing import Any

import httpx

from app.core.config import settings
from app.core.security import sign_webhook, verify_webhook_signature
from app.models import PaymentStatus, RefundStatus, utcnow
from app.models.order import Order
from app.models.payment import Payment
from app.services.payments.base import (
    EVENT_FAILED,
    EVENT_REFUND_SUCCEEDED,
    EVENT_STATUS_MAP,
    EVENT_SUCCEEDED,
    CardInput,
    ConfirmResult,
    IntentResult,
    OutboundEvent,
    ProviderEvent,
    RefundResult,
    luhn_valid,
)

logger = logging.getLogger("app.payments.mock")

# --- carte di test --------------------------------------------------------------------------

CARD_SUCCESS = "4242424242424242"
CARDS_DECLINED = frozenset({"4000000000000002"})
#: Il contratto scrive `4000…9995`, il brief `4000000000000995`: accettiamo entrambe.
CARDS_INSUFFICIENT_FUNDS = frozenset({"4000000000000995", "4000000000009995"})
CARDS_REQUIRES_ACTION = frozenset({"4000000000003220"})

FAILURE_MESSAGES: dict[str, str] = {
    "card_declined": "Carta rifiutata dall'emittente.",
    "insufficient_funds": "Fondi insufficienti sulla carta.",
    "invalid_number": "Numero di carta non valido.",
    "expired_card": "Carta scaduta.",
}

#: Secondi simulati per il completamento della sfida 3DS (il cliente «conferma»).
THREE_DS_DELAY_SECONDS = 2.0
#: Ritardo minimo prima di consegnare l'evento: lascia respirare il commit del chiamante.
DEFAULT_EVENT_DELAY_SECONDS = 0.05

# --- consegna degli eventi ------------------------------------------------------------------

#: Consegna sincrona (comoda nei test): variabile d'ambiente o assegnazione dal codice.
SYNC_DELIVERY: bool = os.getenv("PAYMENT_MOCK_SYNC_WEBHOOK", "").strip().lower() in {"1", "true", "yes"}

#: Se impostato, riceve `(payload_bytes, signature)` invece di consegnare l'evento.
#: I test possono così passare l'evento firmato al proprio TestClient.
_event_sink: Callable[[bytes, str], None] | None = None

_HTTP_TIMEOUT = 5.0


def set_event_sink(sink: Callable[[bytes, str], None] | None) -> None:
    """Dirotta gli eventi emessi (uso previsto: test)."""
    global _event_sink
    _event_sink = sink


def serialize_event(payload: dict[str, Any]) -> tuple[bytes, str]:
    """`(corpo, header di firma)`. Si firmano **esattamente** i byte che verranno inviati."""
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str).encode("utf-8")
    return body, sign_webhook(body)


def deliver_events(events: Iterable[OutboundEvent] | Sequence[OutboundEvent], *, blocking: bool | None = None) -> None:
    """Consegna gli eventi emessi dal provider. Da chiamare **dopo il commit**.

    Non solleva mai: al massimo logga. Se la chiamata HTTP non riesce, l'evento viene
    applicato in-process (stessa funzione del webhook, firma verificata) perché un ordine
    non deve restare appeso per un problema di rete.
    """
    items = list(events or ())
    if not items:
        return
    sync = SYNC_DELIVERY if blocking is None else blocking
    for event in items:
        if sync:
            _deliver_one(event, sleep=False)
        else:
            threading.Thread(
                target=_deliver_one,
                args=(event,),
                kwargs={"sleep": True},
                name="mock-webhook-delivery",
                daemon=True,
            ).start()


def _deliver_one(event: OutboundEvent, *, sleep: bool) -> None:
    body, signature = serialize_event(event.payload)
    event_id = str(event.payload.get("id", "?"))
    if sleep:
        time.sleep(max(DEFAULT_EVENT_DELAY_SECONDS, event.delay_seconds))
    if _event_sink is not None:
        try:
            _event_sink(body, signature)
        except Exception:  # pragma: no cover - difensivo
            logger.exception("Sink degli eventi in errore (event_id=%s)", event_id)
        return
    try:
        response = httpx.post(
            settings.PAYMENT_WEBHOOK_URL,
            content=body,
            headers={"Content-Type": "application/json", "X-Payment-Signature": signature},
            timeout=_HTTP_TIMEOUT,
        )
        if response.status_code < 300:
            logger.info("Webhook mock consegnato via HTTP: %s (%s)", event_id, response.status_code)
            return
        logger.warning(
            "Webhook mock rifiutato dall'endpoint (%s): applico in-process %s",
            response.status_code,
            event_id,
        )
    except Exception as exc:
        logger.warning("Webhook mock non consegnabile (%s): applico in-process %s", exc, event_id)
    _apply_in_process(body, signature, event_id)


def _apply_in_process(body: bytes, signature: str, event_id: str) -> None:
    """Ultima rete di sicurezza: stesso codice del webhook, sessione nuova."""
    try:
        from app.db.session import session_scope
        from app.services.payments import process_webhook

        with session_scope() as session:
            process_webhook(session, payload=body, signature=signature)
        logger.info("Webhook mock applicato in-process: %s", event_id)
    except Exception:
        logger.exception("Applicazione in-process fallita per l'evento %s", event_id)


# --- provider -------------------------------------------------------------------------------


class MockProvider:
    """Implementazione di `PaymentProvider` senza rete verso l'esterno."""

    name = "mock"

    # -- intent ------------------------------------------------------------------------------

    def create_intent(self, *, order: Order, amount_cents: int, currency: str) -> IntentResult:
        ref = f"mock_pi_{uuid.uuid4().hex[:24]}"
        return IntentResult(
            provider_ref=ref,
            status=PaymentStatus.REQUIRES_PAYMENT,
            client_token=f"{ref}_secret_{uuid.uuid4().hex[:16]}",
            next_action=None,
        )

    # -- conferma ----------------------------------------------------------------------------

    def confirm(self, *, payment: Payment, card: CardInput) -> ConfirmResult:
        pan = card.number
        brand, last4 = card.brand, card.last4

        # Le carte «magiche» valgono per definizione: alcune non superano nemmeno Luhn
        # (es. 4000000000000995 nel brief), ma il loro scenario è il punto.
        if pan in CARDS_DECLINED:
            return self._failure(payment, card, "card_declined")
        if pan in CARDS_INSUFFICIENT_FUNDS:
            return self._failure(payment, card, "insufficient_funds")

        if not luhn_valid(pan):
            return self._failure(payment, card, "invalid_number")
        if card.is_expired:
            return self._failure(payment, card, "expired_card")

        if pan in CARDS_REQUIRES_ACTION:
            # 3DS: l'ordine avanzerà solo quando arriverà l'evento (sfida «completata»).
            redirect = f"/checkout/3ds/{payment.id}"
            next_action = {"type": "redirect", "url": redirect, "redirect_url": redirect}
            event = self._payment_event(
                EVENT_SUCCEEDED, payment, status=PaymentStatus.SUCCEEDED, card=card
            )
            return ConfirmResult(
                status=PaymentStatus.REQUIRES_ACTION,
                next_action=next_action,
                card_brand=brand,
                card_last4=last4,
                raw={"mock": True, "scenario": "requires_action", "next_action": next_action},
                events=(OutboundEvent(payload=event, delay_seconds=THREE_DS_DELAY_SECONDS),),
            )

        # 4242… e qualsiasi altro numero valido per Luhn: successo.
        event = self._payment_event(EVENT_SUCCEEDED, payment, status=PaymentStatus.SUCCEEDED, card=card)
        return ConfirmResult(
            status=PaymentStatus.SUCCEEDED,
            next_action=None,
            card_brand=brand,
            card_last4=last4,
            raw={"mock": True, "scenario": "succeeded", "brand": brand, "last4": last4},
            events=(OutboundEvent(payload=event),),
        )

    def _failure(self, payment: Payment, card: CardInput, code: str) -> ConfirmResult:
        message = FAILURE_MESSAGES.get(code, "Pagamento rifiutato.")
        event = self._payment_event(
            EVENT_FAILED,
            payment,
            status=PaymentStatus.FAILED,
            card=card,
            failure=(code, message),
        )
        return ConfirmResult(
            status=PaymentStatus.FAILED,
            card_brand=card.brand,
            card_last4=card.last4,
            failure_code=code,
            failure_message=message,
            raw={"mock": True, "scenario": code},
            events=(OutboundEvent(payload=event),),
        )

    # -- rimborso ----------------------------------------------------------------------------

    def refund(self, *, payment: Payment, amount_cents: int, reason: str | None) -> RefundResult:
        ref = f"mock_re_{uuid.uuid4().hex[:24]}"
        return RefundResult(
            provider_ref=ref,
            status=RefundStatus.SUCCEEDED,
            amount_cents=amount_cents,
            raw={"mock": True, "reason": reason, "provider_ref": ref},
        )

    # -- webhook -----------------------------------------------------------------------------

    def verify_webhook(self, payload: bytes, signature: str | None) -> bool:
        return verify_webhook_signature(payload, signature)

    def parse_event(self, payload: bytes) -> ProviderEvent:
        """Solleva `ValueError` su payload non interpretabile (il chiamante risponde 400)."""
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("payload non JSON") from exc
        if not isinstance(data, dict):
            raise ValueError("payload non è un oggetto JSON")

        event_id = str(data.get("id") or "").strip()
        event_type = str(data.get("type") or "").strip()
        if not event_id or not event_type:
            raise ValueError("evento senza id o type")

        obj = ((data.get("data") or {}).get("object") or {}) if isinstance(data.get("data"), dict) else {}
        if event_type in EVENT_STATUS_MAP:
            # La mappa è autorevole: `None` significa «evento informativo», non «deduci».
            status = EVENT_STATUS_MAP[event_type]
        else:
            try:
                status = PaymentStatus(str(obj.get("status")))
            except ValueError:
                status = None

        return ProviderEvent(
            event_id=event_id,
            event_type=event_type,
            status=status,
            payment_id=_as_uuid(obj.get("payment_id")),
            order_id=_as_uuid(obj.get("order_id")),
            provider_ref=str(obj.get("id")) if obj.get("id") else None,
            refund_id=_as_uuid(obj.get("refund_id")),
            amount_cents=_as_int(obj.get("amount_cents")),
            currency=str(obj.get("currency") or settings.CURRENCY),
            card_brand=_as_str(obj.get("card_brand")),
            card_last4=_as_str(obj.get("card_last4")),
            failure_code=_as_str(obj.get("failure_code")),
            failure_message=_as_str(obj.get("failure_message")),
            raw=data,
        )

    # -- costruzione degli eventi -------------------------------------------------------------

    def _payment_event(
        self,
        event_type: str,
        payment: Payment,
        *,
        status: PaymentStatus,
        card: CardInput | None = None,
        failure: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        return {
            "id": f"evt_{uuid.uuid4().hex}",
            "type": event_type,
            "provider": self.name,
            "created": int(utcnow().timestamp()),
            "data": {
                "object": {
                    "object": "payment_intent",
                    "id": payment.provider_ref or f"mock_pi_{payment.id.hex[:24]}",
                    "payment_id": str(payment.id),
                    "order_id": str(payment.order_id),
                    "amount_cents": int(payment.amount_cents),
                    "currency": payment.currency,
                    "status": str(status),
                    "card_brand": card.brand if card else payment.card_brand,
                    "card_last4": card.last4 if card else payment.card_last4,
                    "failure_code": failure[0] if failure else None,
                    "failure_message": failure[1] if failure else None,
                }
            },
        }

    def refund_event(self, payment: Payment, *, refund_id: uuid.UUID, amount_cents: int) -> dict[str, Any]:
        return {
            "id": f"evt_{uuid.uuid4().hex}",
            "type": EVENT_REFUND_SUCCEEDED,
            "provider": self.name,
            "created": int(utcnow().timestamp()),
            "data": {
                "object": {
                    "object": "refund",
                    "id": payment.provider_ref or f"mock_pi_{payment.id.hex[:24]}",
                    "refund_id": str(refund_id),
                    "payment_id": str(payment.id),
                    "order_id": str(payment.order_id),
                    "amount_cents": int(amount_cents),
                    "currency": payment.currency,
                    "status": str(RefundStatus.SUCCEEDED),
                }
            },
        }


# --- utilità di parsing ---------------------------------------------------------------------


def _as_uuid(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


__all__ = [
    "CARDS_DECLINED",
    "CARDS_INSUFFICIENT_FUNDS",
    "CARDS_REQUIRES_ACTION",
    "CARD_SUCCESS",
    "THREE_DS_DELAY_SECONDS",
    "MockProvider",
    "deliver_events",
    "serialize_event",
    "set_event_sink",
]
