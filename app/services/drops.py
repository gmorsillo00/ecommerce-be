"""Dominio dei drop: finestra di acquisto, limite per cliente, riservazione sotto raffica.

## Perché questo modulo non usa `SELECT ... FOR UPDATE`

Il resto del catalogo lo fa, ed è corretto: con due o tre acquirenti simultanei il lock
pessimistico è la cosa più semplice da rendere giusta. Ma un drop porta **migliaia di
richieste nello stesso secondo sulla stessa riga**, e lì `SELECT ... FOR UPDATE` seguito da
`UPDATE` tiene il lock per tutta la transazione: si forma una coda, le connessioni del pool
restano occupate ad aspettare, e il servizio cade prima di esaurire la merce.

Qui si usa **un solo UPDATE condizionale**:

    UPDATE variants SET stock_reserved = stock_reserved + :qty
     WHERE id = :variant_id AND stock_on_hand - stock_reserved >= :qty
    RETURNING stock_on_hand - stock_reserved

Postgres valuta la `WHERE` sotto il lock di riga che l'`UPDATE` acquisisce da sé: se due
richieste arrivano insieme, la seconda rivaluta la condizione sul valore già aggiornato
dalla prima. Zero righe restituite significa «non c'era più disponibilità», non «errore».
Il lock dura quanto una singola istruzione, non quanto la transazione.

## Cosa il browser non può aggirare

Il countdown è decorazione. Le regole vivono qui: finestra di apertura, limite per cliente,
account obbligatorio. Chiunque può aprire la console del browser e chiamare l'API a mano.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import jwt
from sqlalchemy import text
from sqlmodel import Session, func, select

from app.core import redis_client
from app.core.config import settings
from app.core.errors import AppError
from app.models import (
    Cart,
    CartItem,
    Drop,
    DropStockLedger,
    Order,
    OrderItem,
    OrderStatus,
    Product,
    StockReservation,
    User,
    Variant,
    utcnow,
)
from app.schemas.drop import (
    DropDetailOut,
    DropItemOut,
    DropListItemOut,
    DropVariantOut,
    iso_z,
)
from app.services import catalog as catalog_service

#: Stati degli ordini che consumano la quota del cliente: tutto tranne l'annullato.
#: `pending_payment` conta: altrimenti si aggira il limite aprendo N checkout.
QUOTA_STATUSES: tuple[str, ...] = tuple(
    str(s) for s in OrderStatus if s not in {OrderStatus.CANCELLED, OrderStatus.PAYMENT_FAILED}
)


class DropState(StrEnum):
    SCHEDULED = "scheduled"
    OPEN = "open"
    CLOSED = "closed"
    SOLD_OUT = "sold_out"


def server_time() -> datetime:
    """Ora autorevole del server.

    Il client la usa per calcolare una volta l'offset del proprio orologio: senza questo,
    chi ha il dispositivo avanti di due minuti vede «aperto», clicca, riceve un rifiuto e
    conclude che il sito è rotto.
    """
    return datetime.now(UTC)


# --- stato del drop -------------------------------------------------------------------------


def is_closed(drop: Drop, *, now: datetime | None = None) -> bool:
    now = now or server_time()
    if drop.force_closed_at is not None and drop.force_closed_at <= now:
        return True
    return drop.closes_at is not None and drop.closes_at <= now


def state_of(drop: Drop, *, now: datetime | None = None, remaining: int | None = None) -> DropState:
    """Stato **derivato**, mai memorizzato: una colonna di stato si disallinea dall'orologio."""
    now = now or server_time()
    if is_closed(drop, now=now):
        return DropState.CLOSED
    if now < drop.opens_at:
        return DropState.SCHEDULED
    if remaining is not None and remaining <= 0:
        return DropState.SOLD_OUT
    return DropState.OPEN


def is_visible(drop: Drop, *, now: datetime | None = None) -> bool:
    """Un drop pubblicato è visibile dal suo `teaser_visible_at` (o da subito)."""
    if not drop.is_published:
        return False
    now = now or server_time()
    return drop.teaser_visible_at is None or drop.teaser_visible_at <= now


def remaining_units(session: Session, drop_id: uuid.UUID) -> int:
    """Pezzi ancora disponibili in tutto il drop (`on_hand − reserved`)."""
    total = session.exec(
        select(func.coalesce(func.sum(Variant.stock_on_hand - Variant.stock_reserved), 0))
        .join(Product, Product.id == Variant.product_id)
        .where(Product.drop_id == drop_id, Variant.is_active, Product.is_active)
    ).one()
    return int(total or 0)


# --- quota per cliente ----------------------------------------------------------------------


