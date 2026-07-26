"""Macchina a stati dell'ordine: **unico** punto in cui `orders.status` cambia.

Sorgente di verità: `docs/ORDER_STATE_MACHINE.md`. Qui non si inventa nulla:
`LEGAL_TRANSITIONS` è la tabella del documento, gli effetti collaterali sono quelli
elencati nel documento, e ogni transizione riuscita lascia **una** riga in `order_events`
(append-only, nessun UPDATE/DELETE).

Chi cambia stato passa da `transition()`. Qualunque altra scrittura di `status` è un bug.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
import uuid
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlmodel import Session, select

from app.core.config import settings
from app.core.errors import AppError, conflict, forbidden, illegal_transition, not_found
from app.models import (
    ActorType,
    Order,
    OrderEvent,
    OrderStatus,
    Payment,
    User,
    utcnow,
)

logger = logging.getLogger("app.orders")

_S = OrderStatus

# --- tabella delle transizioni (docs/ORDER_STATE_MACHINE.md) ---------------------------------

LEGAL_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    _S.PENDING_PAYMENT: frozenset({_S.PAID, _S.PAYMENT_FAILED, _S.CANCELLED}),
    _S.PAYMENT_FAILED: frozenset({_S.PENDING_PAYMENT, _S.PAID, _S.CANCELLED}),
    _S.PAID: frozenset({_S.PROCESSING, _S.CANCELLED, _S.REFUNDED, _S.PARTIALLY_REFUNDED}),
    _S.PROCESSING: frozenset({_S.SHIPPED, _S.CANCELLED, _S.REFUNDED, _S.PARTIALLY_REFUNDED}),
    _S.SHIPPED: frozenset({_S.DELIVERED, _S.REFUNDED, _S.PARTIALLY_REFUNDED}),
    _S.DELIVERED: frozenset({_S.REFUNDED, _S.PARTIALLY_REFUNDED}),
    _S.PARTIALLY_REFUNDED: frozenset({_S.REFUNDED}),
    _S.CANCELLED: frozenset(),
    _S.REFUNDED: frozenset(),
}

#: Chi può richiedere cosa (stessa tabella del documento).
#: `system` è l'attore interno di fiducia (job di pulizia, seed, riconciliazione):
#: non lo limitiamo, perché non arriva mai da una richiesta esterna.
ACTOR_TRANSITIONS: dict[ActorType, frozenset[OrderStatus]] = {
    ActorType.WEBHOOK: frozenset({_S.PAID, _S.PAYMENT_FAILED, _S.REFUNDED, _S.PARTIALLY_REFUNDED}),
    ActorType.CUSTOMER: frozenset({_S.CANCELLED}),
    ActorType.ADMIN: frozenset(_S),
    ActorType.SYSTEM: frozenset(_S),
}

#: Il cliente può annullare solo prima che la merce si muova.
CUSTOMER_CANCELLABLE_FROM: frozenset[OrderStatus] = frozenset(
    {_S.PENDING_PAYMENT, _S.PAYMENT_FAILED, _S.PAID}
)


def can_transition(current: OrderStatus, to_status: OrderStatus) -> bool:
    return OrderStatus(to_status) in LEGAL_TRANSITIONS.get(OrderStatus(current), frozenset())


# --- numero d'ordine ------------------------------------------------------------------------


def generate_order_number(session: Session) -> str:
    """`ORD-<anno>-<6 cifre>` da `nextval('order_number_seq')`.

    La sequenza è l'unica sorgente: nessun `MAX(number)+1`, che sotto concorrenza
    genererebbe duplicati.
    """
    value = session.execute(text("SELECT nextval('order_number_seq')")).scalar_one()
    return f"ORD-{_store_year()}-{int(value):06d}"


def _store_year() -> int:
    try:
        return datetime.now(ZoneInfo(settings.TZ_STORE)).year
    except Exception:  # pragma: no cover - tzdata assente
        return utcnow().year


# --- transizione ----------------------------------------------------------------------------


def transition(
    session: Session,
    order: Order,
    to_status: OrderStatus,
    *,
    actor_type: ActorType,
    actor_id: uuid.UUID | None = None,
    message: str | None = None,
    meta: dict[str, Any] | None = None,
) -> Order:
    """Cambia stato applicando gli effetti collaterali e scrivendo l'audit.

    Solleva `AppError("ILLEGAL_TRANSITION", 409)` per tutto ciò che non è in
    `LEGAL_TRANSITIONS`, `FORBIDDEN` (403) se l'attore non è autorizzato a chiedere
    quella transizione, `TRACKING_REQUIRED` (422) su `→ shipped` senza tracking.
    Non fa commit: la transazione è del chiamante.
    """
    target = OrderStatus(to_status)
    current = OrderStatus(order.status)
    actor = ActorType(actor_type)

    if target not in LEGAL_TRANSITIONS.get(current, frozenset()):
        raise illegal_transition(str(current), str(target))
    _assert_actor_allowed(actor, current, target)

    payload: dict[str, Any] = dict(meta or {})
    _apply_side_effects(session, order, current=current, target=target, meta=payload, actor_id=actor_id)

    order.status = target
    order.updated_at = utcnow()
    append_event(
        session,
        order,
        from_status=current,
        to_status=target,
        actor_type=actor,
        actor_id=actor_id,
        message=message,
        meta=payload,
    )
    logger.info(
        "Ordine %s: %s → %s (attore=%s%s)",
        order.number,
        current,
        target,
        actor,
        f", id={actor_id}" if actor_id else "",
    )
    return order


def append_event(
    session: Session,
    order: Order,
    *,
    to_status: OrderStatus,
    from_status: OrderStatus | None = None,
    actor_type: ActorType = ActorType.SYSTEM,
    actor_id: uuid.UUID | None = None,
    message: str | None = None,
    meta: dict[str, Any] | None = None,
) -> OrderEvent:
    """Riga di audit. Usata da `transition()` e dagli eventi che **non** cambiano stato
    (es. secondo rimborso parziale su un ordine già `partially_refunded`)."""
    event = OrderEvent(
        order_id=order.id,
        from_status=from_status,
        to_status=OrderStatus(to_status),
        actor_type=ActorType(actor_type),
        actor_id=actor_id,
        message=message,
        meta=dict(meta or {}),
    )
    session.add(event)
    session.add(order)
    session.flush()
    return event


def _assert_actor_allowed(actor: ActorType, current: OrderStatus, target: OrderStatus) -> None:
    allowed = ACTOR_TRANSITIONS.get(actor, frozenset())
    if target not in allowed:
        raise forbidden(f"L'attore «{actor}» non può portare l'ordine a «{target}».")
    if actor == ActorType.CUSTOMER and target == _S.CANCELLED and current not in CUSTOMER_CANCELLABLE_FROM:
        raise illegal_transition(str(current), str(target))


def _apply_side_effects(
    session: Session,
    order: Order,
    *,
    current: OrderStatus,
    target: OrderStatus,
    meta: dict[str, Any],
    actor_id: uuid.UUID | None,
) -> None:
    """Effetti obbligatori della tabella «Effetti collaterali per transizione»."""
    now = utcnow()

    if target == _S.PAID:
        order.paid_at = order.paid_at or now
        # riservato → scaricato (stock_on_hand -= qty, stock_reserved -= qty)
        _inventory().consume_reservations(session, order.id)
        _notify_async("send_order_confirmation", order)
        return

    if target == _S.PROCESSING:
        return

    if target == _S.SHIPPED:
        tracking = str(meta.get("tracking_number") or order.tracking_number or "").strip()
        carrier = str(meta.get("carrier") or order.carrier or "").strip()
        if not tracking or not carrier:
            raise AppError(
                "TRACKING_REQUIRED",
                "Numero di tracking e corriere sono obbligatori per la spedizione.",
                422,
                {"fields": {"tracking_number": "obbligatorio", "carrier": "obbligatorio"}},
            )
        order.tracking_number = tracking
        order.carrier = carrier
        meta.setdefault("tracking_number", tracking)
        meta.setdefault("carrier", carrier)
        order.shipped_at = order.shipped_at or now
        _notify_async("send_shipping_notice", order)
        return

    if target == _S.DELIVERED:
        order.delivered_at = order.delivered_at or now
        return

    if target == _S.CANCELLED:
        order.cancelled_at = order.cancelled_at or now
        if current in {_S.PENDING_PAYMENT, _S.PAYMENT_FAILED}:
            # Lo stock non era stato scaricato: si libera solo la riservazione.
            released = _inventory().release_reservations(session, order_id=order.id)
            meta.setdefault("reservations_released", released)
            return
        # paid / processing: la merce non è mai partita → rientra in magazzino.
        _inventory().restock(session, order)
        meta.setdefault("restocked", True)
        refund = _payments().refund_remaining(
            session,
            order,
            reason=str(meta.get("reason") or "Annullamento ordine"),
            actor_id=actor_id,
        )
        if refund is not None:
            meta.setdefault("refund_id", str(refund.id))
            meta.setdefault("refunded_cents", refund.amount_cents)
        return

    if target == _S.PARTIALLY_REFUNDED:
        if not 0 < order.refunded_total_cents < order.total_cents:
            raise conflict(
                "REFUND_AMOUNT_MISMATCH",
                "Un ordine parzialmente rimborsato deve avere rimborsi per un importo "
                "maggiore di zero e inferiore al totale: usa l'endpoint di rimborso.",
                refunded_total_cents=order.refunded_total_cents,
                total_cents=order.total_cents,
            )
        return

    if target == _S.REFUNDED:
        if order.refunded_total_cents < order.total_cents:
            # Transizione richiesta «a mano»: il denaro deve muoversi davvero.
            refund = _payments().refund_remaining(
                session,
                order,
                reason=str(meta.get("reason") or "Rimborso totale"),
                actor_id=actor_id,
            )
            if refund is not None:
                meta.setdefault("refund_id", str(refund.id))
                meta.setdefault("refunded_cents", refund.amount_cents)
        if order.refunded_total_cents != order.total_cents:
            raise conflict(
                "REFUND_AMOUNT_MISMATCH",
                "Per portare l'ordine a «refunded» la somma dei rimborsi deve coincidere "
                "con il totale.",
                refunded_total_cents=order.refunded_total_cents,
                total_cents=order.total_cents,
            )
        if current in {_S.PAID, _S.PROCESSING}:
            # Merce non spedita: rientra in magazzino.
            _inventory().restock(session, order)
            meta.setdefault("restocked", True)
        return


# --- lettura --------------------------------------------------------------------------------


def get_order(session: Session, number: str, *, for_update: bool = False) -> Order:
    statement = select(Order).where(Order.number == (number or "").strip())
    if for_update:
        statement = statement.with_for_update(of=Order)
    order = session.exec(statement).first()
    if order is None:
        raise not_found("Ordine", number=number)
    return order


def get_order_for_user(session: Session, number: str, user: User) -> Order:
    """404 se l'ordine non è dell'utente: mai 403, per non rivelarne l'esistenza."""
    order = get_order(session, number)
    email = (user.email or "").strip().lower()
    mine = order.user_id == user.id or (order.user_id is None and (order.email or "").lower() == email)
    if not mine:
        raise not_found("Ordine", number=number)
    return order


