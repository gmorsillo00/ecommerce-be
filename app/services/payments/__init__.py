"""Sottosistema pagamenti: intent, conferma, webhook, rimborsi.

Principi (non negoziabili, vedi `.claude/agents/payments-engineer.md`):

1. **Il webhook è la fonte di verità**: `orders.status → paid` avviene solo qui, su evento
   verificato. La risposta sincrona di `confirm` aggiorna il pagamento, non l'ordine.
2. **Firma prima del parsing**, confronto a tempo costante + finestra temporale
   (`app.core.security.verify_webhook_signature`).
3. **Idempotenza a due livelli**: `Idempotency-Key` sulle richieste (router) e
   `(provider, event_id)` unico su `webhook_events` per gli eventi in arrivo.
4. **Eventi fuori ordine**: nessuna retrocessione di stato. Si logga e si risponde 200,
   altrimenti il provider ritenta all'infinito.
5. **Importi verificati**: se l'evento non combacia con ordine e pagamento →
   `payment.needs_review = True`, log a livello error, **nessuna** conferma.
6. **Rimborsi**: una riga in `refunds` per rimborso, somma mai oltre l'incassato.
7. Mai loggare PAN, CVV o token: solo brand e ultimi 4.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core.errors import AppError, conflict, not_found, validation
from app.models import (
    ActorType,
    Order,
    OrderStatus,
    Payment,
    PaymentMethod,
    PaymentStatus,
    Refund,
    RefundStatus,
    WebhookEvent,
    utcnow,
)
from app.services import orders
from app.services.payments.base import (
    CardInput,
    ConfirmResult,
    IntentResult,
    OutboundEvent,
    PaymentProvider,
    ProviderEvent,
    RefundResult,
)
from app.services.payments.mock import deliver_events, serialize_event, set_event_sink
from app.services.payments.registry import get_provider, register_provider

logger = logging.getLogger("app.payments")

_P = PaymentStatus

#: Stati del pagamento: **nessuna transizione all'indietro**.
#: `failed → succeeded` è permesso (ritentativo del cliente o evento fuori ordine),
#: `succeeded → failed` no: sarebbe una retrocessione.
PAYMENT_LEGAL_TRANSITIONS: dict[PaymentStatus, frozenset[PaymentStatus]] = {
    _P.REQUIRES_PAYMENT: frozenset(
        {_P.REQUIRES_ACTION, _P.PROCESSING, _P.SUCCEEDED, _P.FAILED, _P.CANCELED}
    ),
    _P.REQUIRES_ACTION: frozenset({_P.PROCESSING, _P.SUCCEEDED, _P.FAILED, _P.CANCELED}),
    _P.PROCESSING: frozenset({_P.REQUIRES_ACTION, _P.SUCCEEDED, _P.FAILED, _P.CANCELED}),
    _P.FAILED: frozenset({_P.REQUIRES_PAYMENT, _P.REQUIRES_ACTION, _P.PROCESSING, _P.SUCCEEDED}),
    _P.SUCCEEDED: frozenset({_P.REFUNDED, _P.PARTIALLY_REFUNDED}),
    _P.PARTIALLY_REFUNDED: frozenset({_P.REFUNDED}),
    _P.CANCELED: frozenset(),
    _P.REFUNDED: frozenset(),
}

#: Pagamenti che hanno incassato: da qui si può rimborsare.
CAPTURED_STATUSES: frozenset[PaymentStatus] = frozenset(
    {_P.SUCCEEDED, _P.PARTIALLY_REFUNDED, _P.REFUNDED}
)

#: Stati dell'ordine in cui un pagamento può ancora essere tentato.
PAYABLE_ORDER_STATUSES: frozenset[OrderStatus] = frozenset(
    {OrderStatus.PENDING_PAYMENT, OrderStatus.PAYMENT_FAILED}
)


@dataclass
class ConfirmOutcome:
    """Esito della conferma sincrona. `events` va consegnato **dopo il commit**."""

    payment: Payment
    order: Order
    status: PaymentStatus
    next_action: dict[str, Any] | None = None
    failure_code: str | None = None
    failure_message: str | None = None
    events: tuple[OutboundEvent, ...] = ()

    @property
    def failed(self) -> bool:
        return self.status == _P.FAILED

    @property
    def order_number(self) -> str:
        return self.order.number

    @property
    def order_status(self) -> str:
        return str(self.order.status)


# --- lettura --------------------------------------------------------------------------------


def get_payment(session: Session, payment_id: uuid.UUID | str, *, for_update: bool = False) -> Payment:
    try:
        pid = payment_id if isinstance(payment_id, uuid.UUID) else uuid.UUID(str(payment_id))
    except (ValueError, TypeError) as exc:
        raise not_found("Pagamento") from exc
    statement = select(Payment).where(Payment.id == pid)
    if for_update:
        statement = statement.with_for_update(of=Payment)
    payment = session.exec(statement).first()
    if payment is None:
        raise not_found("Pagamento", payment_id=str(pid))
    return payment


def latest_payment(session: Session, order: Order) -> Payment | None:
    return orders.get_order_payment(session, order)


def refunded_total_cents(session: Session, order: Order) -> int:
    """Somma dei rimborsi non falliti: la tabella `refunds` è la sorgente di verità."""
    total = session.execute(
        select(func.coalesce(func.sum(Refund.amount_cents), 0)).where(
            Refund.order_id == order.id, Refund.status != RefundStatus.FAILED
        )
    ).scalar_one()
    return int(total or 0)


# --- intent ---------------------------------------------------------------------------------


def create_payment_intent(
    session: Session,
    order: Order,
    *,
    amount_cents: int | None = None,
    currency: str | None = None,
    provider_name: str | None = None,
) -> tuple[Payment, IntentResult]:
    """Crea il `Payment` in `requires_payment` e l'intent lato provider.

    Usato dal checkout: restituisce anche `client_token` e `next_action` per la risposta.
    """
    provider = get_provider(provider_name)
    amount = int(amount_cents if amount_cents is not None else order.total_cents)
    if amount <= 0:
        raise validation("Importo del pagamento non valido.", amount_cents=amount)
    money = currency or order.currency

    payment = Payment(
        order_id=order.id,
        provider=provider.name,
        status=_P.REQUIRES_PAYMENT,
        amount_cents=amount,
        currency=money,
    )
    result = provider.create_intent(order=order, amount_cents=amount, currency=money)
    payment.provider_ref = result.provider_ref
    payment.status = result.status
    payment.raw = {"intent": {"provider_ref": result.provider_ref, "next_action": result.next_action}}
    session.add(payment)
    session.flush()
    logger.info(
        "Intent creato per l'ordine %s: %s %s %d",
        order.number,
        provider.name,
        result.provider_ref,
        amount,
    )
    return payment, result


# --- conferma -------------------------------------------------------------------------------


def confirm_payment(
    session: Session,
    *,
    payment: Payment,
    card: CardInput,
    provider_name: str | None = None,
) -> ConfirmOutcome:
    """Conferma sincrona presso il provider. **Non** cambia lo stato dell'ordine.

    L'ordine avanza solo quando arriva l'evento firmato (regola 1). Il chiamante deve
    fare `commit()` e poi consegnare `outcome.events`.
    """
    order = session.get(Order, payment.order_id)
    if order is None:  # pragma: no cover - integrità referenziale
        raise not_found("Ordine")

    current = _P(payment.status)
    if current in CAPTURED_STATUSES:
        # Già incassato: risposta idempotente, nessuna seconda chiamata al provider.
        logger.info("Conferma su pagamento già incassato %s: nessun effetto", payment.id)
        return ConfirmOutcome(payment=payment, order=order, status=current)
    if current == _P.CANCELED:
        raise conflict("PAYMENT_CANCELED", "Il pagamento è stato annullato: creane uno nuovo.")
    if OrderStatus(order.status) not in PAYABLE_ORDER_STATUSES:
        raise conflict(
            "ORDER_NOT_PAYABLE",
            f"L'ordine è nello stato «{order.status}»: non è più pagabile.",
            order_status=str(order.status),
        )

    provider = get_provider(provider_name or payment.provider)
    if not payment.provider_ref:
        # Robustezza: un intent mancante non deve bloccare il cliente.
        intent = provider.create_intent(
            order=order, amount_cents=payment.amount_cents, currency=payment.currency
        )
        payment.provider_ref = intent.provider_ref
        payment.provider = provider.name

    result: ConfirmResult = provider.confirm(payment=payment, card=card)
    _apply_confirm_result(session, payment, result)

    logger.info(
        "Conferma pagamento %s (ordine %s): %s%s [%s]",
        payment.id,
        order.number,
        result.status,
        f" ({result.failure_code})" if result.failure_code else "",
        card.masked(),  # brand/****last4: nessun PAN nei log
    )
    return ConfirmOutcome(
        payment=payment,
        order=order,
        status=_P(result.status),
        next_action=result.next_action,
        failure_code=result.failure_code,
        failure_message=result.failure_message,
        events=result.events,
    )


def _apply_confirm_result(session: Session, payment: Payment, result: ConfirmResult) -> None:
    payment.method = payment.method or PaymentMethod.CARD
    payment.card_brand = result.card_brand or payment.card_brand
    payment.card_last4 = result.card_last4 or payment.card_last4
    payment.failure_code = result.failure_code
    payment.failure_message = result.failure_message
    raw = dict(payment.raw or {})
    raw["confirm"] = result.raw  # solo brand/last4/scenario: mai PAN o CVV
    payment.raw = raw
    target = _P(result.status)
    if target != _P(payment.status) and target in PAYMENT_LEGAL_TRANSITIONS.get(
        _P(payment.status), frozenset()
    ):
        payment.status = target
    if target == _P.SUCCEEDED:
        payment.captured_at = payment.captured_at or utcnow()
    payment.updated_at = utcnow()
    session.add(payment)
    session.flush()


# --- webhook --------------------------------------------------------------------------------


def process_webhook(
    session: Session,
    *,
    payload: bytes,
    signature: str | None,
    provider_name: str | None = None,
) -> dict[str, Any]:
    """Elabora un evento in arrivo. Risponde sempre in fretta.

    - firma non valida → `AppError` 400 (prima di qualunque parsing);
    - evento duplicato `(provider, event_id)` → 200 senza effetti;
    - evento fuori ordine / non applicabile → 200, log, `webhook_events.error` valorizzato;
    - importo discordante → `payment.needs_review = True`, log error, nessuna conferma.
    """
    provider = get_provider(provider_name)

    if not provider.verify_webhook(payload, signature):
        logger.warning("Webhook scartato: firma non valida (%d byte)", len(payload or b""))
        raise AppError("INVALID_SIGNATURE", "Firma del webhook non valida.", 400)

    try:
        event = provider.parse_event(payload)
    except Exception as exc:
        logger.warning("Webhook con payload non interpretabile: %s", exc)
        raise AppError("INVALID_PAYLOAD", "Payload del webhook non interpretabile.", 400) from exc

    row = WebhookEvent(
        provider=provider.name,
        event_id=event.event_id,
        event_type=event.event_type,
        payload=event.raw,
        signature_valid=True,
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        # Vincolo unico (provider, event_id): già elaborato, nessun effetto.
        logger.info("Webhook duplicato ignorato: %s/%s", provider.name, event.event_id)
        return {"received": True}

    try:
        note = _apply_event(session, provider, event)
    except AppError as exc:
        # Transizione illegale o conflitto: l'evento non è applicabile, ma è stato
        # ricevuto. Rispondere 4xx farebbe ritentare il provider all'infinito.
        note = f"{exc.code}: {exc.message}"
        logger.warning("Evento %s non applicato — %s", event.event_id, note)

    row.error = note
    row.processed_at = utcnow()
    session.add(row)
    session.flush()
    return {"received": True}


def _apply_event(session: Session, provider: PaymentProvider, event: ProviderEvent) -> str | None:
    """Applica l'evento. Ritorna una nota diagnostica (o `None` se tutto liscio)."""
    if event.is_refund:
        return _apply_refund_event(session, event)

    payment = _find_event_payment(session, provider, event)
    if payment is None:
        logger.warning(
            "Evento %s per un pagamento sconosciuto (ref=%s, payment_id=%s)",
            event.event_id,
            event.provider_ref,
            event.payment_id,
        )
        return "payment_not_found"

    order = session.get(Order, payment.order_id, with_for_update=True)
    if order is None:  # pragma: no cover - integrità referenziale
        return "order_not_found"

    if event.amount_cents is not None and event.amount_cents not in {
        payment.amount_cents,
        order.total_cents,
    }:
        # Regola 5: discrepanza di importo ⇒ non si conferma nulla.
        payment.needs_review = True
        session.add(payment)
        session.flush()
        logger.error(
            "Importo dell'evento %s incoerente: evento=%d pagamento=%d ordine=%d (needs_review)",
            event.event_id,
            event.amount_cents,
            payment.amount_cents,
            order.total_cents,
        )
        return "amount_mismatch"

    target = event.status
    if target is None:
        return "informational"

    current = _P(payment.status)
    if target != current and target not in PAYMENT_LEGAL_TRANSITIONS.get(current, frozenset()):
        # Evento fuori ordine (es. `failed` dopo `succeeded`): mai retrocedere.
        logger.warning(
            "Evento %s fuori ordine per il pagamento %s: %s → %s ignorato",
            event.event_id,
            payment.id,
            current,
            target,
        )
        return "out_of_order"

    if target != current:
        payment.status = target
        payment.updated_at = utcnow()
        if target == _P.SUCCEEDED:
            payment.captured_at = payment.captured_at or event.occurred_at
            payment.failure_code = None
            payment.failure_message = None
        if target == _P.FAILED:
            payment.failure_code = event.failure_code or payment.failure_code
            payment.failure_message = event.failure_message or payment.failure_message
        if event.card_brand:
            payment.card_brand = event.card_brand
        if event.card_last4:
            payment.card_last4 = event.card_last4
        payment.method = payment.method or PaymentMethod.CARD
        raw = dict(payment.raw or {})
        raw["last_event"] = {"id": event.event_id, "type": event.event_type}
        payment.raw = raw
        session.add(payment)
        session.flush()

    return _reconcile_order(session, order, payment, event)


