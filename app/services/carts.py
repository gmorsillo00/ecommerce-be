"""Carrello server-side.

Il client conserva **solo** un token opaco (`X-Cart-Token`): righe, quantità e coupon
vivono nel database. Le righe memorizzano `variant_id` + `qty`; il prezzo si rilegge
sempre dal catalogo tramite `services/pricing.py`, mai dal client.

Scelte deliberate documentate:

- **niente lock** sulle varianti nelle operazioni di carrello: il controllo di
  disponibilità qui è informativo (la UI avvisa), quello autorevole è nel checkout con
  `FOR UPDATE`. Tenere lock di riga per tutta la navigazione sarebbe contesa gratuita;
- `POST /cart/items` su una variante già presente **somma** le quantità (vincolo unico su
  `(cart_id, variant_id)`), con tetto a `MAX_QTY`;
- `serialize_cart` non fallisce mai per un coupon diventato invalido nel frattempo: lo
  rimuove dal carrello e mostra i totali senza sconto (un `GET /cart` che risponde 409
  bloccherebbe l'intero sito);
- il merge al login somma le quantità **senza** verificare la disponibilità: perdere righe
  durante il login è peggio di mostrarle con `available_qty` inferiore a `qty`.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from sqlmodel import Session, select

from app.core.config import settings
from app.core.errors import AppError, conflict, not_found, validation
from app.core.security import new_opaque_token
from app.models import (
    Cart,
    CartItem,
    CartStatus,
    Coupon,
    Product,
    User,
    Variant,
    utcnow,
)
from app.schemas.cart import MAX_QTY, CartCouponOut, CartItemOut, CartOut
from app.schemas.common import CartTotalsOut
from app.services import drops, inventory, pricing
from app.services.pricing import PricedLine, Totals

#: Lunghezza del token: `carts.token` è VARCHAR(64), `token_urlsafe(24)` produce 32 caratteri.
_TOKEN_BYTES = 24


# --- helper interni -------------------------------------------------------------------------


def _expiry() -> datetime:
    return utcnow() + timedelta(days=settings.CART_TTL_DAYS)


def _touch(cart: Cart) -> None:
    """Ogni modifica rinfresca `updated_at` e prolunga la scadenza (TTL scorrevole)."""
    cart.updated_at = utcnow()
    cart.expires_at = _expiry()


def _sellable_variant(session: Session, variant_id: uuid.UUID) -> Variant:
    variant = session.exec(
        select(Variant)
        .where(Variant.id == variant_id)
        .options(selectinload(Variant.product))  # type: ignore[arg-type]
    ).first()
    if variant is None or not variant.is_active:
        raise not_found("Variante", variant_id=str(variant_id))
    product = variant.product
    if product is None or not product.is_active:
        raise not_found("Variante", variant_id=str(variant_id))
    return variant


def _find_item(cart: Cart, item_id: uuid.UUID) -> CartItem:
    for item in cart.items:
        if item.id == item_id:
            return item
    raise not_found("Riga del carrello", item_id=str(item_id))


def _lines(session: Session, cart: Cart) -> list[PricedLine]:
    return pricing.price_lines(session, [(item.variant_id, item.qty) for item in cart.items])


def cart_totals(
    session: Session, cart: Cart, *, lines: list[PricedLine] | None = None
) -> tuple[Totals, Coupon | None, list[PricedLine]]:
    """Totali del carrello, tolleranti verso un coupon diventato invalido.

    Se il coupon salvato non è più applicabile viene **rimosso dal carrello** e i totali
    sono ricalcolati senza sconto: il carrello resta consultabile.
    """
    priced = _lines(session, cart) if lines is None else lines
    if cart.coupon_code:
        try:
            totals, coupon = pricing.compute_totals(
                session, priced, coupon_code=cart.coupon_code, user_id=cart.user_id
            )
            return totals, coupon, priced
        except AppError as exc:
            if exc.code != "COUPON_INVALID":
                raise
            cart.coupon_code = None
            cart.updated_at = utcnow()
            session.add(cart)
            session.commit()
    totals, coupon = pricing.compute_totals(session, priced, user_id=cart.user_id)
    return totals, coupon, priced


# --- ciclo di vita --------------------------------------------------------------------------


def create_cart(session: Session, *, user_id: uuid.UUID | None = None) -> Cart:
    cfg = pricing.store_config(session)
    cart = Cart(
        token=new_opaque_token(_TOKEN_BYTES),
        user_id=user_id,
        status=CartStatus.ACTIVE,
        currency=cfg.currency,
        expires_at=_expiry(),
    )
    session.add(cart)
    session.commit()
    session.refresh(cart)
    return cart


def get_cart_by_token(session: Session, token: str, *, for_update: bool = False) -> Cart:
    """Carrello attivo e non scaduto, altrimenti NOT_FOUND."""
    normalized = (token or "").strip()
    if not normalized:
        raise not_found("Carrello")
    stmt = select(Cart).where(Cart.token == normalized, Cart.status == CartStatus.ACTIVE)
    if for_update:
        stmt = stmt.with_for_update(of=Cart)  # type: ignore[arg-type]
    cart = session.exec(stmt).first()
    if cart is None:
        raise not_found("Carrello")
    if cart.expires_at is not None and cart.expires_at <= utcnow():
        raise not_found("Carrello")
    return cart


def get_or_create_user_cart(session: Session, user: User) -> Cart:
    """Carrello attivo dell'utente (il più recente) oppure uno nuovo."""
    cart = session.exec(
        select(Cart)
        .where(Cart.user_id == user.id, Cart.status == CartStatus.ACTIVE)
        .order_by(Cart.updated_at.desc())  # type: ignore[union-attr]
    ).first()
    if cart is not None and (cart.expires_at is None or cart.expires_at > utcnow()):
        return cart
    return create_cart(session, user_id=user.id)