def get_order_admin(session: Session, number: str) -> Order:
    return get_order(session, number)


def get_order_payment(session: Session, order: Order) -> Payment | None:
    """Ultimo pagamento dell'ordine (quello che conta per l'interfaccia)."""
    return session.exec(
        select(Payment).where(Payment.order_id == order.id).order_by(Payment.created_at.desc())  # type: ignore[attr-defined]
    ).first()


def order_events(session: Session, order: Order) -> list[OrderEvent]:
    """Letti dal DB (non dalla relazione) così includono sempre l'ultima transizione."""
    return list(
        session.exec(
            select(OrderEvent)
            .where(OrderEvent.order_id == order.id)
            .order_by(OrderEvent.created_at, OrderEvent.id)  # type: ignore[arg-type]
        ).all()
    )


# --- serializzazione ------------------------------------------------------------------------


def order_detail_payload(session: Session, order: Order) -> dict[str, Any]:
    """Dizionario conforme a `OrderDetail` (API_CONTRACT § 6).

    Esposto anche come dict perché lo riusano checkout e admin senza dipendere dal DTO.
    Le date sono stringhe ISO-8601 UTC con `Z`, gli id stringhe.
    """
    payment = get_order_payment(session, order)
    return {
        "number": order.number,
        "status": str(order.status),
        "currency": order.currency,
        "email": order.email,
        "subtotal_cents": order.subtotal_cents,
        "discount_cents": order.discount_cents,
        "shipping_cents": order.shipping_cents,
        "tax_cents": order.tax_cents,
        "total_cents": order.total_cents,
        "refunded_total_cents": order.refunded_total_cents,
        "coupon_code": order.coupon_code,
        "shipping_method": str(order.shipping_method),
        "tracking_number": order.tracking_number,
        "carrier": order.carrier,
        "shipping_address": dict(order.shipping_address or {}),
        "billing_address": dict(order.billing_address or {}),
        "customer_note": order.customer_note,
        "items": [
            {
                "id": str(item.id),
                "product_slug": item.product_slug,
                "product_name": item.product_name,
                "variant_name": item.variant_name,
                "sku": item.sku,
                "image_url": item.image_url,
                "unit_price_cents": item.unit_price_cents,
                "qty": item.qty,
                "tax_rate_bp": item.tax_rate_bp,
                "line_total_cents": item.line_total_cents,
            }
            for item in order.items
        ],
        "payment": (
            {
                "status": str(payment.status),
                "method": str(payment.method) if payment.method else None,
                "card_brand": payment.card_brand,
                "card_last4": payment.card_last4,
            }
            if payment is not None
            else None
        ),
        "events": [
            {
                "from_status": str(event.from_status) if event.from_status else None,
                "to_status": str(event.to_status),
                "actor_type": str(event.actor_type),
                "message": event.message,
                "created_at": iso_utc(event.created_at),
            }
            for event in order_events(session, order)
        ],
        "placed_at": iso_utc(order.placed_at or order.created_at),
        "paid_at": iso_utc(order.paid_at),
        "shipped_at": iso_utc(order.shipped_at),
        "delivered_at": iso_utc(order.delivered_at),
        "cancelled_at": iso_utc(order.cancelled_at),
        "can_cancel": order.can_cancel,
    }