def _reconcile_order(
    session: Session, order: Order, payment: Payment, event: ProviderEvent
) -> str | None:
    """Porta l'ordine allo stato implicato dal pagamento, se la transizione è legale."""
    status = _P(payment.status)
    if status == _P.SUCCEEDED:
        target = OrderStatus.PAID
    elif status == _P.FAILED:
        target = OrderStatus.PAYMENT_FAILED
    else:
        return None

    current = OrderStatus(order.status)
    if not orders.can_transition(current, target):
        logger.info(
            "Ordine %s già in «%s»: evento %s non modifica lo stato (%s non applicabile)",
            order.number,
            current,
            event.event_id,
            target,
        )
        return "order_transition_not_applicable"

    orders.transition(
        session,
        order,
        target,
        actor_type=ActorType.WEBHOOK,
        message=f"Evento {event.event_type}",
        meta={
            "event_id": event.event_id,
            "event_type": event.event_type,
            "provider": payment.provider,
            "provider_ref": payment.provider_ref,
            "amount_cents": event.amount_cents if event.amount_cents is not None else payment.amount_cents,
            "payment_id": str(payment.id),
        },
    )
    return None


def _apply_refund_event(session: Session, event: ProviderEvent) -> str | None:
    """Conferma un rimborso già registrato. I rimborsi nascono sempre da noi."""
    if event.refund_id is None:
        return "refund_id_missing"
    refund = session.get(Refund, event.refund_id)
    if refund is None:
        logger.warning("Evento di rimborso %s per una riga inesistente", event.event_id)
        return "refund_not_found"
    target = (
        RefundStatus.SUCCEEDED if event.event_type.endswith("succeeded") else RefundStatus.FAILED
    )
    if refund.status == target:
        return "refund_already_final"
    if refund.status == RefundStatus.SUCCEEDED and target == RefundStatus.FAILED:
        logger.warning("Evento di rimborso fuori ordine per %s: ignorato", refund.id)
        return "out_of_order"
    refund.status = target
    refund.updated_at = utcnow()
    session.add(refund)
    session.flush()
    return None


