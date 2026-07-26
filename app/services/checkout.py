"""Checkout: dal carrello all'ordine, in **una** transazione.

Questo modulo è il punto in cui il denaro diventa un impegno: qui si concentrano le regole
che, se sbagliate, costano soldi veri.

Ordine delle operazioni in `create_order_from_cart` (non è negoziabile, è il cuore):

1. si **rilegge** il carrello con `SELECT ... FOR UPDATE` e si ricaricano le righe: due
   checkout dello stesso carrello si serializzano, il secondo trova il carrello convertito;
2. `inventory.lock_variants` blocca **tutte** le varianti coinvolte in ordine stabile di id
   (nessun deadlock incrociato con un altro checkout);
3. si verifica la disponibilità di ogni riga (`OUT_OF_STOCK` con `variant_id`, `available`,
   `requested` della variante colpevole);
4. si **ricalcolano** i totali dal catalogo con `pricing.compute_totals` — mai dal client;
5. si crea l'`Order` con numero da `orders.generate_order_number` e i dati **congelati**
   sulle righe (nome prodotto, nome variante, SKU, immagine, prezzo unitario, aliquota);
6. si riserva lo stock legandolo all'`order_id` (`inventory.reserve`);
7. si crea il `Payment` in `requires_payment` tramite il provider (`create_intent`);
8. il carrello passa a `converted` con `converted_order_id`;
9. si scrive il **primo** `order_event` (audit append-only).

Nessun `commit()` qui: la transazione è del chiamante (il router). Qualunque errore lascia
il rollback al chiamante, quindi non esistono ordini orfani né riservazioni appese.

Contiene anche le letture degli ordini del cliente (`GET /orders`): stanno qui perché il
router non deve fare query di dominio e `app/services/orders.py` è di un altro modulo.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import and_, func, or_
from sqlmodel import Session, col, select

from app.core.errors import AppError, conflict, not_found, validation
from app.models import (
    ActorType,
    Cart,
    CartStatus,
    Coupon,
    Order,
    OrderItem,
    OrderStatus,
    Payment,
    ShippingMethod,
    User,
    utcnow,
)
from app.schemas.order import OrderListItemOut, ShippingOptionOut
from app.services import inventory, orders, payments, pricing
from app.services.pricing import PricedLine, Totals

logger = logging.getLogger("app.checkout")

#: Etichette e tempi di consegna dei metodi di spedizione (API_CONTRACT § 5).
SHIPPING_LABELS: dict[ShippingMethod, str] = {
    ShippingMethod.STANDARD: "Spedizione standard",
    ShippingMethod.EXPRESS: "Spedizione espressa",
}
SHIPPING_ETA_DAYS: dict[ShippingMethod, int] = {
    ShippingMethod.STANDARD: 3,
    ShippingMethod.EXPRESS: 1,
}


@dataclass(frozen=True)
class CheckoutResult:
    """Esito del checkout.

    `client_token` e `next_action` arrivano dall'intent del provider e servono alla risposta
    HTTP, ma **non** vengono persistiti: `INTERNAL_CONTRACT.md` prescrive per
    `create_order_from_cart` la firma `-> tuple[Order, Payment]`, che non li può trasportare.
    Per questo l'implementazione vive in `place_order` e `create_order_from_cart` resta la
    facciata documentata.
    """

    order: Order
    payment: Payment
    client_token: str | None = None
    next_action: dict | None = None


# --- preventivo -----------------------------------------------------------------------------


def price_cart(session: Session, cart: Cart) -> list[PricedLine]:
    """Righe del carrello valorizzate **dal catalogo** (il client manda solo id e qty)."""
    return pricing.price_lines(session, [(item.variant_id, item.qty) for item in cart.items])


def _totals(
    session: Session,
    cart: Cart,
    lines: Sequence[PricedLine],
    shipping_method: ShippingMethod,
    *,
    strict_coupon: bool,
    user_id: uuid.UUID | None = None,
) -> tuple[Totals, Coupon | None]:
    """Totali del carrello.

    `strict_coupon=False` (preventivo): un coupon diventato invalido non deve rendere
    impossibile vedere il carrello, quindi si ricalcola senza sconto.
    `strict_coupon=True` (creazione ordine): si solleva `COUPON_INVALID`, perché addebitare
    più di quanto mostrato è peggio di un errore esplicito.

    `user_id` esplicito: chi è autenticato ma sta usando un carrello anonimo deve comunque
    ricadere sotto `per_customer_limit` del coupon, altrimenti basterebbe non fare il merge
    del carrello per riusare all'infinito un codice «uno per cliente».
    """
    user_id = user_id or cart.user_id
    if cart.coupon_code:
        try:
            return pricing.compute_totals(
                session,
                lines,
                coupon_code=cart.coupon_code,
                shipping_method=shipping_method,
                user_id=user_id,
            )
        except AppError as exc:
            if strict_coupon or exc.code != "COUPON_INVALID":
                raise
            logger.info(
                "Coupon %s non più applicabile al carrello %s: preventivo senza sconto",
                cart.coupon_code,
                cart.id,
            )
    return pricing.compute_totals(
        session, lines, shipping_method=shipping_method, user_id=user_id
    )


def quote(
    session: Session,
    *,
    cart: Cart,
    shipping_method: ShippingMethod = ShippingMethod.STANDARD,
    lines: Sequence[PricedLine] | None = None,
) -> Totals:
    """Totali del carrello per il metodo di spedizione scelto (firma di INTERNAL_CONTRACT).

    `lines` è un'ottimizzazione opzionale: se il chiamante ha già prezzato il carrello
    evita di rileggerlo. Ometterlo dà lo stesso risultato.
    """
    priced = price_cart(session, cart) if lines is None else lines
    totals, _ = _totals(session, cart, priced, shipping_method, strict_coupon=False)
    return totals


def shipping_options(
    session: Session, *, cart: Cart, lines: Sequence[PricedLine] | None = None
) -> list[ShippingOptionOut]:
    """Metodi disponibili con il prezzo **effettivo** per questo carrello.

    Il prezzo passa da `pricing.compute_totals`, quindi soglia di spedizione gratuita e
    coupon `free_shipping` sono già applicati: la UI non deve ricalcolare nulla.
    """
    priced = price_cart(session, cart) if lines is None else lines
    options: list[ShippingOptionOut] = []
    for method in (ShippingMethod.STANDARD, ShippingMethod.EXPRESS):
        totals, _ = _totals(session, cart, priced, method, strict_coupon=False)
        options.append(
            ShippingOptionOut(
                code=method,
                label=SHIPPING_LABELS[method],
                price_cents=totals.shipping_cents,
                eta_days=SHIPPING_ETA_DAYS[method],
            )
        )
    return options


def quote_response(
    session: Session, *, cart: Cart, shipping_method: ShippingMethod = ShippingMethod.STANDARD
) -> tuple[Totals, list[ShippingOptionOut]]:
    """Quel che serve a `POST /checkout/quote`, prezzando il carrello una volta sola."""
    priced = price_cart(session, cart)
    return (
        quote(session, cart=cart, shipping_method=shipping_method, lines=priced),
        shipping_options(session, cart=cart, lines=priced),
    )


# --- creazione dell'ordine ------------------------------------------------------------------


def create_order_from_cart(
    session: Session,
    *,
    cart: Cart,
    email: str,
    shipping_address: dict,
    billing_address: dict,
    shipping_method: ShippingMethod,
    customer_note: str | None,
    user: User | None,
) -> tuple[Order, Payment]:
    """Facciata con la firma di `INTERNAL_CONTRACT.md`. Vedi `place_order`."""
    result = place_order(
        session,
        cart=cart,
        email=email,
        shipping_address=shipping_address,
        billing_address=billing_address,
        shipping_method=shipping_method,
        customer_note=customer_note,
        user=user,
    )
    return result.order, result.payment


def place_order(
    session: Session,
    *,
    cart: Cart,
    email: str,
    shipping_address: dict,
    billing_address: dict | None,
    shipping_method: ShippingMethod = ShippingMethod.STANDARD,
    customer_note: str | None = None,
    user: User | None = None,
    create_account: bool = False,
) -> CheckoutResult:
    """Crea l'ordine e il pagamento iniziale. Vedi la sequenza in testa al modulo.

    Solleva `CART_EMPTY` (409), `OUT_OF_STOCK` (409, con la variante colpevole nei
    `details`), `COUPON_INVALID` (409), `NOT_FOUND` (404) se una variante non è più
    vendibile. Non fa commit.
    """
    address = _clean_address(shipping_address)
    if not address:
        raise validation(
            "Indirizzo di spedizione mancante.", fields={"shipping_address": "obbligatorio"}
        )
    recipient = (email or "").strip().lower()
    if not recipient:
        raise validation("Email mancante.", fields={"email": "obbligatoria"})
    method = ShippingMethod(shipping_method)

    # 1. carrello riletto sotto lock, righe ricaricate.
    locked_cart = _lock_cart(session, cart)
    items: list[tuple[uuid.UUID, int]] = [
        (item.variant_id, item.qty) for item in locked_cart.items
    ]
    if not items:
        raise conflict("CART_EMPTY", "Il carrello è vuoto: non c'è nulla da ordinare.")

    # 2. lock pessimistico su tutte le varianti, in ordine stabile di id.
    variants = inventory.lock_variants(session, [variant_id for variant_id, _ in items])

    # Difensivo: se un giorno il carrello riservasse stock, quelle riservazioni
    # falserebbero la disponibilità qui sotto (il carrello competerebbe con sé stesso).
    released = inventory.release_reservations(session, cart_id=locked_cart.id)
    if released:
        logger.info("Checkout del carrello %s: liberate %d riservazioni", locked_cart.id, released)

    # 3. disponibilità riga per riga (prezzi riletti dal catalogo con .product caricato).
    lines = pricing.price_lines(session, items)
    for line in lines:
        variant = variants.get(line.variant_id)
        if variant is None:  # variante svanita fra il lock e la rilettura
            raise not_found("Variante", variant_id=str(line.variant_id))
        inventory.assert_available(variant, line.qty)

    # 4. totali ricalcolati: il client non decide né prezzi né sconti.
    totals, coupon = _totals(
        session,
        locked_cart,
        lines,
        method,
        strict_coupon=True,
        user_id=user.id if user is not None else locked_cart.user_id,
    )

    # 5. ordine + righe con i dati congelati.
    order = Order(
        number=orders.generate_order_number(session),
        user_id=user.id if user is not None else None,
        email=recipient,
        status=OrderStatus.PENDING_PAYMENT,
        currency=totals.currency,
        subtotal_cents=totals.subtotal_cents,
        discount_cents=totals.discount_cents,
        shipping_cents=totals.shipping_cents,
        tax_cents=totals.tax_cents,
        total_cents=totals.total_cents,
        refunded_total_cents=0,
        coupon_code=coupon.code if coupon is not None else None,
        shipping_method=method,
        shipping_address=address,
        billing_address=_clean_address(billing_address) or dict(address),
        customer_note=(customer_note or "").strip() or None,
        placed_at=utcnow(),
    )
    session.add(order)
    session.flush()  # serve order.id per righe, riservazioni e pagamento

    for line, line_discount in zip(lines, _allocate_discount(lines, totals.discount_cents), strict=True):
        variant = variants[line.variant_id]
        product = variant.product
        order.items.append(
            OrderItem(
                order_id=order.id,
                variant_id=variant.id,
                product_id=variant.product_id,
                product_slug=product.slug if product is not None else None,
                product_name=product.name if product is not None else variant.sku,
                variant_name=variant.name or "",
                sku=variant.sku,
                image_url=variant.image_url
                or (product.primary_image_url if product is not None else None),
                unit_price_cents=line.unit_price_cents,
                qty=line.qty,
                tax_rate_bp=line.tax_rate_bp,
                line_discount_cents=line_discount,
                line_tax_cents=line.line_tax_cents,
                line_total_cents=line.line_total_cents,
            )
        )
    session.flush()

    # 6. riservazione dello stock legata all'ordine (il lock è già nostro).
    for line in lines:
        inventory.reserve(session, variants[line.variant_id], line.qty, order_id=order.id)

    # Il coupon è consumato adesso: `usage_limit` sarebbe altrimenti solo decorativo.
    if coupon is not None:
        _consume_coupon(session, coupon)

    # 7. pagamento in `requires_payment` (l'ordine avanza solo con il webhook firmato).
    payment, intent = payments.create_payment_intent(session, order)

    # 8. il carrello esce di scena.
    locked_cart.status = CartStatus.CONVERTED
    locked_cart.converted_order_id = order.id
    locked_cart.updated_at = utcnow()
    session.add(locked_cart)

    # 9. primo evento di audit.
    orders.append_event(
        session,
        order,
        from_status=None,
        to_status=OrderStatus.PENDING_PAYMENT,
        actor_type=ActorType.CUSTOMER,
        actor_id=user.id if user is not None else None,
        message="Ordine creato",
        meta={
            "cart_id": str(locked_cart.id),
            "item_count": sum(line.qty for line in lines),
            "total_cents": order.total_cents,
            "shipping_method": str(method),
            "coupon_code": order.coupon_code,
            "payment_id": str(payment.id),
            "guest": user is None,
            "create_account_requested": bool(create_account),
        },
    )
    session.flush()

    logger.info(
        "Ordine %s creato (%d %s, %d righe, carrello %s%s)",
        order.number,
        order.total_cents,
        order.currency,
        len(lines),
        locked_cart.id,
        f", utente {user.id}" if user is not None else ", ospite",
    )
    return CheckoutResult(
        order=order,
        payment=payment,
        client_token=intent.client_token,
        next_action=intent.next_action,
    )


# --- pezzi interni del checkout -------------------------------------------------------------


def _lock_cart(session: Session, cart: Cart) -> Cart:
    """Rilegge il carrello con `FOR UPDATE` e ne ricarica le righe.

    Serializza due checkout dello stesso carrello: il secondo aspetta il lock e poi trova
    lo stato `converted`, quindi non nasce un ordine gemello nemmeno con una
    `Idempotency-Key` diversa (il doppio click è coperto dalla chiave, il doppio tab no).
    """
    locked = session.exec(
        select(Cart)
        .where(Cart.id == cart.id)
        .with_for_update(of=Cart)  # type: ignore[arg-type]
        .execution_options(populate_existing=True)
    ).first()
    if locked is None:  # pragma: no cover - il carrello arriva già letto dal router
        raise not_found("Carrello")
    if CartStatus(locked.status) != CartStatus.ACTIVE:
        raise conflict(
            "CONFLICT",
            "Questo carrello è già stato convertito in un ordine.",
            cart_status=str(locked.status),
            order_id=str(locked.converted_order_id) if locked.converted_order_id else None,
        )
    session.expire(locked, ["items"])  # le righe si rileggono sotto lock
    return locked


def _clean_address(address: dict | None) -> dict:
    """Snapshot congelato: solo i campi dell'indirizzo, normalizzati.

    `province` e `country_code` in maiuscolo (il contratto usa `"MI"`, `"IT"`), stringhe
    ripulite, vuoti a `None`. Nessun `id`: l'indirizzo dell'ordine non segue più il profilo.
    """
    if not address:
        return {}
    fields = (
        "first_name",
        "last_name",
        "company",
        "line1",
        "line2",
        "city",
        "province",
        "postal_code",
        "country_code",
        "phone",
    )
    snapshot: dict[str, str | None] = {}
    for field in fields:
        raw = address.get(field)
        value = str(raw).strip() if raw is not None else ""
        if field in {"province", "country_code"}:
            value = value.upper()
        snapshot[field] = value or None
    if not (snapshot.get("line1") and snapshot.get("city")):
        # Un indirizzo senza via e città non è un indirizzo: meglio 422 che una spedizione persa.
        return {}
    return snapshot


def _allocate_discount(lines: Sequence[PricedLine], discount_cents: int) -> list[int]:
    """Ripartisce lo sconto d'ordine sulle righe, in proporzione al totale di riga.

    Invariante: `Σ line_discount_cents == discount_cents` (interi, nessun centesimo perso).
    Il resto della divisione va sulle righe più grandi: è la ripartizione che un revisore
    contabile si aspetta.
    """
    count = len(lines)
    if count == 0 or discount_cents <= 0:
        return [0] * count
    subtotal = sum(line.line_total_cents for line in lines)
    if subtotal <= 0:  # pragma: no cover - righe a prezzo zero
        return [0] * count

    shares = [discount_cents * line.line_total_cents // subtotal for line in lines]
    residual = discount_cents - sum(shares)
    by_size = sorted(range(count), key=lambda i: -lines[i].line_total_cents)
    for step in range(residual):
        shares[by_size[step % count]] += 1
    if sum(shares) != discount_cents:  # pragma: no cover - guardia sull'invariante
        raise ValueError(f"sconto non ripartito: {sum(shares)} != {discount_cents}")
    return shares


def _consume_coupon(session: Session, coupon: Coupon) -> None:
    """Incrementa `used_count` sotto lock e ricontrolla `usage_limit`.

    Senza lock due checkout simultanei leggerebbero lo stesso `used_count` e il limite
    globale del coupon salterebbe (classico lost update).
    """
    locked = session.exec(
        select(Coupon)
        .where(Coupon.id == coupon.id)
        .with_for_update(of=Coupon)  # type: ignore[arg-type]
        .execution_options(populate_existing=True)
    ).first()
    if locked is None:  # pragma: no cover - coupon cancellato durante il checkout
        return
    if locked.usage_limit is not None and int(locked.used_count) >= int(locked.usage_limit):
        raise AppError(
            "COUPON_INVALID",
            "Codice sconto esaurito.",
            409,
            {
                "coupon_code": locked.code,
                "reason": "usage_limit_reached",
                "usage_limit": int(locked.usage_limit),
            },
        )
    locked.used_count = int(locked.used_count) + 1
    locked.updated_at = utcnow()
    session.add(locked)
    session.flush()


# --- ordini del cliente (API_CONTRACT § 6) --------------------------------------------------


def _owned_by(user: User):
    """Filtro «ordini di questo cliente».

    Include gli ordini fatti **da ospite** con la stessa email, coerentemente con
    `orders.get_order_for_user`: chi si registra dopo l'acquisto ritrova i suoi ordini.
    """
    email = (user.email or "").strip().lower()
    return or_(
        Order.user_id == user.id,
        and_(col(Order.user_id).is_(None), func.lower(Order.email) == email),
    )


def list_customer_orders(
    session: Session, *, user: User, page: int = 1, size: int = 20
) -> tuple[list[Order], int]:
    """Ordini del cliente, **dal più recente**, paginati. Ritorna `(righe, totale)`."""
    condition = _owned_by(user)
    total = int(
        session.execute(select(func.count()).select_from(Order).where(condition)).scalar_one() or 0
    )
    if total == 0:
        return [], 0
    recency = func.coalesce(Order.placed_at, Order.created_at)
    rows = session.exec(
        select(Order)
        .where(condition)
        .order_by(recency.desc(), col(Order.created_at).desc())
        .offset(max(0, (page - 1) * size))
        .limit(size)
    ).all()
    return list(rows), total


def serialize_order_list_item(order: Order) -> OrderListItemOut:
    """`OrderListItem`: il minimo per la lista, con la prima riga come anteprima."""
    first = order.items[0] if order.items else None
    return OrderListItemOut(
        number=order.number,
        status=OrderStatus(order.status),
        total_cents=order.total_cents,
        currency=order.currency,
        item_count=order.item_count,
        placed_at=orders.iso_utc(order.placed_at or order.created_at),
        first_item_image_url=first.image_url if first is not None else None,
        first_item_name=first.product_name if first is not None else "",
    )


__all__ = [
    "SHIPPING_ETA_DAYS",
    "SHIPPING_LABELS",
    "CheckoutResult",
    "create_order_from_cart",
    "list_customer_orders",
    "place_order",
    "price_cart",
    "quote",
    "quote_response",
    "serialize_order_list_item",
    "shipping_options",
]
