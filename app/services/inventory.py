"""Disponibilità, lock pessimistico, riservazioni di stock.

Regole di dominio difese qui:

- `available_qty = stock_on_hand - stock_reserved`. **Si vende su `available`**, non su
  `stock_on_hand`.
- Lo stock si **riserva**, non si decrementa a occhio: `stock_reserved` sale alla creazione
  dell'ordine, e solo con il pagamento confermato `stock_on_hand` scende.
- `lock_variants` ordina gli id in modo stabile: due checkout che si incrociano prendono i
  lock nello stesso ordine, quindi si mettono in coda invece di andare in deadlock.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import timedelta

from sqlmodel import Session, select

from app.core.config import settings
from app.core.errors import out_of_stock
from app.models import Order, StockReservation, Variant, utcnow


def lock_variants(session: Session, variant_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, Variant]:
    """`SELECT ... FOR UPDATE` ordinato per id (ordine stabile ⇒ nessun deadlock).

    Ritorna solo le varianti effettivamente esistenti: il chiamante decide se la mancanza
    è un NOT_FOUND o un caso da ignorare.
    """
    ids = sorted({vid for vid in variant_ids if vid is not None}, key=str)
    if not ids:
        return {}
    rows = session.exec(
        select(Variant)
        .where(Variant.id.in_(ids))  # type: ignore[attr-defined]
        .order_by(Variant.id)  # type: ignore[arg-type]
        .with_for_update()
    ).all()
    return {variant.id: variant for variant in rows}


def available_qty(variant: Variant) -> int:
    return max(0, int(variant.stock_on_hand) - int(variant.stock_reserved))


def assert_available(variant: Variant, qty: int) -> None:
    """Solleva OUT_OF_STOCK se `qty` > `variant.available_qty`."""
    disponibile = available_qty(variant)
    if qty > disponibile:
        raise out_of_stock(variant.id, disponibile, qty, name=_variant_label(variant))


def _variant_label(variant: Variant) -> str:
    """Etichetta leggibile per il messaggio d'errore, senza far esplodere il lazy load."""
    try:
        product = variant.product
    except Exception:  # pragma: no cover - variante staccata dalla sessione
        product = None
    name = product.name if product is not None else variant.sku
    if variant.name:
        return f"{name} — {variant.name}"
    return name


def reserve(
    session: Session,
    variant: Variant,
    qty: int,
    *,
    order_id: uuid.UUID | None = None,
    cart_id: uuid.UUID | None = None,
    minutes: int | None = None,
) -> StockReservation:
    """Incrementa `stock_reserved` e crea la riservazione. Il chiamante ha già il lock."""
    if qty < 1:
        raise ValueError("qty deve essere ≥ 1")
    assert_available(variant, qty)

    ttl = settings.STOCK_RESERVATION_MINUTES if minutes is None else minutes
    reservation = StockReservation(
        variant_id=variant.id,
        cart_id=cart_id,
        order_id=order_id,
        qty=qty,
        expires_at=utcnow() + timedelta(minutes=ttl),
    )
    variant.stock_reserved = int(variant.stock_reserved) + qty
    session.add(variant)
    session.add(reservation)
    session.flush()
    return reservation


def _open_reservations(
    session: Session,
    *,
    order_id: uuid.UUID | None = None,
    cart_id: uuid.UUID | None = None,
    expired_only: bool = False,
) -> list[StockReservation]:
    stmt = select(StockReservation).where(StockReservation.released_at.is_(None))  # type: ignore[union-attr]
    if order_id is not None:
        stmt = stmt.where(StockReservation.order_id == order_id)
    if cart_id is not None:
        stmt = stmt.where(StockReservation.cart_id == cart_id)
    if expired_only:
        stmt = stmt.where(StockReservation.expires_at <= utcnow())  # type: ignore[arg-type]
    return list(session.exec(stmt).all())


def _release_all(session: Session, reservations: Sequence[StockReservation]) -> int:
    if not reservations:
        return 0
    variants = lock_variants(session, {r.variant_id for r in reservations})
    now = utcnow()
    for reservation in reservations:
        variant = variants.get(reservation.variant_id)
        if variant is not None:
            variant.stock_reserved = max(0, int(variant.stock_reserved) - int(reservation.qty))
            session.add(variant)
        reservation.released_at = now
        session.add(reservation)
    session.flush()
    return len(reservations)


def release_reservations(
    session: Session,
    *,
    order_id: uuid.UUID | None = None,
    cart_id: uuid.UUID | None = None,
) -> int:
    """Libera le riservazioni aperte (decrementa `stock_reserved`). Ritorna quante."""
    if order_id is None and cart_id is None:
        raise ValueError("serve order_id o cart_id")
    return _release_all(session, _open_reservations(session, order_id=order_id, cart_id=cart_id))


def consume_reservations(session: Session, order_id: uuid.UUID) -> None:
    """Pagamento confermato: `stock_on_hand -= qty` e `stock_reserved -= qty`."""
    reservations = _open_reservations(session, order_id=order_id)
    if not reservations:
        return
    variants = lock_variants(session, {r.variant_id for r in reservations})
    now = utcnow()
    for reservation in reservations:
        variant = variants.get(reservation.variant_id)
        if variant is not None:
            qty = int(reservation.qty)
            # I max() proteggono i CHECK di variants: nessuna quantità negativa anche se
            # un admin ha ritoccato lo stock nel frattempo.
            variant.stock_on_hand = max(0, int(variant.stock_on_hand) - qty)
            variant.stock_reserved = max(0, int(variant.stock_reserved) - qty)
            session.add(variant)
        reservation.released_at = now
        session.add(reservation)
    session.flush()


def restock(session: Session, order: Order) -> None:
    """Rimborso/annullo **dopo** il pagamento: `stock_on_hand += qty`."""
    wanted = {item.variant_id: 0 for item in order.items if item.variant_id is not None}
    for item in order.items:
        if item.variant_id is not None:
            wanted[item.variant_id] += int(item.qty)
    if not wanted:
        return
    variants = lock_variants(session, wanted.keys())
    for variant_id, qty in wanted.items():
        variant = variants.get(variant_id)
        if variant is not None:
            variant.stock_on_hand = int(variant.stock_on_hand) + qty
            session.add(variant)
    session.flush()


def release_expired(session: Session) -> int:
    """Job di pulizia delle riservazioni scadute."""
    return _release_all(session, _open_reservations(session, expired_only=True))
