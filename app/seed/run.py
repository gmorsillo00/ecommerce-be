"""Caricamento dei dati dimostrativi di Alba Store.

    python -m app.seed.run              # idempotente: crea o aggiorna, non duplica
    python -m app.seed.run --reset      # svuota le tabelle di dominio e ricarica
    python -m app.seed.run --quiet      # solo il riepilogo finale

Regole rispettate (CLAUDE.md, docs/API_CONTRACT.md § 9, docs/ORDER_STATE_MACHINE.md):

- **idempotenza**: ogni entità ha una chiave naturale (slug, SKU, email, codice, numero
  ordine, chiave di impostazione). Rieseguire lo script aggiorna o salta, mai duplica;
- **denaro**: solo interi in centesimi, IVA inclusa nei prezzi al pubblico;
- **totali che chiudono**: `total = subtotal - discount + shipping`, IVA scorporata per
  riga con `app.core.money.tax_from_gross`. Un ordine incoerente falsificherebbe la
  dashboard, quindi la coerenza è verificata a runtime e fa fallire il seed;
- **storia coerente**: ogni ordine ha righe congelate, un pagamento coerente con lo stato
  e la catena completa di `order_events` prevista dalla macchina a stati;
- **niente service applicativi**: si scrive direttamente sui modelli, così il seed non
  dipende dai moduli degli altri agent.

Nota deliberata: lo stock delle varianti è quello *dichiarato* in `data.py` (con
esaurimenti e scorte basse pensati per la dimostrazione). Lo storico ordini **non** lo
decrementa a posteriori: sarebbe una ricostruzione contabile inutile e renderebbe
imprevedibile ciò che si vede in vetrina.
"""

from __future__ import annotations

import argparse
import random
import re
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, text
from sqlalchemy.orm import configure_mappers
from sqlmodel import Session, select

from app.core.config import settings
from app.core.money import apply_bp, tax_from_gross
from app.core.security import hash_password
from app.db.session import session_scope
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
    StoreSetting,
    User,
    UserRole,
    Variant,
    VariantOptionValue,
    utcnow,
)
from app.seed import data

try:  # pragma: no cover - dipende dal tzdata di sistema
    STORE_TZ = ZoneInfo(settings.TZ_STORE)
except Exception:  # pragma: no cover
    STORE_TZ = UTC


# --- compatibilità mapper (workaround temporaneo, vedi report) -------------------------------

_COLLECTION = re.compile(r"^(?:list|List|set|Set|Sequence)\[(.+)\]$")




# --- tabelle di dominio (per --reset) -------------------------------------------------------

#: Ordine irrilevante grazie a CASCADE, ma tenuto leggibile. `alembic_version` **esclusa**.
DOMAIN_TABLES: tuple[str, ...] = (
    "order_events",
    "order_items",
    "refunds",
    "payments",
    "stock_reservations",
    "orders",
    "cart_items",
    "carts",
    "reviews",
    "variant_option_values",
    "variants",
    "product_option_values",
    "product_options",
    "product_images",
    "products",
    "categories",
    "coupons",
    "addresses",
    "user_sessions",
    "users",
    "webhook_events",
    "idempotency_keys",
    "store_settings",
)

COUNTED_TABLES: tuple[str, ...] = (
    "categories",
    "products",
    "product_images",
    "product_options",
    "product_option_values",
    "variants",
    "reviews",
    "users",
    "addresses",
    "coupons",
    "carts",
    "cart_items",
    "orders",
    "order_items",
    "order_events",
    "payments",
    "refunds",
    "store_settings",
)


# --- configurazione del negozio -------------------------------------------------------------


@dataclass(frozen=True)
class ShopConfig:
    shipping_flat_cents: int
    shipping_express_cents: int
    free_shipping_threshold_cents: int
    currency: str


def _shop_config() -> ShopConfig:
    return ShopConfig(
        shipping_flat_cents=settings.SHIPPING_FLAT_CENTS,
        shipping_express_cents=settings.SHIPPING_EXPRESS_CENTS,
        free_shipping_threshold_cents=settings.FREE_SHIPPING_THRESHOLD_CENTS,
        currency=settings.CURRENCY,
    )


# --- utilità ---------------------------------------------------------------------------------


def _days_ago(days: int) -> datetime:
    return utcnow() - timedelta(days=days)


def _clip_to_now(moment: datetime, *, margin_minutes: int = 2) -> datetime:
    """Nessun evento nel futuro: la dashboard mostrerebbe consegne non ancora avvenute."""
    ceiling = utcnow() - timedelta(minutes=margin_minutes)
    return moment if moment <= ceiling else ceiling


def _weighted_choice(rng: random.Random, options: list[tuple[object, float]]):
    values = [o for o, _ in options]
    weights = [w for _, w in options]
    return rng.choices(values, weights=weights, k=1)[0]


def _count(session: Session, table: str) -> int:
    return int(session.execute(text(f"SELECT count(*) FROM {table}")).scalar_one())


# --- reset -----------------------------------------------------------------------------------


def reset_domain(session: Session) -> None:
    """Svuota le tabelle di dominio. **Non** toccare `alembic_version`."""
    session.execute(text(f"TRUNCATE TABLE {', '.join(DOMAIN_TABLES)} RESTART IDENTITY CASCADE"))
    session.execute(text("ALTER SEQUENCE order_number_seq RESTART WITH 1"))


# --- categorie -------------------------------------------------------------------------------


def seed_categories(session: Session) -> dict[str, Category]:
    out: dict[str, Category] = {}
    for spec in data.CATEGORIES:
        cat = session.exec(select(Category).where(Category.slug == spec.slug)).first()
        if cat is None:
            cat = Category(slug=spec.slug)
            session.add(cat)
        cat.name = spec.name
        cat.description = spec.description
        cat.image_url = data.image_url(f"cat-{spec.slug}", 1)
        cat.position = spec.position
        cat.is_active = True
        out[spec.slug] = cat
    session.flush()
    return out


# --- prodotti --------------------------------------------------------------------------------