def customer_qty_in_drop(session: Session, drop_id: uuid.UUID, user_id: uuid.UUID) -> int:
    """Pezzi del drop già impegnati dal cliente: ordini **più** righe nel carrello attivo.

    Contare solo gli ordini lascerebbe una finestra: si riempiono N carrelli e si paga dopo.
    """
    from_orders = session.exec(
        select(func.coalesce(func.sum(OrderItem.qty), 0))
        .join(Order, Order.id == OrderItem.order_id)
        .join(Product, Product.id == OrderItem.product_id)
        .where(
            Order.user_id == user_id,
            Product.drop_id == drop_id,
            Order.status.in_(QUOTA_STATUSES),  # type: ignore[attr-defined]
        )
    ).one()

    from_carts = session.exec(
        select(func.coalesce(func.sum(CartItem.qty), 0))
        .join(Cart, Cart.id == CartItem.cart_id)
        .join(Variant, Variant.id == CartItem.variant_id)
        .join(Product, Product.id == Variant.product_id)
        .where(Cart.user_id == user_id, Cart.status == "active", Product.drop_id == drop_id)
    ).one()

    return int(from_orders or 0) + int(from_carts or 0)


# --- gating ---------------------------------------------------------------------------------


def drop_of_variant(session: Session, variant_id: uuid.UUID) -> Drop | None:
    """Il drop a cui appartiene la variante, oppure `None` se è catalogo permanente."""
    return session.exec(
        select(Drop)
        .join(Product, Product.drop_id == Drop.id)
        .join(Variant, Variant.product_id == Product.id)
        .where(Variant.id == variant_id)
    ).first()


def assert_purchasable(
    session: Session,
    drop: Drop,
    *,
    user: User | None,
    qty: int,
    now: datetime | None = None,
) -> None:
    """Tutte le regole del drop in un punto solo. Solleva `AppError`, non ritorna nulla."""
    now = now or server_time()

    if not drop.is_published:
        raise AppError("NOT_FOUND", "Drop non trovato.", 404)

    if now < drop.opens_at:
        raise AppError(
            "DROP_NOT_OPEN",
            f"«{drop.name}» apre il {drop.opens_at.strftime('%d/%m/%Y alle %H:%M')} UTC.",
            409,
            {
                "drop_slug": drop.slug,
                "opens_at": drop.opens_at.isoformat().replace("+00:00", "Z"),
                "server_time": now.isoformat().replace("+00:00", "Z"),
                "seconds_to_open": max(0, int((drop.opens_at - now).total_seconds())),
            },
        )

    if is_closed(drop, now=now):
        raise AppError(
            "DROP_CLOSED",
            f"«{drop.name}» è concluso. I pezzi invenduti restano in archivio.",
            409,
            {"drop_slug": drop.slug},
        )

    # Il limite per cliente è applicabile solo con un'identità stabile: con il checkout da
    # ospite basta cambiare email per comprarne altri 5, e su un drop scarso lo si fa.
    if user is None:
        raise AppError(
            "DROP_REQUIRES_ACCOUNT",
            "Per acquistare in un drop serve un account: è il modo in cui garantiamo "
            f"il limite di {drop.purchase_limit_per_customer} pezzi a persona.",
            401,
            {"drop_slug": drop.slug},
        )

    already = customer_qty_in_drop(session, drop.id, user.id)
    limit = drop.purchase_limit_per_customer
    if already + qty > limit:
        raise AppError(
            "DROP_LIMIT_REACHED",
            f"Massimo {limit} pezzi a persona per questo drop: ne hai già {already}.",
            409,
            {
                "drop_slug": drop.slug,
                "limit": limit,
                "already": already,
                "requested": qty,
                "still_allowed": max(0, limit - already),
            },
        )


# --- riservazione atomica -------------------------------------------------------------------

_RESERVE_SQL = text(
    """
    UPDATE variants
       SET stock_reserved = stock_reserved + :qty,
           updated_at = now()
     WHERE id = :variant_id
       AND is_active
       AND stock_on_hand - stock_reserved >= :qty
    RETURNING stock_on_hand - stock_reserved AS remaining
    """
)

_RELEASE_SQL = text(
    """
    UPDATE variants
       SET stock_reserved = GREATEST(0, stock_reserved - :qty),
           updated_at = now()
     WHERE id = :variant_id
    RETURNING stock_on_hand - stock_reserved AS remaining
    """
)


@dataclass(frozen=True)
class ReserveOutcome:
    ok: bool
    remaining: int | None


def reserve_atomic(session: Session, variant_id: uuid.UUID, qty: int) -> ReserveOutcome:
    """Riserva `qty` pezzi in **una sola istruzione**, senza lock esplicito.

    Ritorna `ok=False` se la disponibilità non bastava: non è un errore, è l'esito normale
    quando mille persone vogliono l'ultimo pezzo. Il chiamante decide come raccontarlo.
    """
    if qty <= 0:
        raise AppError("VALIDATION_ERROR", "Quantità non valida.", 422, {"qty": qty})
    row = session.execute(_RESERVE_SQL, {"variant_id": variant_id, "qty": qty}).first()
    if row is None:
        return ReserveOutcome(ok=False, remaining=None)
    return ReserveOutcome(ok=True, remaining=int(row.remaining))