# --- righe ----------------------------------------------------------------------------------



def _drop_qty_in_this_cart(
    cart: Cart, session: Session, drop_id: uuid.UUID, *, exclude_variant: uuid.UUID | None = None
) -> int:
    """Pezzi dello stesso drop già presenti in questo carrello, escludendo la riga in corso.

    `drops.customer_qty_in_drop` conta i carrelli **dell'utente**; per un carrello anonimo
    non troverebbe nulla, e il limite si aggirerebbe usando il carrello senza login. Qui si
    guarda il carrello che si sta modificando, chiunque lo possieda.
    """
    total = 0
    for item in cart.items:
        if exclude_variant is not None and item.variant_id == exclude_variant:
            continue
        variant = session.get(Variant, item.variant_id)
        if variant is None:
            continue
        product = session.get(Product, variant.product_id)
        if product is not None and product.drop_id == drop_id:
            total += item.qty
    return total


def add_item(
    session: Session,
    cart: Cart,
    variant_id: uuid.UUID,
    qty: int,
    *,
    user: User | None = None,
    admission_token: str | None = None,
) -> Cart:
    """Aggiunge (o **somma**) una riga. OUT_OF_STOCK se la quantità non è disponibile.

    Il doppio click sul pulsante «aggiungi» manda due richieste identiche: la seconda può
    violare il vincolo unico `(cart_id, variant_id)`. In quel caso si rilegge il carrello e
    si somma sulla riga appena creata dall'altra richiesta, invece di restituire un 500.
    """
    if qty < 1:
        raise validation("Quantità non valida.", fields={"qty": "deve essere ≥ 1"})
    variant = _sellable_variant(session, variant_id)

    # Se la variante appartiene a un drop, le regole del drop valgono **qui**: è il punto in
    # cui la merce viene impegnata. Metterle solo nell'endpoint le renderebbe aggirabili da
    # qualunque altro chiamante (checkout, back-office, script).
    drop = drops.drop_of_variant(session, variant_id)
    if drop is not None:
        already = _drop_qty_in_this_cart(cart, session, drop.id, exclude_variant=variant_id)
        drops.assert_purchasable(session, drop, user=user, qty=qty + already)
        drops.assert_admitted(drop, user, admission_token)  # type: ignore[arg-type]

    for attempt in (1, 2):
        existing = next((item for item in cart.items if item.variant_id == variant_id), None)
        wanted = min(MAX_QTY, (existing.qty if existing else 0) + qty)
        inventory.assert_available(variant, wanted)

        if existing is not None:
            existing.qty = wanted
            session.add(existing)
        else:
            cart.items.append(CartItem(cart_id=cart.id, variant_id=variant_id, qty=wanted))
        _touch(cart)
        session.add(cart)
        try:
            session.commit()
            return cart
        except IntegrityError:
            session.rollback()
            if attempt == 2:
                raise conflict(
                    "CONFLICT", "Carrello modificato da un'altra richiesta, riprova."
                ) from None
            session.refresh(cart)
    return cart  # pragma: no cover - il for esce sempre da return/raise


def update_item(session: Session, cart: Cart, item_id: uuid.UUID, qty: int) -> Cart:
    """`qty = 0` rimuove la riga; altrimenti imposta la quantità (con controllo stock)."""
    item = _find_item(cart, item_id)
    if qty <= 0:
        return remove_item(session, cart, item_id)
    if qty > MAX_QTY:
        raise validation("Quantità troppo alta.", fields={"qty": f"massimo {MAX_QTY}"})

    variant = _sellable_variant(session, item.variant_id)
    inventory.assert_available(variant, qty)
    item.qty = qty
    session.add(item)
    _touch(cart)
    session.add(cart)
    session.commit()
    return cart