def seed_products(session: Session, categories: dict[str, Category]) -> dict[str, Product]:
    out: dict[str, Product] = {}
    for spec in data.PRODUCTS:
        published = _days_ago(spec.published_days_ago)
        product = session.exec(select(Product).where(Product.slug == spec.slug)).first()
        if product is None:
            product = Product(slug=spec.slug, created_at=published)
            session.add(product)
        product.name = spec.name
        product.subtitle = spec.subtitle
        product.description = spec.description
        product.brand = spec.brand
        product.category_id = categories[spec.category_slug].id
        product.tax_rate_bp = spec.tax_rate_bp
        product.attributes = dict(spec.attributes)
        product.is_active = True
        product.is_featured = spec.is_featured
        product.published_at = published
        session.flush()

        _sync_images(session, product, spec)
        value_ids = _sync_options(session, product, spec)
        _sync_variants(session, product, spec, value_ids)
        out[spec.slug] = product
    session.flush()
    return out


def _sync_images(session: Session, product: Product, spec: data.ProductSpec) -> None:
    existing = {
        img.position: img
        for img in session.exec(select(ProductImage).where(ProductImage.product_id == product.id)).all()
    }
    for position in range(1, spec.images + 1):
        img = existing.pop(position, None)
        if img is None:
            img = ProductImage(product_id=product.id, position=position)
            session.add(img)
        img.url = data.image_url(spec.slug, position)
        img.alt = data.image_alt(spec.name, position)
        img.is_primary = position == 1
    for leftover in existing.values():  # il catalogo ha ridotto le foto: allineati
        session.delete(leftover)
    session.flush()


def _sync_options(
    session: Session, product: Product, spec: data.ProductSpec
) -> dict[tuple[str, str], ProductOptionValue]:
    """Allinea opzioni e valori; ritorna la mappa (opzione, valore) → riga."""
    values: dict[tuple[str, str], ProductOptionValue] = {}
    for position, option_spec in enumerate(spec.options, start=1):
        option = session.exec(
            select(ProductOption).where(
                ProductOption.product_id == product.id, ProductOption.name == option_spec.name
            )
        ).first()
        if option is None:
            option = ProductOption(product_id=product.id, name=option_spec.name)
            session.add(option)
        option.position = position
        session.flush()

        for value_position, value_spec in enumerate(option_spec.values, start=1):
            value = session.exec(
                select(ProductOptionValue).where(
                    ProductOptionValue.option_id == option.id,
                    ProductOptionValue.value == value_spec.value,
                )
            ).first()
            if value is None:
                value = ProductOptionValue(option_id=option.id, value=value_spec.value)
                session.add(value)
            value.position = value_position
            value.hex_color = value_spec.hex_color
            values[(option_spec.name, value_spec.value)] = value
        session.flush()
    return values


def _sync_variants(
    session: Session,
    product: Product,
    spec: data.ProductSpec,
    option_values: dict[tuple[str, str], ProductOptionValue],
) -> None:
    for position, variant_spec in enumerate(spec.variants, start=1):
        variant = session.exec(select(Variant).where(Variant.sku == variant_spec.sku)).first()
        if variant is None:
            variant = Variant(sku=variant_spec.sku, product_id=product.id)
            session.add(variant)
        variant.product_id = product.id
        variant.name = variant_spec.label
        variant.price_cents = variant_spec.price_cents
        variant.compare_at_cents = variant_spec.compare_at_cents
        # Lo stock dichiarato è la verità, ma il vincolo `stock_reserved <= stock_on_hand`
        # non si viola mai: se c'è una riservazione aperta, si tiene il massimo.
        variant.stock_on_hand = max(variant_spec.stock_on_hand, variant.stock_reserved or 0)
        variant.low_stock_threshold = variant_spec.low_stock_threshold
        variant.weight_grams = variant_spec.weight_grams
        variant.image_url = data.image_url(spec.slug, variant_spec.image_index)
        variant.is_active = True
        variant.position = position
        session.flush()

        wanted = {
            option_values[(spec.options[axis].name, value)].id
            for axis, value in enumerate(variant_spec.options)
        }
        current = {
            link.option_value_id: link
            for link in session.exec(
                select(VariantOptionValue).where(VariantOptionValue.variant_id == variant.id)
            ).all()
        }
        for value_id in wanted - set(current):
            session.add(VariantOptionValue(variant_id=variant.id, option_value_id=value_id))
        for value_id in set(current) - wanted:
            session.delete(current[value_id])
    session.flush()


# --- utenti ----------------------------------------------------------------------------------

#: Indirizzo di fatturazione/spedizione per email, usato negli snapshot degli ordini.
AddressSnapshot = dict[str, str | None]


def seed_users(session: Session) -> tuple[dict[str, User], dict[str, AddressSnapshot]]:
    snapshots: dict[str, AddressSnapshot] = {}
    users: dict[str, User] = {}

    admin = _upsert_user(
        session,
        email=settings.ADMIN_EMAIL,
        full_name="Amministrazione Alba",
        password=settings.ADMIN_PASSWORD,
        role=UserRole.ADMIN,
        phone="+39 02 8901 4455",
        created_days_ago=365,
        force_password=True,
    )
    users[admin.email] = admin

    demo_spec = data.CustomerSpec(
        email=settings.DEMO_CUSTOMER_EMAIL,
        full_name="Martina Rossi",
        password=settings.DEMO_CUSTOMER_PASSWORD,
        phone="+39 347 220 1188",
        line1="Via Melzo 14",
        city="Milano",
        province="MI",
        postal_code="20129",
        created_days_ago=240,
    )
    for spec in (demo_spec, *data.CUSTOMERS):
        user = _upsert_user(
            session,
            email=spec.email,
            full_name=spec.full_name,
            password=spec.password,
            role=UserRole.CUSTOMER,
            phone=spec.phone,
            created_days_ago=spec.created_days_ago,
            force_password=spec.email == settings.DEMO_CUSTOMER_EMAIL,
        )
        users[user.email] = user
        snapshots[user.email] = _upsert_address(session, user, spec)

    for guest in data.GUESTS:
        snapshots[guest.email] = {
            "first_name": guest.first_name,
            "last_name": guest.last_name,
            "company": None,
            "line1": guest.line1,
            "line2": None,
            "city": guest.city,
            "province": guest.province,
            "postal_code": guest.postal_code,
            "country_code": "IT",
            "phone": guest.phone,
        }

    session.flush()
    return users, snapshots