def release_atomic(session: Session, variant_id: uuid.UUID, qty: int) -> int | None:
    """Rilascio simmetrico, con `GREATEST(0, …)` per non scendere sotto zero."""
    row = session.execute(_RELEASE_SQL, {"variant_id": variant_id, "qty": qty}).first()
    return int(row.remaining) if row is not None else None


def reserve_for_drop(
    session: Session,
    *,
    drop: Drop,
    variant: Variant,
    qty: int,
    user: User,
    cart_id: uuid.UUID | None = None,
) -> ReserveOutcome:
    """Riservazione con registro: l'ordine delle operazioni conta.

    Prima l'`UPDATE` atomico (chi arriva prima prende la merce), poi la riga di
    riservazione. Se qualcosa fallisce dopo, il rollback annulla anche l'incremento:
    non restano pezzi bloccati da una transazione morta.
    """
    outcome = reserve_atomic(session, variant.id, qty)

    session.add(
        DropStockLedger(
            drop_id=drop.id,
            variant_id=variant.id,
            user_id=user.id,
            action="reserve" if outcome.ok else "reject_out_of_stock",
            qty=qty if outcome.ok else 0,
            remaining_after=outcome.remaining or 0,
            amount_cents=variant.price_cents * qty,
        )
    )

    if not outcome.ok:
        return outcome

    session.add(
        StockReservation(
            variant_id=variant.id,
            cart_id=cart_id,
            qty=qty,
            expires_at=utcnow() + timedelta(minutes=drop.reservation_minutes),
        )
    )
    return outcome


# --- archivio e promozione al catalogo ------------------------------------------------------


def promote_to_catalog(
    session: Session, drop: Drop, *, product_ids: list[uuid.UUID] | None = None
) -> int:
    """Sposta i pezzi invenduti dal drop al catalogo permanente (azzera `drop_id`).

    È un'azione **manuale** di amministrazione: alla chiusura i pezzi restano in archivio
    non acquistabili, e si decide dopo se rimetterli in vendita.
    """
    query = select(Product).where(Product.drop_id == drop.id)
    if product_ids:
        query = query.where(Product.id.in_(product_ids))  # type: ignore[attr-defined]

    products = list(session.exec(query).all())
    for product in products:
        product.drop_id = None
        product.published_at = product.published_at or utcnow()
        session.add(product)
    return len(products)


# --- sala d'attesa --------------------------------------------------------------------------

_ADMISSION_TYPE = "drop_admission"


def issue_admission_token(drop: Drop, user: User) -> tuple[str, datetime]:
    """Token firmato che autorizza l'aggiunta al carrello per **quel** drop.

    Legato a (drop, utente) e a scadenza breve: un token che circola non serve a nessun
    altro, e comunque non aggira né la finestra né il limite per cliente, che vengono
    ricontrollati a ogni richiesta.
    """
    expires_at = server_time() + timedelta(seconds=settings.DROP_ADMISSION_TTL_SECONDS)
    payload = {
        "type": _ADMISSION_TYPE,
        "drop": str(drop.id),
        "sub": str(user.id),
        "exp": int(expires_at.timestamp()),
    }
    token = jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
    return token, expires_at


def verify_admission_token(token: str | None, *, drop: Drop, user: User) -> bool:
    if not token:
        return False
    try:
        payload = jwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
    except jwt.PyJWTError:
        return False
    return (
        payload.get("type") == _ADMISSION_TYPE
        and payload.get("drop") == str(drop.id)
        and payload.get("sub") == str(user.id)
    )


def queue_enabled(drop: Drop) -> bool:
    """Sala d'attesa attiva solo se configurata **e** se Redis c'è.

    Senza stato condiviso non si può ammettere a scaglioni: si passa in «porte aperte» e
    restano attivi i controlli autorevoli su Postgres. Meglio un negozio lento che chiuso.
    """
    return drop.queue_admit_per_second > 0 and redis_client.is_available()


@dataclass(frozen=True)
class QueueStatus:
    admitted: bool
    position: int
    ahead: int
    eta_seconds: int | None = None
    retry_after_seconds: int | None = None