def _find_event_payment(
    session: Session, provider: PaymentProvider, event: ProviderEvent
) -> Payment | None:
    """Pagamento dell'evento, con lock: gli eventi dello stesso intent si serializzano."""
    if event.payment_id is not None:
        statement = select(Payment).where(Payment.id == event.payment_id).with_for_update(of=Payment)
        payment = session.exec(statement).first()
        if payment is not None:
            return payment
    if event.provider_ref:
        statement = (
            select(Payment)
            .where(Payment.provider == provider.name, Payment.provider_ref == event.provider_ref)
            .with_for_update(of=Payment)
        )
        return session.exec(statement).first()
    return None


# --- rimborsi -------------------------------------------------------------------------------


def record_refund(
    session: Session,
    order: Order,
    *,
    amount_cents: int,
    reason: str | None = None,
    actor_id: uuid.UUID | None = None,
    provider_name: str | None = None,
) -> Refund:
    """Registra **una** riga di rimborso e aggiorna i totali. Nessuna transizione d'ordine.

    Invariante: la somma dei rimborsi non supera mai l'incassato (né il totale d'ordine).
    """
    payment = _capturable_payment(session, order)
    if payment is None:
        raise conflict("NO_CAPTURED_PAYMENT", "Nessun incasso da rimborsare su questo ordine.")

    amount = int(amount_cents)
    if amount <= 0:
        raise validation("L'importo del rimborso deve essere positivo.", amount_cents=amount)

    already = refunded_total_cents(session, order)
    captured = min(int(payment.amount_cents), int(order.total_cents))
    refundable = captured - already
    if amount > refundable:
        raise AppError(
            "REFUND_EXCEEDS_CAPTURED",
            "Il rimborso supera l'importo incassato.",
            409,
            {
                "captured_cents": captured,
                "refunded_cents": already,
                "requested_cents": amount,
                "refundable_cents": max(0, refundable),
            },
        )

    provider = get_provider(provider_name or payment.provider)
    result: RefundResult = provider.refund(payment=payment, amount_cents=amount, reason=reason)
    if result.status == RefundStatus.FAILED:
        logger.error(
            "Rimborso rifiutato dal provider per l'ordine %s: %s",
            order.number,
            result.failure_code,
        )
        raise AppError(
            "REFUND_FAILED",
            result.failure_message or "Il provider ha rifiutato il rimborso.",
            409,
            {"failure_code": result.failure_code},
        )

    refund = Refund(
        payment_id=payment.id,
        order_id=order.id,
        amount_cents=amount,
        currency=order.currency,
        reason=reason,
        provider_ref=result.provider_ref,
        status=result.status,
        created_by=actor_id,
    )
    session.add(refund)

    total_refunded = already + amount
    order.refunded_total_cents = total_refunded
    order.updated_at = utcnow()
    payment.status = _P.REFUNDED if total_refunded >= captured else _P.PARTIALLY_REFUNDED
    payment.updated_at = utcnow()
    session.add(order)
    session.add(payment)
    session.flush()
    logger.info(
        "Rimborso %d %s sull'ordine %s (totale rimborsato %d/%d)",
        amount,
        order.currency,
        order.number,
        total_refunded,
        order.total_cents,
    )
    return refund