def _upsert_user(
    session: Session,
    *,
    email: str,
    full_name: str,
    password: str,
    role: UserRole,
    phone: str,
    created_days_ago: int,
    force_password: bool,
) -> User:
    normalized = email.strip().lower()
    user = session.exec(select(User).where(User.email == normalized)).first()
    if user is None:
        user = User(
            email=normalized,
            password_hash=hash_password(password),
            full_name=full_name,
            created_at=_days_ago(created_days_ago),
        )
        session.add(user)
    elif force_password:
        # admin e cliente demo seguono sempre le settings: cambiando ADMIN_PASSWORD
        # il seed deve permettere di entrare con la nuova.
        user.password_hash = hash_password(password)
    user.full_name = full_name
    user.phone = phone
    user.role = role
    user.is_active = True
    session.flush()
    return user


def _upsert_address(session: Session, user: User, spec: data.CustomerSpec) -> AddressSnapshot:
    first_name, _, last_name = spec.full_name.partition(" ")
    address = session.exec(
        select(Address).where(Address.user_id == user.id, Address.line1 == spec.line1)
    ).first()
    if address is None:
        address = Address(user_id=user.id, line1=spec.line1)
        session.add(address)
    address.first_name = first_name
    address.last_name = last_name or first_name
    address.city = spec.city
    address.province = spec.province
    address.postal_code = spec.postal_code
    address.country_code = "IT"
    address.phone = spec.phone
    address.is_default_shipping = True
    address.is_default_billing = True
    session.flush()
    return address.as_snapshot()


# --- coupon ----------------------------------------------------------------------------------


def seed_coupons(session: Session) -> dict[str, Coupon]:
    out: dict[str, Coupon] = {}
    for spec in data.COUPONS:
        coupon = session.exec(select(Coupon).where(Coupon.code == spec.code)).first()
        if coupon is None:
            coupon = Coupon(code=spec.code, kind=CouponKind(spec.kind), value=spec.value)
            session.add(coupon)
        coupon.kind = CouponKind(spec.kind)
        coupon.value = spec.value
        coupon.label = spec.label
        coupon.min_subtotal_cents = spec.min_subtotal_cents
        coupon.max_discount_cents = spec.max_discount_cents
        coupon.usage_limit = spec.usage_limit
        coupon.per_customer_limit = spec.per_customer_limit
        coupon.starts_at = _days_ago(spec.starts_days_ago) if spec.starts_days_ago else None
        if spec.ended_days_ago is not None:
            coupon.ends_at = _days_ago(spec.ended_days_ago)
        elif spec.ends_days_ahead is not None:
            coupon.ends_at = utcnow() + timedelta(days=spec.ends_days_ahead)
        else:
            coupon.ends_at = None
        coupon.is_active = spec.is_active
        out[spec.code] = coupon
    session.flush()
    return out


# --- recensioni ------------------------------------------------------------------------------


def seed_reviews(session: Session, products: dict[str, Product], users: dict[str, User]) -> int:
    created = 0
    for spec in data.REVIEWS:
        product = products.get(spec.product_slug)
        author = users.get(spec.author_email)
        if product is None or author is None:
            continue
        review = session.exec(
            select(Review).where(Review.product_id == product.id, Review.user_id == author.id)
        ).first()
        if review is None:
            review = Review(
                product_id=product.id,
                user_id=author.id,
                created_at=_days_ago(spec.days_ago),
            )
            session.add(review)
            created += 1
        review.author_name = author.full_name
        review.rating = spec.rating
        review.title = spec.title
        review.body = spec.body
        review.is_approved = True
    session.flush()
    _recompute_ratings(session)
    return created


def _recompute_ratings(session: Session) -> None:
    """`rating_sum`/`rating_count` derivano dalle recensioni approvate: mai a mano."""
    session.execute(
        text(
            """
            UPDATE products p
               SET rating_sum = COALESCE(r.total, 0),
                   rating_count = COALESCE(r.qty, 0)
              FROM (SELECT product_id, SUM(rating) AS total, COUNT(*) AS qty
                      FROM reviews WHERE is_approved GROUP BY product_id) r
             WHERE p.id = r.product_id
            """
        )
    )
    session.execute(
        text(
            """
            UPDATE products SET rating_sum = 0, rating_count = 0
             WHERE id NOT IN (SELECT product_id FROM reviews WHERE is_approved)
            """
        )
    )


# --- impostazioni ----------------------------------------------------------------------------


def seed_store_settings(session: Session) -> int:
    rows = data.store_settings_rows()
    for key, value, description in rows:
        setting = session.get(StoreSetting, key)
        if setting is None:
            setting = StoreSetting(key=key)
            session.add(setting)
        setting.value = value
        setting.description = description
    session.flush()
    return len(rows)


# --- storico ordini --------------------------------------------------------------------------


@dataclass
class _Line:
    variant: Variant
    product: Product
    qty: int
    unit_price_cents: int
    line_total_cents: int
    line_tax_cents: int
    tax_rate_bp: int


@dataclass
class _Totals:
    subtotal_cents: int
    discount_cents: int
    shipping_cents: int
    tax_cents: int
    total_cents: int


def _compute_totals(
    lines: list[_Line], coupon: Coupon | None, method: ShippingMethod, cfg: ShopConfig
) -> _Totals:
    """docs/API_CONTRACT.md § 9, alla lettera. Se non chiude, è un bug bloccante."""
    subtotal = sum(line.line_total_cents for line in lines)
    discount = 0
    free_shipping = False
    if coupon is not None:
        if coupon.kind == CouponKind.PERCENT:
            discount = apply_bp(subtotal, coupon.value)
            if coupon.max_discount_cents is not None:
                discount = min(discount, coupon.max_discount_cents)
        elif coupon.kind == CouponKind.FIXED:
            discount = min(coupon.value, subtotal)
        else:
            free_shipping = True
    after_discount = subtotal - discount
    if free_shipping or after_discount >= cfg.free_shipping_threshold_cents:
        shipping = 0
    else:
        shipping = cfg.shipping_express_cents if method == ShippingMethod.EXPRESS else cfg.shipping_flat_cents
    tax = sum(line.line_tax_cents for line in lines)
    total = subtotal - discount + shipping
    # Invarianti verificate una per una: un ordine che non chiude falsifica la dashboard.
    if subtotal != sum(line.unit_price_cents * line.qty for line in lines):
        raise RuntimeError("subtotale diverso dalla somma delle righe")
    if not 0 <= discount <= subtotal or total <= 0 or tax > subtotal:
        raise RuntimeError(f"totali incoerenti: {subtotal=} {discount=} {shipping=} {total=}")
    return _Totals(subtotal, discount, shipping, tax, total)