def queue_status(drop: Drop, user: User, *, now: datetime | None = None) -> QueueStatus:
    """Posizione e turno. Prima dell'apertura nessuno è ammesso, coda o non coda."""
    now = now or server_time()

    if not queue_enabled(drop):
        return QueueStatus(admitted=now >= drop.opens_at, position=0, ahead=0)

    position = redis_client.queue_position(drop.slug, str(user.id))
    if position is None:  # Redis è caduto fra il controllo e adesso
        return QueueStatus(admitted=now >= drop.opens_at, position=0, ahead=0)

    if now < drop.opens_at:
        ahead = max(0, position - 1)
        return QueueStatus(
            admitted=False,
            position=position,
            ahead=ahead,
            eta_seconds=int((drop.opens_at - now).total_seconds()),
            retry_after_seconds=5,
        )

    # Ammissione derivata dal tempo trascorso: non serve un job che alzi la soglia, così
    # non c'è un ticker da tenere vivo e la coda avanza anche se un worker muore.
    elapsed = max(0.0, (now - drop.opens_at).total_seconds())
    threshold = int(elapsed * drop.queue_admit_per_second) + drop.queue_admit_per_second
    if position <= threshold:
        return QueueStatus(admitted=True, position=position, ahead=0)

    ahead = position - threshold
    eta = int(ahead / max(1, drop.queue_admit_per_second))
    return QueueStatus(
        admitted=False,
        position=position,
        ahead=ahead,
        eta_seconds=eta,
        retry_after_seconds=min(30, max(2, eta // 2 or 2)),
    )


def assert_admitted(drop: Drop, user: User, token: str | None) -> None:
    """Da chiamare prima di riservare, quando la sala d'attesa è attiva."""
    if not queue_enabled(drop):
        return
    if verify_admission_token(token, drop=drop, user=user):
        return
    status = queue_status(drop, user)
    if status.admitted:
        return
    raise AppError(
        "QUEUE_NOT_ADMITTED",
        "È il momento di attendere: sei in fila e il tuo turno sta arrivando.",
        429,
        {
            "drop_slug": drop.slug,
            "position": status.position,
            "ahead": status.ahead,
            "retry_after_seconds": status.retry_after_seconds or 5,
        },
    )


# --- serializzazione ------------------------------------------------------------------------


def _drop_units(session: Session, drop_id: uuid.UUID) -> tuple[int, int, int]:
    """`(pezzi_totali, pezzi_residui, numero_prodotti)` in una sola query."""
    row = session.execute(
        text(
            """
            SELECT COALESCE(SUM(v.stock_on_hand), 0)                      AS total,
                   COALESCE(SUM(v.stock_on_hand - v.stock_reserved), 0)    AS remaining,
                   COUNT(DISTINCT p.id)                                    AS products
              FROM products p
              JOIN variants v ON v.product_id = p.id AND v.is_active
             WHERE p.drop_id = :drop_id AND p.is_active
            """
        ),
        {"drop_id": drop_id},
    ).one()
    return int(row.total), int(row.remaining), int(row.products)


def serialize_drop_list_item(
    session: Session, drop: Drop, *, now: datetime | None = None
) -> DropListItemOut:
    now = now or server_time()
    total, remaining, products = _drop_units(session, drop.id)
    return DropListItemOut(
        slug=drop.slug,
        name=drop.name,
        tagline=drop.tagline,
        hero_image_url=drop.hero_image_url,
        state=str(state_of(drop, now=now, remaining=remaining)),
        opens_at=iso_z(drop.opens_at) or "",
        closes_at=iso_z(drop.closes_at),
        seconds_to_open=max(0, int((drop.opens_at - now).total_seconds())),
        purchase_limit_per_customer=drop.purchase_limit_per_customer,
        product_count=products,
        remaining_units=remaining,
        total_units=total,
    )


def serialize_drop_detail(
    session: Session, drop: Drop, *, user: User | None = None, now: datetime | None = None
) -> DropDetailOut:
    now = now or server_time()
    base = serialize_drop_list_item(session, drop, now=now)

    products = list(
        session.exec(
            select(Product)
            .where(Product.drop_id == drop.id, Product.is_active)
            .order_by(Product.created_at)
        ).all()
    )

    items: list[DropItemOut] = []
    for product in products:
        listed = catalog_service.serialize_product_list_item(product)
        variants = [
            DropVariantOut(
                **catalog_service.serialize_variant(v).model_dump(),
                drop_remaining=v.available_qty,
            )
            for v in product.variants
            if v.is_active
        ]
        items.append(
            DropItemOut(
                **listed.model_dump(),
                variants=variants,
                is_sold_out=all(v.drop_remaining <= 0 for v in variants) if variants else True,
            )
        )

    mine: int | None = None
    still: int | None = None
    if user is not None:
        mine = customer_qty_in_drop(session, drop.id, user.id)
        still = max(0, drop.purchase_limit_per_customer - mine)

    return DropDetailOut(
        **base.model_dump(),
        description=drop.description,
        server_time=iso_z(now) or "",
        requires_account=True,
        reservation_minutes=drop.reservation_minutes,
        queue_enabled=queue_enabled(drop),
        items=items,
        my_purchased_qty=mine,
        still_allowed=still,
    )
