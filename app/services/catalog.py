"""Catalogo pubblico: elenco filtrato, dettaglio prodotto, categorie, ricerca, recensioni.

Invarianti di dominio (vedi `app/models/catalog.py`):

- il **prezzo** e lo **stock** vivono sulla variante: `price_cents` del prodotto è il minimo
  tra le varianti attive, `available_qty` è la somma delle disponibilità;
- i due aggregati sono calcolati **in SQL** (`_variant_aggregate`), non in Python su tutti i
  prodotti: servono anche a filtrare (`min/max_price_cents`, `in_stock`) e a ordinare
  (`price_asc`, `price_desc`), cose impossibili da fare correttamente dopo la paginazione;
- un prodotto non attivo non esiste per il pubblico: 404, non una lista vuota.

Ricerca full-text: l'espressione del `tsvector` in `_FTS_VECTOR` deve combaciare **carattere
per carattere** con quella dell'indice GIN `ix_products_fts`, altrimenti Postgres non lo usa
e la ricerca diventa una scansione sequenziale. Accanto c'è un fallback trigram su
`lower(name)` (indice `ix_products_name_trgm`) che assorbe i typo.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import status
from sqlalchemy import BigInteger, Select, desc, func, nullslast, or_, select, text, update
from sqlalchemy.dialects.postgresql import ARRAY, aggregate_order_by
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import noload, selectinload
from sqlalchemy.sql.elements import ColumnElement, TextClause
from sqlmodel import Session

from app.core.config import settings
from app.core.errors import AppError, conflict
from app.models import (
    REVENUE_STATUSES,
    Category,
    Order,
    OrderItem,
    Product,
    ProductImage,
    Review,
    User,
    Variant,
)
from app.schemas.catalog import (
    CategoryRef,
    ProductDetailOut,
    ProductImageOut,
    ProductListItemOut,
    ProductOptionOut,
    ProductOptionValueOut,
    ProductSort,
    ReviewOut,
    SuggestCategoryOut,
    SuggestProductOut,
    SuggestResponse,
    VariantOut,
)

#: Deve restare identica all'espressione dell'indice `ix_products_fts`.
_FTS_VECTOR = (
    "to_tsvector('italian'::regconfig, "
    "coalesce(products.name,'') || ' ' || "
    "coalesce(products.subtitle,'') || ' ' || "
    "coalesce(products.brand,'') || ' ' || "
    "coalesce(products.description,''))"
)

#: Numero massimo di suggerimenti (API_CONTRACT § 2: 5 prodotti + 3 categorie).
_SUGGEST_PRODUCTS = 5
_SUGGEST_CATEGORIES = 3
#: Prodotti correlati nella scheda.
_RELATED_LIMIT = 4


def _product_not_found(slug: str) -> AppError:
    """404 con codice stabile.

    Non uso `errors.not_found()` perché il suo messaggio è al femminile
    («Prodotto non trovata»); il `code` resta comunque `NOT_FOUND`.
    """
    return AppError(
        "NOT_FOUND",
        "Prodotto non trovato.",
        status.HTTP_404_NOT_FOUND,
        {"slug": slug},
    )


# --- aggregati -------------------------------------------------------------------------------


@dataclass(frozen=True)
class ProductAggregate:
    """Valori derivati dalle varianti **attive** di un prodotto.

    Calcolati in SQL nell'elenco (una sola query per pagina) e in Python nel dettaglio,
    dove le varianti sono comunque già caricate. Le due strade devono dare lo stesso
    risultato: `_variant_aggregate` e `from_variants` sono volutamente speculari.
    """

    price_cents: int
    compare_at_cents: int | None
    available_qty: int
    variant_count: int

    @classmethod
    def empty(cls) -> ProductAggregate:
        return cls(price_cents=0, compare_at_cents=None, available_qty=0, variant_count=0)

    @classmethod
    def from_variants(cls, variants: list[Variant]) -> ProductAggregate:
        active = [v for v in variants if v.is_active]
        if not active:
            return cls.empty()
        cheapest = min(active, key=lambda v: (v.price_cents, v.position))
        return cls(
            price_cents=cheapest.price_cents,
            compare_at_cents=cheapest.compare_at_cents,
            available_qty=sum(v.available_qty for v in active),
            variant_count=len(active),
        )


def _variant_aggregate():
    """Sottoquery `(product_id, min_price_cents, compare_at_cents, available_qty, variant_count)`.

    `compare_at_cents` è quello della variante **più economica** (è il prezzo barrato che
    accompagna `price_cents`): `array_agg ... ORDER BY price_cents` + primo elemento è il
    modo più diretto di fare un «argmin» senza window function.
    """
    return (
        select(
            Variant.product_id.label("product_id"),
            func.min(Variant.price_cents).label("min_price_cents"),
            func.array_agg(
                aggregate_order_by(
                    Variant.compare_at_cents,
                    Variant.price_cents.asc(),
                    Variant.position.asc(),
                ),
                type_=ARRAY(BigInteger),
            )[1].label("compare_at_cents"),
            func.coalesce(func.sum(func.greatest(Variant.stock_on_hand - Variant.stock_reserved, 0)), 0)
            .cast(BigInteger)
            .label("available_qty"),
            func.count().label("variant_count"),
        )
        .where(Variant.is_active.is_(True))
        .group_by(Variant.product_id)
        .subquery("variant_agg")
    )


def _sold_aggregate():
    """Quantità vendute per prodotto, solo su ordini in stato di incasso."""
    return (
        select(
            OrderItem.product_id.label("product_id"),
            func.coalesce(func.sum(OrderItem.qty), 0).cast(BigInteger).label("qty_sold"),
        )
        .join(Order, Order.id == OrderItem.order_id)
        .where(
            Order.status.in_(sorted(REVENUE_STATUSES)),
            OrderItem.product_id.is_not(None),
        )
        .group_by(OrderItem.product_id)
        .subquery("sold_agg")
    )


# --- ricerca ---------------------------------------------------------------------------------


def _fts_match(q: str) -> TextClause:
    return text(f"{_FTS_VECTOR} @@ websearch_to_tsquery('italian', :fts_match_q)").bindparams(fts_match_q=q)


def _fts_rank(q: str) -> TextClause:
    return text(f"ts_rank({_FTS_VECTOR}, websearch_to_tsquery('italian', :fts_rank_q))").bindparams(
        fts_rank_q=q
    )


def _trigram_match(q: str) -> TextClause:
    """Fallback per i typo: operatore `%` di pg_trgm, servito da `ix_products_name_trgm`."""
    return text("lower(products.name) % :trgm_q").bindparams(trgm_q=q)


def _search_predicate(q: str) -> ColumnElement[bool]:
    return or_(_fts_match(q), _trigram_match(q))


def _clean_query(q: str | None) -> str | None:
    if q is None:
        return None
    cleaned = " ".join(q.split())[:120]
    return cleaned or None


# --- elenco prodotti -------------------------------------------------------------------------


def _apply_product_filters(
    stmt: Select[Any],
    agg: Any,
    *,
    q: str | None,
    category: str | None,
    category_id: uuid.UUID | None,
    exclude_id: uuid.UUID | None,
    min_price_cents: int | None,
    max_price_cents: int | None,
    featured: bool | None,
    in_stock: bool | None,
) -> Select[Any]:
    # Catalogo **permanente**: i pezzi assegnati a un drop vivono solo nella pagina del
    # drop, e finché non vengono promossi non compaiono qui (API_CONTRACT § 10).
    # C'è un indice parziale dedicato: ix_products_catalog_permanent.
    stmt = stmt.where(Product.is_active.is_(True), Product.drop_id.is_(None))
    if q:
        stmt = stmt.where(_search_predicate(q))
    if category:
        stmt = stmt.where(
            Product.category_id.in_(
                select(Category.id).where(Category.slug == category, Category.is_active.is_(True))
            )
        )
    if category_id is not None:
        stmt = stmt.where(Product.category_id == category_id)
    if exclude_id is not None:
        stmt = stmt.where(Product.id != exclude_id)
    # Colonna nuda (non `coalesce`): per un prodotto senza varianti attive il prezzo è NULL
    # e ogni confronto è falso, quindi resta fuori da qualunque filtro di prezzo.
    if min_price_cents is not None:
        stmt = stmt.where(agg.c.min_price_cents >= min_price_cents)
    if max_price_cents is not None:
        stmt = stmt.where(agg.c.min_price_cents <= max_price_cents)
    if featured is not None:
        stmt = stmt.where(Product.is_featured.is_(featured))
    if in_stock is not None:
        available = func.coalesce(agg.c.available_qty, 0)
        stmt = stmt.where(available > 0) if in_stock else stmt.where(available <= 0)
    return stmt


def _apply_product_order(stmt: Select[Any], *, sort: str, agg: Any, sold: Any, q: str | None) -> Select[Any]:
    """`Product.id` come ultimo criterio: senza un ordine totale la paginazione non è stabile."""
    if sort == "relevance" and q:
        return stmt.order_by(desc(_fts_rank(q)), Product.created_at.desc(), Product.id)
    if sort == "price_asc":
        return stmt.order_by(nullslast(agg.c.min_price_cents.asc()), Product.name.asc(), Product.id)
    if sort == "price_desc":
        return stmt.order_by(nullslast(agg.c.min_price_cents.desc()), Product.name.asc(), Product.id)
    if sort == "name_asc":
        return stmt.order_by(Product.name.asc(), Product.id)
    if sort == "best_selling" and sold is not None:
        return stmt.order_by(nullslast(sold.c.qty_sold.desc()), Product.created_at.desc(), Product.id)
    return stmt.order_by(Product.created_at.desc(), Product.id)


def _query_products(
    session: Session,
    *,
    page: int,
    size: int,
    q: str | None,
    category: str | None,
    category_id: uuid.UUID | None,
    exclude_id: uuid.UUID | None,
    min_price_cents: int | None,
    max_price_cents: int | None,
    sort: str,
    featured: bool | None,
    in_stock: bool | None,
    lean: bool,
) -> tuple[list[Product], dict[uuid.UUID, ProductAggregate], int]:
    """Motore unico dell'elenco: due query (totale + pagina) più i caricamenti eager.

    `lean=True` scarta opzioni e varianti, che non servono a `ProductListItem` perché prezzo,
    disponibilità e numero di varianti arrivano già aggregati da SQL. `lean=False` lascia
    l'oggetto ORM completo, per chi consuma `list_products()` e legge `product.variants`.
    """
    q = _clean_query(q)
    if sort == "relevance" and not q:
        sort = "newest"

    agg = _variant_aggregate()
    sold = _sold_aggregate() if sort == "best_selling" else None
    filters = {
        "q": q,
        "category": category,
        "category_id": category_id,
        "exclude_id": exclude_id,
        "min_price_cents": min_price_cents,
        "max_price_cents": max_price_cents,
        "featured": featured,
        "in_stock": in_stock,
    }
    needs_agg_in_count = min_price_cents is not None or max_price_cents is not None or in_stock is not None

    count_stmt = select(func.count()).select_from(Product)
    if needs_agg_in_count:
        count_stmt = count_stmt.outerjoin(agg, agg.c.product_id == Product.id)
    total = int(session.execute(_apply_product_filters(count_stmt, agg, **filters)).scalar_one())
    if total == 0:
        return [], {}, 0

    stmt: Select[Any] = select(
        Product,
        agg.c.min_price_cents,
        agg.c.compare_at_cents,
        agg.c.available_qty,
        agg.c.variant_count,
    ).outerjoin(agg, agg.c.product_id == Product.id)
    if sold is not None:
        stmt = stmt.outerjoin(sold, sold.c.product_id == Product.id)
    stmt = _apply_product_filters(stmt, agg, **filters)
    stmt = _apply_product_order(stmt, sort=sort, agg=agg, sold=sold, q=q)

    # `Product.category` è many-to-one con lazy di default: senza questo è un N+1 per pagina.
    # Immagini, opzioni e varianti hanno già `lazy="selectin"` sul modello.
    options = [selectinload(Product.category)]
    if lean:
        options += [noload(Product.options), noload(Product.variants)]
    stmt = stmt.options(*options).offset(max(0, (page - 1) * size)).limit(size)

    products: list[Product] = []
    aggregates: dict[uuid.UUID, ProductAggregate] = {}
    for product, min_price, compare_at, available, variant_count in session.execute(stmt).all():
        products.append(product)
        aggregates[product.id] = ProductAggregate(
            price_cents=int(min_price or 0),
            compare_at_cents=int(compare_at) if compare_at is not None else None,
            available_qty=int(available or 0),
            variant_count=int(variant_count or 0),
        )
    return products, aggregates, total


def list_products(
    session: Session,
    *,
    page: int = 1,
    size: int = 20,
    q: str | None = None,
    category: str | None = None,
    min_price_cents: int | None = None,
    max_price_cents: int | None = None,
    sort: str = "newest",
    featured: bool | None = None,
    in_stock: bool | None = None,
) -> tuple[list[Product], int]:
    """Firma di `docs/INTERNAL_CONTRACT.md`: `(prodotti della pagina, totale filtrato)`.

    Restituisce oggetti ORM completi (varianti incluse), quindi
    `serialize_product_list_item(p)` funziona anche senza aggregato.
    """
    products, _aggregates, total = _query_products(
        session,
        page=page,
        size=size,
        q=q,
        category=category,
        category_id=None,
        exclude_id=None,
        min_price_cents=min_price_cents,
        max_price_cents=max_price_cents,
        sort=sort,
        featured=featured,
        in_stock=in_stock,
        lean=False,
    )
    return products, total


def list_product_items(
    session: Session,
    *,
    page: int = 1,
    size: int = 20,
    q: str | None = None,
    category: str | None = None,
    min_price_cents: int | None = None,
    max_price_cents: int | None = None,
    sort: ProductSort = "newest",
    featured: bool | None = None,
    in_stock: bool | None = None,
) -> tuple[list[ProductListItemOut], int]:
    """Variante usata dal router: DTO già pronti, senza caricare varianti e opzioni."""
    products, aggregates, total = _query_products(
        session,
        page=page,
        size=size,
        q=q,
        category=category,
        category_id=None,
        exclude_id=None,
        min_price_cents=min_price_cents,
        max_price_cents=max_price_cents,
        sort=sort,
        featured=featured,
        in_stock=in_stock,
        lean=True,
    )
    return [serialize_product_list_item(p, aggregates.get(p.id)) for p in products], total


# --- dettaglio prodotto ----------------------------------------------------------------------


def get_product_by_slug(session: Session, slug: str, *, lean: bool = False) -> Product:
    """Prodotto **attivo** dato lo slug. Inattivo o inesistente ⇒ 404 `NOT_FOUND`.

    `lean=True` salta i caricamenti eager del modello: serve a chi deve solo risolvere lo
    slug in un prodotto (le recensioni), che altrimenti pagherebbe sette query inutili.
    """
    stmt = (
        select(Product)
        .where(Product.slug == slug, Product.is_active.is_(True))
        .options(
            *(
                [
                    noload(Product.category),
                    noload(Product.images),
                    noload(Product.options),
                    noload(Product.variants),
                ]
                if lean
                else [selectinload(Product.category)]
            )
        )
        .limit(1)
    )
    product = session.execute(stmt).scalars().first()
    if product is None:
        raise _product_not_found(slug)
    return product


def _related_items(session: Session, product: Product) -> list[ProductListItemOut]:
    if product.category_id is None:
        return []
    products, aggregates, _total = _query_products(
        session,
        page=1,
        size=_RELATED_LIMIT,
        q=None,
        category=None,
        category_id=product.category_id,
        exclude_id=product.id,
        min_price_cents=None,
        max_price_cents=None,
        sort="newest",
        featured=None,
        in_stock=None,
        lean=True,
    )
    return [serialize_product_list_item(p, aggregates.get(p.id)) for p in products]


# --- categorie -------------------------------------------------------------------------------


def list_categories(session: Session) -> list[tuple[Category, int]]:
    """Categorie attive con il numero di prodotti attivi **direttamente** assegnati.

    Una sola query: `LEFT JOIN` su un conteggio raggruppato, così le categorie vuote
    compaiono con `0` invece di sparire.
    """
    counts = (
        select(
            Product.category_id.label("category_id"),
            func.count().label("product_count"),
        )
        .where(
            Product.is_active.is_(True),
            Product.category_id.is_not(None),
            Product.drop_id.is_(None),
        )
        .group_by(Product.category_id)
        .subquery("category_counts")
    )
    stmt = (
        select(Category, func.coalesce(counts.c.product_count, 0))
        .outerjoin(counts, counts.c.category_id == Category.id)
        .where(Category.is_active.is_(True))
        .order_by(Category.position.asc(), Category.name.asc(), Category.id)
    )
    return [(category, int(count or 0)) for category, count in session.execute(stmt).all()]


# --- suggerimenti ----------------------------------------------------------------------------


def suggest(session: Session, q: str) -> tuple[list[Product], list[Category]]:
    """Firma di `docs/INTERNAL_CONTRACT.md`: massimo 5 prodotti e 3 categorie."""
    cleaned = _clean_query(q)
    if not cleaned:
        return [], []

    products = list(
        session.execute(
            select(Product)
            .where(
                Product.is_active.is_(True),
                Product.drop_id.is_(None),
                _search_predicate(cleaned),
            )
            .options(noload(Product.options))
            .order_by(desc(_fts_rank(cleaned)), Product.created_at.desc(), Product.id)
            .limit(_SUGGEST_PRODUCTS)
        )
        .scalars()
        .all()
    )
    categories = list(
        session.execute(
            select(Category)
            .where(Category.is_active.is_(True), Category.name.icontains(cleaned, autoescape=True))
            .order_by(Category.position.asc(), Category.name.asc(), Category.id)
            .limit(_SUGGEST_CATEGORIES)
        )
        .scalars()
        .all()
    )
    return products, categories


def suggest_response(session: Session, q: str) -> SuggestResponse:
    products, categories = suggest(session, q)
    return SuggestResponse(
        products=[
            SuggestProductOut(
                slug=p.slug,
                name=p.name,
                image_url=p.primary_image_url,
                price_cents=ProductAggregate.from_variants(p.variants).price_cents,
            )
            for p in products
        ],
        categories=[SuggestCategoryOut(slug=c.slug, name=c.name) for c in categories],
    )


# --- recensioni ------------------------------------------------------------------------------


def list_reviews(
    session: Session, product: Product, *, page: int = 1, size: int = 20
) -> tuple[list[Review], int]:
    """Solo recensioni approvate, dalla più recente."""
    conditions = (Review.product_id == product.id, Review.is_approved.is_(True))
    total = int(session.execute(select(func.count()).select_from(Review).where(*conditions)).scalar_one())
    if total == 0:
        return [], 0
    rows = (
        session.execute(
            select(Review)
            .where(*conditions)
            .order_by(Review.created_at.desc(), Review.id)
            .offset(max(0, (page - 1) * size))
            .limit(size)
        )
        .scalars()
        .all()
    )
    return list(rows), total


def create_review(
    session: Session,
    product: Product,
    user: User,
    *,
    rating: int,
    title: str | None,
    body: str,
) -> Review:
    """Una recensione per utente e prodotto, contatori aggiornati nella stessa transazione.

    `rating_sum` / `rating_count` si incrementano con una `UPDATE ... SET x = x + n` eseguita
    dal database: leggere in Python e riscrivere perderebbe aggiornamenti concorrenti.
    Il vincolo `uq_reviews_product_user` è l'arbitro finale sul doppione (409 `CONFLICT`).
    """
    already = session.execute(
        select(Review.id).where(Review.product_id == product.id, Review.user_id == user.id).limit(1)
    ).first()
    if already is not None:
        raise conflict(
            "CONFLICT",
            "Hai già recensito questo prodotto.",
            product_id=str(product.id),
        )

    review = Review(
        product_id=product.id,
        user_id=user.id,
        author_name=user.full_name,
        rating=rating,
        title=title,
        body=body,
        is_approved=True,
    )
    session.add(review)
    try:
        session.flush()
        session.execute(
            update(Product)
            .where(Product.id == product.id)
            .values(
                rating_sum=Product.rating_sum + rating,
                rating_count=Product.rating_count + 1,
            )
        )
        session.commit()
    except IntegrityError as exc:  # corsa persa sul vincolo di unicità
        session.rollback()
        raise conflict(
            "CONFLICT",
            "Hai già recensito questo prodotto.",
            product_id=str(product.id),
        ) from exc
    return review


# --- serializzazione -------------------------------------------------------------------------


def _primary_image(product: Product) -> ProductImage | None:
    for image in product.images:
        if image.is_primary:
            return image
    return product.images[0] if product.images else None


def serialize_product_list_item(product: Product, agg: ProductAggregate | None = None) -> ProductListItemOut:
    """DTO d'elenco. `agg` arriva da SQL nell'elenco; senza, si ricava dalle varianti caricate."""
    data = agg if agg is not None else ProductAggregate.from_variants(list(product.variants))
    image = _primary_image(product)
    category = product.category
    return ProductListItemOut(
        id=product.id,
        slug=product.slug,
        name=product.name,
        subtitle=product.subtitle,
        brand=product.brand,
        category=(
            CategoryRef(id=category.id, slug=category.slug, name=category.name)
            if category is not None
            else None
        ),
        image_url=image.url if image is not None else None,
        image_alt=image.alt if image is not None else None,
        price_cents=data.price_cents,
        compare_at_cents=data.compare_at_cents,
        currency=settings.CURRENCY,
        in_stock=data.available_qty > 0,
        available_qty=data.available_qty,
        is_featured=product.is_featured,
        rating_avg=product.rating_avg,
        rating_count=product.rating_count,
        variant_count=data.variant_count,
        created_at=product.created_at,
    )


def serialize_variant(variant: Variant) -> VariantOut:
    return VariantOut(
        id=variant.id,
        sku=variant.sku,
        name=variant.name,
        price_cents=variant.price_cents,
        compare_at_cents=variant.compare_at_cents,
        currency=settings.CURRENCY,
        available_qty=variant.available_qty,
        in_stock=variant.in_stock,
        is_low_stock=variant.is_low_stock,
        option_value_ids=[link.option_value_id for link in variant.option_values],
        image_url=variant.image_url,
        weight_grams=variant.weight_grams,
        is_active=variant.is_active,
    )


def _string_attributes(raw: dict[str, Any] | None) -> dict[str, str]:
    """Il JSONB è libero, il contratto dichiara `Record<string, string>`."""
    if not raw:
        return {}
    return {str(k): "" if v is None else str(v) for k, v in raw.items()}


def serialize_product_detail(session: Session, product: Product) -> ProductDetailOut:
    base = serialize_product_list_item(product)
    return ProductDetailOut(
        **base.model_dump(),
        description=product.description,
        attributes=_string_attributes(product.attributes),
        tax_rate_bp=product.tax_rate_bp,
        images=[ProductImageOut.model_validate(i) for i in product.images],
        options=[
            ProductOptionOut(
                id=option.id,
                name=option.name,
                position=option.position,
                values=[ProductOptionValueOut.model_validate(v) for v in option.values],
            )
            for option in product.options
        ],
        variants=[serialize_variant(v) for v in product.variants],
        related=_related_items(session, product),
    )


def serialize_review(review: Review) -> ReviewOut:
    return ReviewOut.model_validate(review)