def _sellable(session: Session) -> list[tuple[Variant, Product, float]]:
    """Varianti vendibili con il loro peso commerciale (forma del grafico best seller)."""
    popularity = {spec.slug: spec.popularity for spec in data.PRODUCTS}
    rows = session.exec(
        select(Variant, Product).where(
            Variant.product_id == Product.id,
            Variant.is_active == True,  # noqa: E712 - confronto SQL, non Python
            Product.is_active == True,  # noqa: E712
        )
    ).all()
    out: list[tuple[Variant, Product, float]] = []
    for variant, product in rows:
        weight = float(popularity.get(product.slug, 4))
        if product.is_featured:
            weight *= 1.4
        out.append((variant, product, weight))
    out.sort(key=lambda row: row[0].sku)  # ordine stabile ⇒ campionamento riproducibile
    return out


def _order_moments(rng: random.Random, plan: data.OrderPlan) -> list[datetime]:
    """Date sparse su `span_days`, con più volume nel weekend e una crescita nel tempo."""
    today_local = utcnow().astimezone(STORE_TZ).date()
    first_day = today_local - timedelta(days=plan.span_days - 1)
    weights: list[float] = []
    for offset in range(plan.span_days):
        day = first_day + timedelta(days=offset)
        weight = plan.weekday_weights[day.weekday()]
        # Trend in crescita: il negozio vende sempre di più, così la curva degli incassi
        # ha una pendenza credibile e le ultime settimane hanno ordini ancora «vivi».
        weight *= 0.55 + 1.15 * (offset / max(1, plan.span_days - 1))
        weights.append(weight)

    hours = [hour for hour, _ in plan.hour_weights]
    hour_weights = [weight for _, weight in plan.hour_weights]
    offsets = rng.choices(range(plan.span_days), weights=weights, k=plan.count)
    moments: list[datetime] = []
    for offset in sorted(offsets):
        day: date = first_day + timedelta(days=offset)
        hour = rng.choices(hours, weights=hour_weights, k=1)[0]
        local = datetime(
            day.year, day.month, day.day, hour, rng.randrange(60), rng.randrange(60), tzinfo=STORE_TZ
        )
        moments.append(_clip_to_now(local.astimezone(UTC), margin_minutes=6))
    moments.sort()
    return moments


def _status_for_age(rng: random.Random, age_days: float) -> OrderStatus:
    """Più l'ordine è vecchio, più è avanzato nel ciclo di vita: nessuna consegna di ieri."""
    if age_days >= 21:
        pool = [
            (OrderStatus.DELIVERED, 80.0),
            (OrderStatus.CANCELLED, 8.0),
            (OrderStatus.SHIPPED, 5.0),
            (OrderStatus.PAYMENT_FAILED, 3.0),
            (OrderStatus.PARTIALLY_REFUNDED, 2.0),
            (OrderStatus.REFUNDED, 2.0),
        ]
    elif age_days >= 9:
        pool = [
            (OrderStatus.DELIVERED, 58.0),
            (OrderStatus.SHIPPED, 22.0),
            (OrderStatus.CANCELLED, 8.0),
            (OrderStatus.PROCESSING, 6.0),
            (OrderStatus.PARTIALLY_REFUNDED, 3.0),
            (OrderStatus.REFUNDED, 3.0),
        ]
    elif age_days >= 4:
        pool = [
            (OrderStatus.SHIPPED, 42.0),
            (OrderStatus.PROCESSING, 22.0),
            (OrderStatus.DELIVERED, 18.0),
            (OrderStatus.PAID, 10.0),
            (OrderStatus.CANCELLED, 8.0),
        ]
    elif age_days >= 2:
        pool = [
            (OrderStatus.PROCESSING, 38.0),
            (OrderStatus.PAID, 24.0),
            (OrderStatus.SHIPPED, 22.0),
            (OrderStatus.PENDING_PAYMENT, 8.0),
            (OrderStatus.CANCELLED, 8.0),
        ]
    else:
        pool = [
            (OrderStatus.PAID, 40.0),
            (OrderStatus.PENDING_PAYMENT, 22.0),
            (OrderStatus.PROCESSING, 20.0),
            (OrderStatus.PAYMENT_FAILED, 10.0),
            (OrderStatus.CANCELLED, 8.0),
        ]
    return _weighted_choice(rng, pool)  # type: ignore[return-value]