def refund_remaining(
    session: Session,
    order: Order,
    *,
    reason: str | None = None,
    actor_id: uuid.UUID | None = None,
) -> Refund | None:
    """Rimborsa quanto resta da rimborsare. `None` se non c'è nulla da restituire.

    Usata dagli effetti collaterali dell'ordine (annullo dopo il pagamento, rimborso
    totale richiesto come transizione): **non** cambia lo stato dell'ordine.
    """
    payment = _capturable_payment(session, order)
    if payment is None:
        logger.info("Ordine %s: nessun incasso da rimborsare", order.number)
        return None
    already = refunded_total_cents(session, order)
    remaining = min(int(payment.amount_cents), int(order.total_cents)) - already
    if remaining <= 0:
        return None
    return record_refund(session, order, amount_cents=remaining, reason=reason, actor_id=actor_id)


def refund_order(
    session: Session,
    order: Order,
    *,
    amount_cents: int | None = None,
    reason: str | None = None,
    actor_type: ActorType = ActorType.ADMIN,
    actor_id: uuid.UUID | None = None,
) -> Refund:
    """Rimborso (totale se `amount_cents` è omesso) + transizione dell'ordine.

    Porta l'ordine a `refunded` o `partially_refunded` tramite `orders.transition()`.
    Se l'ordine è già `partially_refunded` e resta parziale, lo stato non cambia
    (`PARTIALLY_REFUNDED → PARTIALLY_REFUNDED` non è legale): si scrive solo l'audit.
    """
    payment = _capturable_payment(session, order)
    if payment is None:
        raise conflict("NO_CAPTURED_PAYMENT", "Nessun incasso da rimborsare su questo ordine.")
    already = refunded_total_cents(session, order)
    refundable = min(int(payment.amount_cents), int(order.total_cents)) - already
    amount = int(amount_cents) if amount_cents is not None else refundable

    refund = record_refund(
        session, order, amount_cents=amount, reason=reason, actor_id=actor_id
    )
    total_refunded = order.refunded_total_cents
    target = (
        OrderStatus.REFUNDED
        if total_refunded >= order.total_cents
        else OrderStatus.PARTIALLY_REFUNDED
    )
    meta = {
        "refund_id": str(refund.id),
        "amount_cents": amount,
        "refunded_total_cents": total_refunded,
        "reason": reason,
    }
    message = f"Rimborso di {amount} {order.currency}" + (f" — {reason}" if reason else "")

    if OrderStatus(order.status) == target:
        # Secondo (o ennesimo) rimborso parziale: lo stato resta, l'audit no.
        orders.append_event(
            session,
            order,
            from_status=OrderStatus(order.status),
            to_status=target,
            actor_type=actor_type,
            actor_id=actor_id,
            message=message,
            meta=meta,
        )
    else:
        orders.transition(
            session,
            order,
            target,
            actor_type=actor_type,
            actor_id=actor_id,
            message=message,
            meta=meta,
        )
    return refund


def _capturable_payment(session: Session, order: Order) -> Payment | None:
    """Pagamento incassato dell'ordine, con lock (i rimborsi non si sovrappongono)."""
    return session.exec(
        select(Payment)
        .where(Payment.order_id == order.id, Payment.status.in_(CAPTURED_STATUSES))  # type: ignore[attr-defined]
        .order_by(Payment.created_at.desc())  # type: ignore[attr-defined]
        .with_for_update(of=Payment)
    ).first()


__all__ = [
    "CAPTURED_STATUSES",
    "PAYABLE_ORDER_STATUSES",
    "PAYMENT_LEGAL_TRANSITIONS",
    "CardInput",
    "ConfirmOutcome",
    "ConfirmResult",
    "IntentResult",
    "OutboundEvent",
    "PaymentProvider",
    "ProviderEvent",
    "RefundResult",
    "confirm_payment",
    "create_payment_intent",
    "deliver_events",
    "get_payment",
    "get_provider",
    "latest_payment",
    "process_webhook",
    "record_refund",
    "refund_order",
    "refund_remaining",
    "refunded_total_cents",
    "register_provider",
    "serialize_event",
    "set_event_sink",
]
