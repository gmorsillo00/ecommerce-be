"""Factory di dati per i test.

Regole seguite qui:

- **niente valori "magici" nascosti**: ogni factory ha default espliciti e documentati, e
  i test che verificano il denaro passano sempre i prezzi a mano;
- si scrive sul database con `commit()`, perché le richieste HTTP girano su una sessione
  diversa e devono vedere i dati;
- gli ordini si possono costruire in **qualunque** stato: la macchina a stati va testata
  anche su stati che il checkout non produce mai direttamente.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlmodel import Session

from app.core.money import tax_from_gross
from app.core.security import hash_password, new_opaque_token
from app.models import (
    ActorType,
    Address,
    Cart,
    CartItem,
    CartStatus,
    Category,
    Coupon,
    CouponKind,
    Order,
    OrderEvent,
    OrderItem,
    OrderStatus,
    Payment,
    PaymentMethod,
    PaymentStatus,
    Product,
    ProductImage,
    ProductOption,
    ProductOptionValue,
    Refund,
    RefundStatus,
    Review,
    ShippingMethod,
    StockReservation,
    StoreSetting,
    User,
    UserRole,
    Variant,
    VariantOptionValue,
    utcnow,
)

#: Password usata da tutti gli utenti di test (rispetta i vincoli del contratto).
PASSWORD = "Password1"


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


# --- utenti ---------------------------------------------------------------------------------


def make_user(
    session: Session,
    *,
    email: str | None = None,
    password: str = PASSWORD,
    full_name: str = "Mario Rossi",
    role: UserRole = UserRole.CUSTOMER,
    is_active: bool = True,
) -> User:
    user = User(
        email=(email or f"{_unique('cliente')}@alba.test").lower(),
        password_hash=hash_password(password),
        full_name=full_name,
        role=role,
        is_active=is_active,
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


def make_admin(session: Session, **kwargs) -> User:
    kwargs.setdefault("email", f"{_unique('admin')}@alba.test")
    kwargs.setdefault("full_name", "Anna Admin")
    return make_user(session, role=UserRole.ADMIN, **kwargs)


def make_address(session: Session, user: User, **kwargs) -> Address:
    data = {
        "first_name": "Mario",
        "last_name": "Rossi",
        "line1": "Via Roma 1",
        "city": "Milano",
        "province": "MI",
        "postal_code": "20121",
        "country_code": "IT",
    }
    data.update(kwargs)
    address = Address(user_id=user.id, **data)
    session.add(address)
    session.commit()
    session.refresh(address)
    return address


# --- catalogo -------------------------------------------------------------------------------


def make_category(
    session: Session,
    *,
    name: str = "Scarpe",
    slug: str | None = None,
    parent: Category | None = None,
    position: int = 0,
    is_active: bool = True,
) -> Category:
    category = Category(
        name=name,
        slug=slug or _unique(name.lower().replace(" ", "-")),
        parent_id=parent.id if parent is not None else None,
        position=position,
        is_active=is_active,
    )
    session.add(category)
    session.commit()
    session.refresh(category)
    return category


def make_product(
    session: Session,
    *,
    name: str = "Sneaker Alba",
    slug: str | None = None,
    subtitle: str | None = None,
    description: str | None = None,
    brand: str | None = None,
    category: Category | None = None,
    tax_rate_bp: int = 2200,
    price_cents: int = 1_000,
    stock: int = 10,
    low_stock_threshold: int = 5,
    variants: int = 1,
    is_active: bool = True,
    is_featured: bool = False,
    attributes: dict | None = None,
    with_image: bool = True,
    created_at: datetime | None = None,
) -> Product:
    """Prodotto con `variants` varianti attive, tutte allo stesso prezzo e stock.

    Le varianti sono l'unità vendibile: `price_cents` e `stock` finiscono su di esse, mai
    sul prodotto (invariante di `app/models/catalog.py`).
    """
    product = Product(
        name=name,
        slug=slug or _unique(name.lower().replace(" ", "-")),
        subtitle=subtitle,
        description=description,
        brand=brand,
        category_id=category.id if category is not None else None,
        tax_rate_bp=tax_rate_bp,
        attributes=dict(attributes or {}),
        is_active=is_active,
        is_featured=is_featured,
        published_at=utcnow() if is_active else None,
    )
    if created_at is not None:
        product.created_at = created_at
    session.add(product)
    session.flush()

    if with_image:
        session.add(
            ProductImage(
                product_id=product.id,
                url=f"https://cdn.test/{product.slug}.jpg",
                alt=name,
                position=0,
                is_primary=True,
            )
        )
    for index in range(variants):
        session.add(
            Variant(
                product_id=product.id,
                sku=_unique("SKU").upper(),
                name=f"Variante {index + 1}" if variants > 1 else "Unica",
                price_cents=price_cents,
                stock_on_hand=stock,
                stock_reserved=0,
                low_stock_threshold=low_stock_threshold,
                position=index,
            )
        )
    session.commit()
    session.refresh(product)
    return product


def make_variant(
    session: Session,
    product: Product,
    *,
    sku: str | None = None,
    name: str = "Extra",
    price_cents: int = 1_000,
    compare_at_cents: int | None = None,
    stock_on_hand: int = 10,
    stock_reserved: int = 0,
    low_stock_threshold: int = 5,
    is_active: bool = True,
    position: int = 99,
) -> Variant:
    variant = Variant(
        product_id=product.id,
        sku=sku or _unique("SKU").upper(),
        name=name,
        price_cents=price_cents,
        compare_at_cents=compare_at_cents,
        stock_on_hand=stock_on_hand,
        stock_reserved=stock_reserved,
        low_stock_threshold=low_stock_threshold,
        is_active=is_active,
        position=position,
    )
    session.add(variant)
    session.commit()
    session.refresh(variant)
    return variant


def make_option(
    session: Session, product: Product, *, name: str = "Taglia", values: tuple[str, ...] = ("M", "L")
) -> ProductOption:
    option = ProductOption(product_id=product.id, name=name, position=0)
    session.add(option)
    session.flush()
    for index, value in enumerate(values):
        session.add(
            ProductOptionValue(option_id=option.id, value=value, position=index)
        )
    session.commit()
    session.refresh(option)
    return option


def link_variant_option(session: Session, variant: Variant, value: ProductOptionValue) -> None:
    session.add(VariantOptionValue(variant_id=variant.id, option_value_id=value.id))
    session.commit()


def make_review(
    session: Session,
    product: Product,
    *,
    user: User | None = None,
    rating: int = 5,
    title: str | None = "Ottimo",
    body: str = "Molto soddisfatto dell'acquisto.",
    author_name: str = "Luca",
    is_approved: bool = True,
) -> Review:
    review = Review(
        product_id=product.id,
        user_id=user.id if user is not None else None,
        author_name=user.full_name if user is not None else author_name,
        rating=rating,
        title=title,
        body=body,
        is_approved=is_approved,
    )
    session.add(review)
    product.rating_sum += rating
    product.rating_count += 1
    session.add(product)
    session.commit()
    session.refresh(review)
    return review


def first_variant(product: Product) -> Variant:
    return sorted(product.variants, key=lambda v: v.position)[0]


# --- negozio --------------------------------------------------------------------------------


def set_store_setting(session: Session, key: str, value: object) -> None:
    """Sovrascrive un parametro commerciale (`store_settings` vince su `settings`)."""
    existing = session.get(StoreSetting, key)
    if existing is None:
        session.add(StoreSetting(key=key, value=value))
    else:
        existing.value = value
        session.add(existing)
    session.commit()


def make_coupon(
    session: Session,
    *,
    code: str = "SCONTO10",
    kind: CouponKind = CouponKind.PERCENT,
    value: int = 1_000,
    label: str = "",
    min_subtotal_cents: int = 0,
    max_discount_cents: int | None = None,
    usage_limit: int | None = None,
    used_count: int = 0,
    per_customer_limit: int | None = None,
    starts_at: datetime | None = None,
    ends_at: datetime | None = None,
    is_active: bool = True,
) -> Coupon:
    """Coupon. `value` è in basis point per `percent`, in centesimi per `fixed`."""
    coupon = Coupon(
        code=code.upper(),
        kind=kind,
        value=value,
        label=label,
        min_subtotal_cents=min_subtotal_cents,
        max_discount_cents=max_discount_cents,
        usage_limit=usage_limit,
        used_count=used_count,
        per_customer_limit=per_customer_limit,
        starts_at=starts_at,
        ends_at=ends_at,
        is_active=is_active,
    )
    session.add(coupon)
    session.commit()
    session.refresh(coupon)
    return coupon


# --- carrelli -------------------------------------------------------------------------------


def make_cart(
    session: Session,
    *,
    user: User | None = None,
    items: tuple[tuple[Variant, int], ...] = (),
    coupon_code: str | None = None,
    status: CartStatus = CartStatus.ACTIVE,
    expires_in_days: int | None = 30,
    created_at: datetime | None = None,
) -> Cart:
    cart = Cart(
        token=new_opaque_token(24),
        user_id=user.id if user is not None else None,
        status=status,
        coupon_code=coupon_code,
        expires_at=(utcnow() + timedelta(days=expires_in_days)) if expires_in_days is not None else None,
    )
    if created_at is not None:
        cart.created_at = created_at
    session.add(cart)
    session.flush()
    for variant, qty in items:
        session.add(CartItem(cart_id=cart.id, variant_id=variant.id, qty=qty))
    session.commit()
    session.refresh(cart)
    return cart


# --- ordini ---------------------------------------------------------------------------------

_ORDER_ADDRESS = {
    "first_name": "Mario",
    "last_name": "Rossi",
    "company": None,
    "line1": "Via Roma 1",
    "line2": None,
    "city": "Milano",
    "province": "MI",
    "postal_code": "20121",
    "country_code": "IT",
    "phone": None,
}


def next_order_number(session: Session) -> str:
    from app.services import orders as orders_service

    return orders_service.generate_order_number(session)


def make_order(
    session: Session,
    *,
    lines: tuple[tuple[Variant, int], ...] = (),
    variant: Variant | None = None,
    qty: int = 1,
    user: User | None = None,
    email: str | None = None,
    status: OrderStatus = OrderStatus.PENDING_PAYMENT,
    shipping_cents: int = 0,
    discount_cents: int = 0,
    coupon_code: str | None = None,
    shipping_method: ShippingMethod = ShippingMethod.STANDARD,
    reserve_stock: bool = False,
    payment_status: PaymentStatus | None = None,
    refunded_total_cents: int = 0,
    placed_at: datetime | None = None,
    paid_at: datetime | None = None,
    tracking_number: str | None = None,
    carrier: str | None = None,
    internal_note: str | None = None,
    with_initial_event: bool = False,
) -> Order:
    """Ordine costruito a mano, in **qualunque** stato.

    I totali sono ricavati dalle righe con le stesse formule del contratto (§ 9):
    `subtotal = Σ unit × qty`, `tax = Σ scorporo per riga`,
    `total = subtotal − discount + shipping`.
    """
    rows = list(lines) if lines else ([(variant, qty)] if variant is not None else [])
    if not rows:
        raise ValueError("un ordine ha bisogno di almeno una riga")

    subtotal = sum(v.price_cents * q for v, q in rows)
    tax = sum(tax_from_gross(v.price_cents * q, v.product.tax_rate_bp) for v, q in rows)
    total = subtotal - discount_cents + shipping_cents

    order = Order(
        number=next_order_number(session),
        user_id=user.id if user is not None else None,
        email=(email or (user.email if user is not None else "ospite@alba.test")).lower(),
        status=status,
        subtotal_cents=subtotal,
        discount_cents=discount_cents,
        shipping_cents=shipping_cents,
        tax_cents=tax,
        total_cents=total,
        refunded_total_cents=refunded_total_cents,
        coupon_code=coupon_code,
        shipping_method=shipping_method,
        shipping_address=dict(_ORDER_ADDRESS),
        billing_address=dict(_ORDER_ADDRESS),
        tracking_number=tracking_number,
        carrier=carrier,
        internal_note=internal_note,
        placed_at=placed_at or utcnow(),
        paid_at=paid_at,
    )
    session.add(order)
    session.flush()

    for v, q in rows:
        product = v.product
        session.add(
            OrderItem(
                order_id=order.id,
                variant_id=v.id,
                product_id=v.product_id,
                product_slug=product.slug if product else None,
                product_name=product.name if product else v.sku,
                variant_name=v.name or "",
                sku=v.sku,
                image_url=v.image_url or (product.primary_image_url if product else None),
                unit_price_cents=v.price_cents,
                qty=q,
                tax_rate_bp=product.tax_rate_bp if product else 2200,
                line_tax_cents=tax_from_gross(v.price_cents * q, product.tax_rate_bp if product else 2200),
                line_total_cents=v.price_cents * q,
            )
        )

    if reserve_stock:
        for v, q in rows:
            v.stock_reserved = int(v.stock_reserved) + q
            session.add(v)
            session.add(
                StockReservation(
                    variant_id=v.id,
                    order_id=order.id,
                    qty=q,
                    expires_at=utcnow() + timedelta(minutes=30),
                )
            )

    if payment_status is not None:
        session.add(
            Payment(
                order_id=order.id,
                provider="mock",
                provider_ref=f"mock_pi_{uuid.uuid4().hex[:24]}",
                status=payment_status,
                method=PaymentMethod.CARD,
                amount_cents=total,
                currency=order.currency,
                card_brand="visa",
                card_last4="4242",
                captured_at=utcnow() if payment_status == PaymentStatus.SUCCEEDED else None,
            )
        )

    if with_initial_event:
        session.add(
            OrderEvent(
                order_id=order.id,
                from_status=None,
                to_status=status,
                actor_type=ActorType.CUSTOMER,
                message="Ordine creato",
            )
        )

    session.commit()
    session.refresh(order)
    return order


def make_refund(
    session: Session,
    order: Order,
    *,
    amount_cents: int,
    status: RefundStatus = RefundStatus.SUCCEEDED,
    reason: str = "Reso",
    created_at: datetime | None = None,
    update_order_total: bool = True,
) -> Refund:
    """Riga di rimborso scritta direttamente: serve ai test di analytics e di stato."""
    from sqlmodel import select

    payment = session.exec(select(Payment).where(Payment.order_id == order.id)).first()
    if payment is None:
        raise ValueError("l'ordine non ha un pagamento da rimborsare")
    refund = Refund(
        payment_id=payment.id,
        order_id=order.id,
        amount_cents=amount_cents,
        currency=order.currency,
        reason=reason,
        status=status,
    )
    if created_at is not None:
        refund.created_at = created_at
    session.add(refund)
    if update_order_total and status != RefundStatus.FAILED:
        order.refunded_total_cents = int(order.refunded_total_cents) + amount_cents
        payment.status = (
            PaymentStatus.REFUNDED
            if order.refunded_total_cents >= payment.amount_cents
            else PaymentStatus.PARTIALLY_REFUNDED
        )
        session.add(order)
        session.add(payment)
    session.commit()
    session.refresh(refund)
    return refund