def _force_status_mix(statuses: list[OrderStatus]) -> None:
    """Garantisce che ogni stato interessante compaia, qualunque sia il sorteggio.

    Senza questa correzione la coda di stati «vivi» (da pagare, da spedire) dipenderebbe
    dal caso: con un archivio di 120 giorni quasi tutto finisce `delivered` e i pannelli
    operativi dell'admin restano vuoti.
    """
    total = len(statuses)
    oldest = range(0, max(1, total // 3))  # terzo più vecchio: resi e annulli
    recent = range(max(0, total - 20), total)  # ultime due settimane circa
    fresh = range(max(0, total - 6), total)  # ultimi giorni: pagamenti ancora aperti
    delivered = {OrderStatus.DELIVERED}
    closed = {OrderStatus.DELIVERED, OrderStatus.SHIPPED}

    def place(indexes, status: OrderStatus, floor: int, replaceable: set[OrderStatus]) -> None:
        """Porta `status` ad almeno `floor` occorrenze, pescando dagli indici indicati."""
        needed = floor - sum(1 for s in statuses if s == status)
        for index in indexes:
            if needed <= 0:
                return
            if statuses[index] in replaceable:
                statuses[index] = status
                needed -= 1

    place(oldest, OrderStatus.REFUNDED, 3, delivered)
    place(oldest, OrderStatus.PARTIALLY_REFUNDED, 2, delivered)
    place(oldest, OrderStatus.CANCELLED, 4, delivered)
    # Coda operativa, dal più recente all'indietro: da pagare → pagati → in preparazione
    # → spediti. Così l'admin ha sempre qualcosa da fare in ogni pannello.
    place(reversed(fresh), OrderStatus.PENDING_PAYMENT, 2, closed | {OrderStatus.PROCESSING})
    place(reversed(fresh), OrderStatus.PAID, 4, closed | {OrderStatus.PROCESSING})
    place(recent, OrderStatus.PAYMENT_FAILED, 2, closed)
    place(recent, OrderStatus.PROCESSING, 6, closed)
    place(recent, OrderStatus.SHIPPED, 9, delivered)


def seed_orders(
    session: Session,
    users: dict[str, User],
    snapshots: dict[str, AddressSnapshot],
    coupons: dict[str, Coupon],
) -> tuple[int, int, list[str]]:
    """Crea lo storico ordini. Ritorna (creati, saltati, numeri di tutti gli ordini del seed)."""
    plan = data.ORDER_PLAN
    cfg = _shop_config()
    rng = random.Random(plan.rng_seed)
    sellable = _sellable(session)
    if not sellable:  # pragma: no cover - difensivo
        raise RuntimeError("nessuna variante vendibile: eseguire prima il seed del catalogo")
    variant_weights = [weight for _, _, weight in sellable]

    moments = _order_moments(rng, plan)
    now = utcnow()
    statuses = [_status_for_age(rng, (now - moment).total_seconds() / 86400.0) for moment in moments]
    _force_status_mix(statuses)

    demo_email = settings.DEMO_CUSTOMER_EMAIL.strip().lower()
    registered = [email for email in snapshots if email in users and email != demo_email]
    guest_emails = [guest.email for guest in data.GUESTS]
    demo_slots = {
        round(i * (plan.count - 1) / max(1, plan.demo_customer_orders - 1))
        for i in range(plan.demo_customer_orders)
    }

    created = skipped = 0
    numbers: list[str] = []
    #: (codice coupon, email) → volte usato. I dati dimostrativi non devono contraddire
    #: le regole che i service applicano: `per_customer_limit` vale anche nello storico.
    coupon_usage: dict[tuple[str, str], int] = {}
    for index, (placed_at, status) in enumerate(zip(moments, statuses, strict=True)):
        number = f"ORD-{placed_at.astimezone(STORE_TZ).year}-{index + 1:06d}"
        numbers.append(number)
        if session.exec(select(Order.id).where(Order.number == number)).first() is not None:
            skipped += 1
            continue

        if index in demo_slots:
            email = demo_email
        elif rng.random() < plan.guest_share:
            email = rng.choice(guest_emails)
        else:
            email = rng.choice(registered)
        buyer = users.get(email)
        snapshot = snapshots[email]

        lines = _build_lines(rng, sellable, variant_weights)
        method = ShippingMethod.EXPRESS if rng.random() < plan.express_share else ShippingMethod.STANDARD
        coupon = _pick_coupon(rng, coupons, lines, plan, email, coupon_usage)
        if coupon is not None:
            coupon_usage[(coupon.code, email)] = coupon_usage.get((coupon.code, email), 0) + 1
        totals = _compute_totals(lines, coupon, method, cfg)

        order = Order(
            number=number,
            user_id=buyer.id if buyer else None,
            email=email,
            status=status,
            currency=cfg.currency,
            subtotal_cents=totals.subtotal_cents,
            discount_cents=totals.discount_cents,
            shipping_cents=totals.shipping_cents,
            tax_cents=totals.tax_cents,
            total_cents=totals.total_cents,
            coupon_code=coupon.code if coupon else None,
            shipping_method=method,
            shipping_address=dict(snapshot),
            billing_address=dict(snapshot),
            customer_note=rng.choice(data.CUSTOMER_NOTES) if rng.random() < 0.18 else None,
            internal_note=rng.choice(data.INTERNAL_NOTES) if rng.random() < 0.1 else None,
            placed_at=placed_at,
            created_at=placed_at,
            updated_at=placed_at,
        )
        session.add(order)
        session.flush()

        for position, line in enumerate(lines):
            session.add(
                OrderItem(
                    order_id=order.id,
                    variant_id=line.variant.id,
                    product_id=line.product.id,
                    product_slug=line.product.slug,
                    product_name=line.product.name,
                    variant_name=line.variant.name,
                    sku=line.variant.sku,
                    image_url=line.variant.image_url,
                    unit_price_cents=line.unit_price_cents,
                    qty=line.qty,
                    tax_rate_bp=line.tax_rate_bp,
                    line_discount_cents=0,
                    line_tax_cents=line.line_tax_cents,
                    line_total_cents=line.line_total_cents,
                    created_at=placed_at + timedelta(milliseconds=position),
                    updated_at=placed_at + timedelta(milliseconds=position),
                )
            )

        _apply_lifecycle(session, rng, order, status, placed_at)
        created += 1

    _sync_order_sequence(session, len(moments))
    _recompute_coupon_usage(session, coupons)
    session.flush()
    return created, skipped, numbers


def _build_lines(
    rng: random.Random, sellable: list[tuple[Variant, Product, float]], weights: list[float]
) -> list[_Line]:
    wanted = _weighted_choice(rng, [(1, 44.0), (2, 30.0), (3, 17.0), (4, 9.0)])
    picked: dict[str, tuple[Variant, Product]] = {}
    attempts = 0
    while len(picked) < int(wanted) and attempts < 20:
        attempts += 1
        variant, product, _ = rng.choices(sellable, weights=weights, k=1)[0]
        picked.setdefault(variant.sku, (variant, product))
    lines: list[_Line] = []
    for variant, product in picked.values():
        qty = int(_weighted_choice(rng, [(1, 70.0), (2, 22.0), (3, 8.0)]))
        line_total = variant.price_cents * qty
        lines.append(
            _Line(
                variant=variant,
                product=product,
                qty=qty,
                unit_price_cents=variant.price_cents,
                line_total_cents=line_total,
                line_tax_cents=tax_from_gross(line_total, product.tax_rate_bp),
                tax_rate_bp=product.tax_rate_bp,
            )
        )
    return lines


def _pick_coupon(
    rng: random.Random,
    coupons: dict[str, Coupon],
    lines: list[_Line],
    plan: data.OrderPlan,
    email: str,
    usage: dict[tuple[str, str], int],
) -> Coupon | None:
    """Coupon applicabile per davvero: soglia minima, `usage_limit` e `per_customer_limit`.

    Un coupon usato più volte di quanto consenta il suo limite renderebbe i dati
    dimostrativi incompatibili con le regole che `services/pricing.py` applica.
    """
    if rng.random() >= plan.coupon_share:
        return None
    subtotal = sum(line.line_total_cents for line in lines)
    usable: list[Coupon] = []
    for code in data.USABLE_COUPON_CODES:
        coupon = coupons.get(code)
        if coupon is None or subtotal < coupon.min_subtotal_cents:
            continue
        per_customer = coupon.per_customer_limit
        if per_customer is not None and usage.get((code, email), 0) >= per_customer:
            continue
        if coupon.usage_limit is not None:
            total_used = sum(n for (used_code, _), n in usage.items() if used_code == code)
            if total_used >= coupon.usage_limit:
                continue
        usable.append(coupon)
    return rng.choice(usable) if usable else None


def _apply_lifecycle(
    session: Session,
    rng: random.Random,
    order: Order,
    status: OrderStatus,
    placed_at: datetime,
) -> None:
    """Timeline, pagamento, rimborsi ed eventi coerenti con ORDER_STATE_MACHINE.md."""
    paid_at = _clip_to_now(placed_at + timedelta(minutes=rng.randint(1, 24)))
    processing_at = _clip_to_now(paid_at + timedelta(hours=rng.randint(3, 22)))
    shipped_at = _clip_to_now(processing_at + timedelta(hours=rng.randint(5, 40)))
    delivered_at = _clip_to_now(shipped_at + timedelta(hours=rng.randint(18, 76)))

    carrier, tracking_prefix = rng.choice(data.CARRIERS)
    tracking = f"{tracking_prefix}{rng.randrange(10**9, 10**10)}"
    card_brand, card_last4 = rng.choice(data.CARD_BRANDS)

    events: list[tuple[OrderStatus | None, OrderStatus, ActorType, str, dict, datetime]] = [
        (None, OrderStatus.PENDING_PAYMENT, ActorType.CUSTOMER, "Ordine creato dal carrello", {}, placed_at)
    ]
    payment_status = PaymentStatus.REQUIRES_PAYMENT
    captured_at: datetime | None = None
    refund_amount = 0
    refund_at: datetime | None = None

    reached_paid = status not in {OrderStatus.PENDING_PAYMENT, OrderStatus.PAYMENT_FAILED}
    cancel_after_payment = status == OrderStatus.CANCELLED and rng.random() < 0.4

    if status == OrderStatus.PAYMENT_FAILED:
        events.append(
            (
                OrderStatus.PENDING_PAYMENT,
                OrderStatus.PAYMENT_FAILED,
                ActorType.WEBHOOK,
                "Pagamento rifiutato dal circuito",
                {"failure_code": "card_declined"},
                paid_at,
            )
        )
        payment_status = PaymentStatus.FAILED
    elif status == OrderStatus.CANCELLED and not cancel_after_payment:
        order.cancelled_at = _clip_to_now(placed_at + timedelta(hours=rng.randint(2, 30)))
        events.append(
            (
                OrderStatus.PENDING_PAYMENT,
                OrderStatus.CANCELLED,
                ActorType.CUSTOMER,
                rng.choice(data.CANCEL_REASONS),
                {},
                order.cancelled_at,
            )
        )
        payment_status = PaymentStatus.CANCELED
    elif reached_paid or cancel_after_payment:
        events.append(
            (
                OrderStatus.PENDING_PAYMENT,
                OrderStatus.PAID,
                ActorType.WEBHOOK,
                "Incasso confermato dal provider",
                {"card_brand": card_brand, "card_last4": card_last4},
                paid_at,
            )
        )
        order.paid_at = paid_at
        payment_status = PaymentStatus.SUCCEEDED
        captured_at = paid_at

    if status == OrderStatus.CANCELLED and cancel_after_payment:
        order.cancelled_at = _clip_to_now(paid_at + timedelta(hours=rng.randint(4, 36)))
        events.append(
            (
                OrderStatus.PAID,
                OrderStatus.CANCELLED,
                ActorType.ADMIN,
                rng.choice(data.CANCEL_REASONS),
                {"restocked": True},
                order.cancelled_at,
            )
        )
        payment_status = PaymentStatus.REFUNDED
        refund_amount = order.total_cents
        refund_at = order.cancelled_at

    advanced = {
        OrderStatus.PROCESSING,
        OrderStatus.SHIPPED,
        OrderStatus.DELIVERED,
        OrderStatus.PARTIALLY_REFUNDED,
        OrderStatus.REFUNDED,
    }
    if status in advanced:
        events.append(
            (
                OrderStatus.PAID,
                OrderStatus.PROCESSING,
                ActorType.ADMIN,
                "Preso in carico dal magazzino",
                {},
                processing_at,
            )
        )
    if status in {
        OrderStatus.SHIPPED,
        OrderStatus.DELIVERED,
        OrderStatus.PARTIALLY_REFUNDED,
        OrderStatus.REFUNDED,
    }:
        order.shipped_at = shipped_at
        order.carrier = carrier
        order.tracking_number = tracking
        events.append(
            (
                OrderStatus.PROCESSING,
                OrderStatus.SHIPPED,
                ActorType.ADMIN,
                f"Spedito con {carrier}",
                {"tracking_number": tracking, "carrier": carrier},
                shipped_at,
            )
        )
    if status in {OrderStatus.DELIVERED, OrderStatus.PARTIALLY_REFUNDED, OrderStatus.REFUNDED}:
        order.delivered_at = delivered_at
        events.append(
            (
                OrderStatus.SHIPPED,
                OrderStatus.DELIVERED,
                ActorType.SYSTEM,
                "Consegnato al destinatario",
                {"signed_by": order.shipping_address.get("last_name")},
                delivered_at,
            )
        )
    if status in {OrderStatus.PARTIALLY_REFUNDED, OrderStatus.REFUNDED}:
        refund_at = _clip_to_now(delivered_at + timedelta(days=rng.randint(1, 6)))
        reason = rng.choice(data.REFUND_REASONS)
        if status == OrderStatus.REFUNDED:
            refund_amount = order.total_cents
            payment_status = PaymentStatus.REFUNDED
        else:
            refund_amount = max(1, min(order.total_cents - 1, apply_bp(order.total_cents, 3500)))
            payment_status = PaymentStatus.PARTIALLY_REFUNDED
        events.append(
            (
                OrderStatus.DELIVERED,
                status,
                ActorType.ADMIN,
                reason,
                {"amount_cents": refund_amount},
                refund_at,
            )
        )

    order.refunded_total_cents = min(refund_amount, order.total_cents)
    last_moment = max(moment for *_, moment in events)
    order.updated_at = last_moment

    for from_status, to_status, actor, message, meta, moment in events:
        session.add(
            OrderEvent(
                order_id=order.id,
                from_status=from_status,
                to_status=to_status,
                actor_type=actor,
                message=message,
                meta=meta,
                created_at=moment,
            )
        )

    # La carta si conosce solo se l'addebito è stato almeno tentato.
    card_known = payment_status not in {PaymentStatus.REQUIRES_PAYMENT, PaymentStatus.CANCELED}
    payment = Payment(
        order_id=order.id,
        provider="mock",
        provider_ref=f"mock_pi_{order.number.replace('-', '_').lower()}",
        status=payment_status,
        method=PaymentMethod.CARD,
        amount_cents=order.total_cents,
        currency=order.currency,
        card_brand=card_brand if card_known else None,
        card_last4=card_last4 if card_known else None,
        failure_code="card_declined" if payment_status == PaymentStatus.FAILED else None,
        failure_message=(
            "La banca emittente ha rifiutato l'addebito" if payment_status == PaymentStatus.FAILED else None
        ),
        raw={"source": "seed", "provider": "mock"},
        captured_at=captured_at,
        created_at=placed_at,
        updated_at=last_moment,
    )
    session.add(payment)
    session.flush()

    if refund_amount > 0 and refund_at is not None:
        session.add(
            Refund(
                payment_id=payment.id,
                order_id=order.id,
                amount_cents=refund_amount,
                currency=order.currency,
                reason=rng.choice(data.REFUND_REASONS),
                provider_ref=f"mock_re_{order.number.replace('-', '_').lower()}",
                status=RefundStatus.SUCCEEDED,
                created_at=refund_at,
                updated_at=refund_at,
            )
        )


def _sync_order_sequence(session: Session, used: int) -> None:
    """La sequenza reale deve ripartire **sopra** i numeri consumati dal seed."""
    session.execute(
        text("SELECT setval('order_number_seq', GREATEST(nextval('order_number_seq'), :used))"),
        {"used": used + 1},
    )


def _recompute_coupon_usage(session: Session, coupons: dict[str, Coupon]) -> None:
    for coupon in coupons.values():
        used = session.execute(
            select(func.count()).select_from(Order).where(Order.coupon_code == coupon.code)
        ).scalar_one()
        coupon.used_count = int(used)


# --- carrelli abbandonati --------------------------------------------------------------------


def seed_abandoned_carts(session: Session) -> int:
    """Qualche carrello lasciato a metà: le viste admin non sono mai vuote.

    Nessuna riservazione di stock: sono carrelli vecchi, le riservazioni sarebbero
    comunque già scadute.
    """
    plan = data.ORDER_PLAN
    rng = random.Random(plan.rng_seed + 7)
    sellable = _sellable(session)
    weights = [weight for _, _, weight in sellable]
    created = 0
    for index in range(plan.abandoned_carts):
        token = f"seed-cart-{index:03d}"
        if session.exec(select(Cart.id).where(Cart.token == token)).first() is not None:
            continue
        created_at = _clip_to_now(_days_ago(rng.randint(1, 45)))
        cart = Cart(
            token=token,
            status=CartStatus.ABANDONED if rng.random() < 0.8 else CartStatus.ACTIVE,
            currency=settings.CURRENCY,
            expires_at=created_at + timedelta(days=settings.CART_TTL_DAYS),
            created_at=created_at,
            updated_at=created_at,
        )
        session.add(cart)
        session.flush()
        chosen: set[object] = set()  # una riga per variante: uq_cart_items_variant
        for _ in range(rng.randint(1, 3)):
            variant, _product, _weight = rng.choices(sellable, weights=weights, k=1)[0]
            if variant.id in chosen:
                continue
            chosen.add(variant.id)
            session.add(
                CartItem(
                    cart_id=cart.id,
                    variant_id=variant.id,
                    qty=rng.randint(1, 2),
                    created_at=created_at,
                    updated_at=created_at,
                )
            )
        created += 1
    session.flush()
    return created


# --- orchestrazione --------------------------------------------------------------------------


@dataclass
class SeedResult:
    counts: dict[str, int]
    #: Numeri degli ordini generati dal seed: le invarianti si verificano solo su questi,
    #: così i dati di altri moduli (o di un test in corso) non falsano il risultato.
    order_numbers: list[str]


def seed_all(session: Session, *, quiet: bool = False) -> SeedResult:
    def say(message: str) -> None:
        if not quiet:
            print(message)

    categories = seed_categories(session)
    say(f"  categorie ......... {len(categories)}")
    products = seed_products(session, categories)
    say(f"  prodotti .......... {len(products)}")
    users, snapshots = seed_users(session)
    say(f"  utenti ............ {len(users)} (+{len(data.GUESTS)} acquirenti ospiti)")
    coupons = seed_coupons(session)
    say(f"  coupon ............ {len(coupons)}")
    new_reviews = seed_reviews(session, products, users)
    say(f"  recensioni ........ {len(data.REVIEWS)} ({new_reviews} nuove)")
    n_settings = seed_store_settings(session)
    say(f"  impostazioni ...... {n_settings}")
    orders_created, orders_skipped, order_numbers = seed_orders(session, users, snapshots, coupons)
    say(f"  ordini ............ {orders_created} creati, {orders_skipped} già presenti")
    carts_created = seed_abandoned_carts(session)
    say(f"  carrelli abband. .. {carts_created} creati")

    return SeedResult(
        counts={table: _count(session, table) for table in COUNTED_TABLES},
        order_numbers=order_numbers,
    )


def verify_invariants(session: Session, order_numbers: list[str]) -> list[str]:
    """Controlli che devono valere sempre: se falliscono, la dashboard mente."""
    problems: list[str] = []
    scope = {"numbers": order_numbers}

    def check(sql: str) -> int:
        return int(session.execute(text(sql), scope).scalar_one())

    bad_totals = check(
        """
        SELECT count(*) FROM orders
         WHERE number = ANY(:numbers)
           AND total_cents <> subtotal_cents - discount_cents + shipping_cents
        """
    )
    if bad_totals:
        problems.append(f"{bad_totals} ordini con total_cents che non chiude (API_CONTRACT § 9)")

    bad_subtotals = check(
        """
        SELECT count(*) FROM (
            SELECT o.id FROM orders o
              JOIN order_items i ON i.order_id = o.id
             WHERE o.number = ANY(:numbers)
             GROUP BY o.id, o.subtotal_cents
            HAVING SUM(i.line_total_cents) <> o.subtotal_cents) x
        """
    )
    if bad_subtotals:
        problems.append(f"{bad_subtotals} ordini con subtotal ≠ Σ righe")

    bad_lines = check(
        """
        SELECT count(*) FROM order_items i JOIN orders o ON o.id = i.order_id
         WHERE o.number = ANY(:numbers) AND i.line_total_cents <> i.unit_price_cents * i.qty
        """
    )
    if bad_lines:
        problems.append(f"{bad_lines} righe con line_total ≠ unit_price × qty")

    bad_tax = check(
        """
        SELECT count(*) FROM (
            SELECT o.id FROM orders o JOIN order_items i ON i.order_id = o.id
             WHERE o.number = ANY(:numbers)
             GROUP BY o.id, o.tax_cents
            HAVING SUM(i.line_tax_cents) <> o.tax_cents) x
        """
    )
    if bad_tax:
        problems.append(f"{bad_tax} ordini con tax_cents ≠ Σ IVA di riga")

    # I dati dimostrativi non devono contraddire le regole che i service applicano:
    # nessun cliente può aver usato un coupon più volte del suo per_customer_limit.
    abused_coupons = check(
        """
        SELECT count(*) FROM (
            SELECT o.coupon_code, o.email FROM orders o
              JOIN coupons c ON c.code = o.coupon_code
             WHERE o.number = ANY(:numbers) AND c.per_customer_limit IS NOT NULL
             GROUP BY o.coupon_code, o.email, c.per_customer_limit
            HAVING count(*) > c.per_customer_limit) x
        """
    )
    if abused_coupons:
        problems.append(f"{abused_coupons} clienti oltre il per_customer_limit di un coupon")

    bad_payments = check(
        """
        SELECT count(*) FROM payments p JOIN orders o ON o.id = p.order_id
         WHERE o.number = ANY(:numbers) AND p.amount_cents <> o.total_cents
        """
    )
    if bad_payments:
        problems.append(f"{bad_payments} pagamenti con importo diverso dall'ordine")

    orphans = check(
        """
        SELECT count(*) FROM orders o
         WHERE o.number = ANY(:numbers)
           AND NOT EXISTS (SELECT 1 FROM order_events e WHERE e.order_id = o.id)
        """
    )
    if orphans:
        problems.append(f"{orphans} ordini senza alcun order_event")

    no_payment = check(
        """
        SELECT count(*) FROM orders o
         WHERE o.number = ANY(:numbers)
           AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.order_id = o.id)
        """
    )
    if no_payment:
        problems.append(f"{no_payment} ordini senza pagamento")

    future = check(
        """
        SELECT count(*) FROM orders
         WHERE number = ANY(:numbers)
           AND (placed_at > now() OR COALESCE(delivered_at, now()) > now()
                OR COALESCE(paid_at, now()) > now())
        """
    )
    if future:
        problems.append(f"{future} ordini con date nel futuro")

    bad_ratings = session.execute(
        text(
            """
            SELECT count(*) FROM products p
             WHERE p.rating_count <> (SELECT count(*) FROM reviews r
                                       WHERE r.product_id = p.id AND r.is_approved)
                OR p.rating_sum <> COALESCE((SELECT sum(rating) FROM reviews r
                                       WHERE r.product_id = p.id AND r.is_approved), 0)
            """
        )
    ).scalar_one()
    if bad_ratings:
        problems.append(f"{bad_ratings} prodotti con rating_sum/rating_count incoerenti")

    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.seed.run",
        description="Carica i dati dimostrativi di Alba Store (idempotente).",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="svuota le tabelle di dominio (non alembic_version) prima di ricaricare",
    )
    parser.add_argument("--quiet", action="store_true", help="stampa solo il riepilogo")
    args = parser.parse_args(argv)

    started = utcnow()
    configure_mappers()
    with session_scope() as session:
        if args.reset:
            if not args.quiet:
                print("Reset delle tabelle di dominio…")
            reset_domain(session)
        if not args.quiet:
            print(f"Seed di «{settings.STORE_NAME}» in corso…")
        result = seed_all(session, quiet=args.quiet)
        problems = verify_invariants(session, result.order_numbers)

    counts = result.counts
    width = max(len(name) for name in counts)
    print("\nConteggi finali:")
    for table, value in counts.items():
        print(f"  {table.ljust(width)}  {value:>6}")

    if problems:
        print("\nINVARIANTI VIOLATE:")
        for problem in problems:
            print(f"  - {problem}")
        return 1

    elapsed = (utcnow() - started).total_seconds()
    print(f"\nSeed completato in {elapsed:.1f}s. Invarianti verificate.")
    if settings.is_production:
        # Mai stampare credenziali fuori dallo sviluppo, nemmeno quelle di demo.
        print(f"  admin   : {settings.ADMIN_EMAIL}")
        print(f"  cliente : {settings.DEMO_CUSTOMER_EMAIL}")
    else:
        print(f"  admin   : {settings.ADMIN_EMAIL} / {settings.ADMIN_PASSWORD}")
        print(f"  cliente : {settings.DEMO_CUSTOMER_EMAIL} / {settings.DEMO_CUSTOMER_PASSWORD}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