def remove_item(session: Session, cart: Cart, item_id: uuid.UUID) -> Cart:
    item = _find_item(cart, item_id)
    cart.items.remove(item)  # delete-orphan: la riga viene cancellata
    _touch(cart)
    session.add(cart)
    session.commit()
    return cart


# --- coupon ---------------------------------------------------------------------------------


def apply_coupon(session: Session, cart: Cart, code: str) -> Cart:
    """Valida e applica il coupon. COUPON_INVALID (409) con il motivo nei `details`."""
    lines = _lines(session, cart)
    subtotal = sum(line.line_total_cents for line in lines)
    coupon = pricing.validate_coupon(session, code, subtotal_cents=subtotal, user_id=cart.user_id)
    cart.coupon_code = coupon.code
    _touch(cart)
    session.add(cart)
    session.commit()
    return cart


def remove_coupon(session: Session, cart: Cart) -> Cart:
    if cart.coupon_code is not None:
        cart.coupon_code = None
        _touch(cart)
        session.add(cart)
        session.commit()
    return cart


# --- merge al login -------------------------------------------------------------------------


def merge_into_user_cart(session: Session, anon_cart: Cart, user: User) -> Cart:
    """Fonde il carrello anonimo in quello dell'utente: somma le quantità, non duplica righe.

    Ritorna il carrello dell'utente (il client deve salvarne il token).
    """
    target = get_or_create_user_cart(session, user)

    if anon_cart.id == target.id:
        if anon_cart.user_id is None:
            anon_cart.user_id = user.id
            _touch(anon_cart)
            session.add(anon_cart)
            session.commit()
        return anon_cart

    if anon_cart.user_id is not None and anon_cart.user_id != user.id:
        # Token di un altro utente: non si fonde nulla, non si rivela niente.
        raise not_found("Carrello")

    by_variant = {item.variant_id: item for item in target.items}
    for item in list(anon_cart.items):
        existing = by_variant.get(item.variant_id)
        if existing is not None:
            existing.qty = min(MAX_QTY, existing.qty + item.qty)
            session.add(existing)
        else:
            new_item = CartItem(cart_id=target.id, variant_id=item.variant_id, qty=item.qty)
            target.items.append(new_item)
            by_variant[item.variant_id] = new_item

    if target.coupon_code is None and anon_cart.coupon_code is not None:
        target.coupon_code = anon_cart.coupon_code

    # Il carrello anonimo esce di scena: righe rimosse, eventuali riservazioni liberate.
    anon_cart.items.clear()
    anon_cart.status = CartStatus.ABANDONED
    anon_cart.updated_at = utcnow()
    session.add(anon_cart)
    inventory.release_reservations(session, cart_id=anon_cart.id)

    _touch(target)
    session.add(target)
    session.commit()
    return target


# --- serializzazione ------------------------------------------------------------------------


def serialize_cart(session: Session, cart: Cart) -> CartOut:
    """DTO del carrello con prezzi riletti dal catalogo e totali di API_CONTRACT § 9."""
    totals, coupon, lines = cart_totals(session, cart)
    by_variant = {line.variant_id: line for line in lines}
    items: list[CartItemOut] = []
    for item in cart.items:
        line = by_variant.get(item.variant_id)
        if line is None:  # difensivo: non dovrebbe capitare
            continue
        variant = line.variant
        product = variant.product
        items.append(
            CartItemOut(
                id=item.id,
                variant_id=variant.id,
                product_id=variant.product_id,
                product_slug=product.slug if product else "",
                product_name=product.name if product else variant.sku,
                variant_name=variant.name or "",
                sku=variant.sku,
                image_url=variant.image_url
                or (product.primary_image_url if product else None),
                unit_price_cents=line.unit_price_cents,
                qty=line.qty,
                line_total_cents=line.line_total_cents,
                available_qty=inventory.available_qty(variant),
                tax_rate_bp=line.tax_rate_bp,
            )
        )

    return CartOut(
        token=cart.token,
        currency=totals.currency,
        items=items,
        coupon=(
            CartCouponOut(
                code=coupon.code, kind=str(coupon.kind), label=pricing.coupon_label(coupon)
            )
            if coupon is not None
            else None
        ),
        totals=CartTotalsOut.model_validate(totals),
        item_count=sum(item.qty for item in items),
        updated_at=cart.updated_at,
    )