def serialize_order(session: Session, order: Order) -> Any:
    """`OrderDetailOut` (DTO di `app/schemas/order.py`, agent *checkout*).

    L'import è tardivo: `orders.py` non deve dipendere dall'ordine di caricamento dei
    moduli degli altri agent.
    """
    from app.schemas.order import OrderDetailOut

    return OrderDetailOut.model_validate(order_detail_payload(session, order))


def iso_utc(value: datetime | None) -> str | None:
    """ISO-8601 in UTC con `Z` (API_CONTRACT: le date sono sempre così)."""
    if value is None:
        return None
    moment = value if value.tzinfo else value.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


# --- dipendenze tardive ---------------------------------------------------------------------


def _inventory() -> Any:
    """`app.services.inventory` (agent *carrello*). Import tardivo: evita i cicli."""
    from app.services import inventory

    return inventory


def _payments() -> Any:
    """`app.services.payments` (rimborsi). Import tardivo: `payments` importa `orders`."""
    from app.services import payments

    return payments


def _notify_async(action: str, order: Order) -> None:
    """Email best effort e **mai** bloccante (il webhook deve rispondere in fretta).

    Gira in un thread demone con un piccolo ritardo, così il commit del chiamante è
    quasi sempre già avvenuto quando l'email parte. Un errore qui non tocca l'ordine.
    """
    # Forza il caricamento delle relazioni finché la sessione è viva.
    with contextlib.suppress(Exception):
        _ = (order.number, order.email, len(order.items))

    def _run() -> None:
        try:
            time.sleep(0.3)
            from app.services import mailer

            getattr(mailer, action)(order)
        except Exception:
            logger.warning("Notifica «%s» non inviata per l'ordine %s", action, order.number)

    threading.Thread(target=_run, name=f"notify-{action}", daemon=True).start()


__all__ = [
    "ACTOR_TRANSITIONS",
    "CUSTOMER_CANCELLABLE_FROM",
    "LEGAL_TRANSITIONS",
    "append_event",
    "can_transition",
    "generate_order_number",
    "get_order",
    "get_order_admin",
    "get_order_for_user",
    "get_order_payment",
    "iso_utc",
    "order_detail_payload",
    "order_events",
    "serialize_order",
    "transition",
]
