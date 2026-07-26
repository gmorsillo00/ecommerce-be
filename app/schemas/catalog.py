"""DTO del catalogo pubblico — API_CONTRACT § 2.

Nomi dei campi e forma delle risposte sono **contratto**: il client Angular consuma
questi stessi nomi senza conversione. Non rinominare nulla senza aggiornare il documento.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer

#: Valori ammessi per `sort` su `GET /products`. `relevance` ha senso solo con `q`.
ProductSort = Literal["relevance", "newest", "price_asc", "price_desc", "name_asc", "best_selling"]


def _iso_utc(value: datetime) -> str:
    """ISO-8601 **UTC con `Z`**, come richiesto dal contratto.

    Pydantic da solo emette l'offset della `tzinfo` che arriva dal driver: se la sessione
    Postgres non fosse in UTC otterremmo `+02:00`. Qui la conversione è esplicita.
    """
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


UtcDatetime = Annotated[datetime, PlainSerializer(_iso_utc, return_type=str, when_used="json")]


class CatalogBase(BaseModel):
    """Base dei DTO di lettura: costruibili anche da istanze ORM."""

    model_config = ConfigDict(from_attributes=True)


# --- categorie ------------------------------------------------------------------------------


class CategoryRef(CatalogBase):
    """Riferimento minimo alla categoria, annidato nel prodotto."""

    id: uuid.UUID
    slug: str
    name: str


class CategoryOut(CatalogBase):
    id: uuid.UUID
    slug: str
    name: str
    description: str | None = None
    image_url: str | None = None
    parent_id: uuid.UUID | None = None
    position: int
    product_count: int


class CategoryListResponse(BaseModel):
    """`GET /categories` — albero piatto, il client lo ricompone con `parent_id`."""

    items: list[CategoryOut]


# --- prodotto -------------------------------------------------------------------------------


class ProductImageOut(CatalogBase):
    id: uuid.UUID
    url: str
    alt: str | None = None
    position: int
    is_primary: bool


class ProductOptionValueOut(CatalogBase):
    id: uuid.UUID
    value: str
    position: int
    hex_color: str | None = None


class ProductOptionOut(CatalogBase):
    id: uuid.UUID
    name: str
    position: int
    values: list[ProductOptionValueOut]


class VariantOut(CatalogBase):
    """Unità vendibile. Prezzo e stock vivono qui, non sul prodotto."""

    id: uuid.UUID
    sku: str
    name: str
    price_cents: int
    compare_at_cents: int | None = None
    currency: str = "EUR"
    available_qty: int
    in_stock: bool
    is_low_stock: bool
    option_value_ids: list[uuid.UUID] = Field(default_factory=list)
    image_url: str | None = None
    weight_grams: int | None = None
    is_active: bool


class ProductListItemOut(CatalogBase):
    id: uuid.UUID
    slug: str
    name: str
    subtitle: str | None = None
    brand: str | None = None
    category: CategoryRef | None = None
    image_url: str | None = None
    image_alt: str | None = None
    #: Prezzo minimo tra le varianti **attive** (0 se il prodotto non ne ha).
    price_cents: int
    compare_at_cents: int | None = None
    currency: str = "EUR"
    in_stock: bool
    available_qty: int
    is_featured: bool
    #: Media 0..5 con un decimale.
    rating_avg: float = Field(ge=0, le=5, examples=[4.5])
    rating_count: int
    variant_count: int
    created_at: UtcDatetime


class ProductDetailOut(ProductListItemOut):
    description: str | None = None
    #: Specifiche tecniche libere, sempre stringhe (il JSONB può contenere altro).
    attributes: dict[str, str] = Field(default_factory=dict)
    tax_rate_bp: int
    images: list[ProductImageOut] = Field(default_factory=list)
    options: list[ProductOptionOut] = Field(default_factory=list)
    variants: list[VariantOut] = Field(default_factory=list)
    #: Massimo 4 prodotti attivi della stessa categoria, se stesso escluso.
    related: list[ProductListItemOut] = Field(default_factory=list)


# --- ricerca rapida -------------------------------------------------------------------------


class SuggestProductOut(CatalogBase):
    slug: str
    name: str
    image_url: str | None = None
    price_cents: int


class SuggestCategoryOut(CatalogBase):
    slug: str
    name: str


class SuggestResponse(BaseModel):
    """`GET /search/suggest` — massimo 5 prodotti e 3 categorie."""

    products: list[SuggestProductOut] = Field(default_factory=list)
    categories: list[SuggestCategoryOut] = Field(default_factory=list)


# --- recensioni -----------------------------------------------------------------------------


class ReviewOut(CatalogBase):
    id: uuid.UUID
    rating: int = Field(ge=1, le=5)
    title: str | None = None
    body: str
    author_name: str
    created_at: UtcDatetime


class ReviewCreate(BaseModel):
    """Corpo di `POST /products/{slug}/reviews`. L'autore viene dall'utente autenticato."""

    model_config = ConfigDict(str_strip_whitespace=True)

    rating: int = Field(ge=1, le=5, examples=[5])
    title: str | None = Field(default=None, max_length=160)
    body: str = Field(min_length=1, max_length=5000)
