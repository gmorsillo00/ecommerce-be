"""Catalogo: categorie, prodotti, immagini, opzioni, varianti, recensioni.

Invariante di dominio: **il prezzo e lo stock vivono sulla variante**, non sul prodotto.
Il prodotto è informazione commerciale; la variante è l'unità vendibile con il suo SKU.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, Index, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Column, Field, Relationship

from app.models.base import Timestamps, UUIDPrimaryKey, money, tz_datetime


class Category(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "categories"
    __table_args__ = (UniqueConstraint("slug", name="uq_categories_slug"),)

    slug: str = Field(sa_type=String(140), nullable=False, index=True)
    name: str = Field(sa_type=String(140), nullable=False)
    description: str | None = Field(default=None, sa_type=Text)
    image_url: str | None = Field(default=None, sa_type=String(500))
    parent_id: uuid.UUID | None = Field(default=None, foreign_key="categories.id", index=True)
    position: int = Field(default=0, nullable=False)
    is_active: bool = Field(default=True, nullable=False)

    products: list["Product"] = Relationship(back_populates="category")


class Product(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "products"
    __table_args__ = (
        UniqueConstraint("slug", name="uq_products_slug"),
        Index("ix_products_active_created", "is_active", "created_at"),
        # Il catalogo permanente filtra sempre `drop_id IS NULL`: indice parziale,
        # così l'elenco vitrina non paga i pezzi in drop.
        Index(
            "ix_products_catalog_permanent",
            "is_active",
            "created_at",
            postgresql_where=text("drop_id IS NULL"),
        ),
        Index("ix_products_drop", "drop_id"),
        Index("ix_products_featured", "is_featured", postgresql_where=text("is_featured")),
        # Ricerca full-text italiana. L'espressione dell'indice deve combaciare
        # esattamente con quella usata nelle query (services/catalog.py).
        Index(
            "ix_products_fts",
            text(
                "to_tsvector('italian'::regconfig, "
                "coalesce(name,'') || ' ' || coalesce(subtitle,'') || ' ' || "
                "coalesce(brand,'') || ' ' || coalesce(description,''))"
            ),
            postgresql_using="gin",
        ),
        Index("ix_products_name_trgm", text("lower(name) gin_trgm_ops"), postgresql_using="gin"),
    )

    slug: str = Field(sa_type=String(180), nullable=False, index=True)
    name: str = Field(sa_type=String(200), nullable=False)
    subtitle: str | None = Field(default=None, sa_type=String(300))
    description: str | None = Field(default=None, sa_type=Text)
    brand: str | None = Field(default=None, sa_type=String(120), index=True)
    category_id: uuid.UUID | None = Field(default=None, foreign_key="categories.id", index=True)
    #: `NULL` ⇒ catalogo permanente, sempre acquistabile.
    #: Valorizzato ⇒ pezzo di quel drop: acquistabile solo nella finestra del drop.
    #: Alla chiusura resta in archivio; un'azione di amministrazione lo azzera per
    #: promuoverlo al catalogo permanente.
    drop_id: uuid.UUID | None = Field(
        default=None, foreign_key="drops.id", index=True, ondelete="SET NULL"
    )
    #: Aliquota IVA in basis point (2200 = 22%).
    tax_rate_bp: int = Field(default=2200, nullable=False)
    #: Specifiche tecniche libere, mostrate nella scheda prodotto.
    attributes: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False, server_default=text("'{}'::jsonb")))
    is_active: bool = Field(default=True, nullable=False)
    is_featured: bool = Field(default=False, nullable=False)
    rating_sum: int = Field(default=0, nullable=False)
    rating_count: int = Field(default=0, nullable=False)
    published_at: datetime | None = tz_datetime()

    category: Category | None = Relationship(back_populates="products")
    images: list["ProductImage"] = Relationship(
        back_populates="product",
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "lazy": "selectin",
            "order_by": "ProductImage.position",
        },
    )
    options: list["ProductOption"] = Relationship(
        back_populates="product",
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "lazy": "selectin",
            "order_by": "ProductOption.position",
        },
    )
    variants: list["Variant"] = Relationship(
        back_populates="product",
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "lazy": "selectin",
            "order_by": "Variant.position",
        },
    )

    @property
    def rating_avg(self) -> float:
        """Media 0..5 con un decimale; 0 se non ci sono recensioni."""
        if self.rating_count <= 0:
            return 0.0
        return round(self.rating_sum / self.rating_count, 1)

    @property
    def primary_image_url(self) -> str | None:
        for img in self.images:
            if img.is_primary:
                return img.url
        return self.images[0].url if self.images else None


class ProductImage(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "product_images"
    __table_args__ = (Index("ix_product_images_product_pos", "product_id", "position"),)

    product_id: uuid.UUID = Field(foreign_key="products.id", nullable=False, ondelete="CASCADE")
    url: str = Field(sa_type=String(500), nullable=False)
    alt: str | None = Field(default=None, sa_type=String(250))
    position: int = Field(default=0, nullable=False)
    is_primary: bool = Field(default=False, nullable=False)

    product: Product | None = Relationship(back_populates="images")


class ProductOption(UUIDPrimaryKey, Timestamps, table=True):
    """Asse di variazione, es. «Taglia» o «Colore»."""

    __tablename__ = "product_options"
    __table_args__ = (UniqueConstraint("product_id", "name", name="uq_product_options_name"),)

    product_id: uuid.UUID = Field(foreign_key="products.id", nullable=False, ondelete="CASCADE")
    name: str = Field(sa_type=String(80), nullable=False)
    position: int = Field(default=0, nullable=False)

    product: Product | None = Relationship(back_populates="options")
    values: list["ProductOptionValue"] = Relationship(
        back_populates="option",
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "lazy": "selectin",
            "order_by": "ProductOptionValue.position",
        },
    )


class ProductOptionValue(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "product_option_values"
    __table_args__ = (UniqueConstraint("option_id", "value", name="uq_option_values_value"),)

    option_id: uuid.UUID = Field(foreign_key="product_options.id", nullable=False, ondelete="CASCADE")
    value: str = Field(sa_type=String(80), nullable=False)
    position: int = Field(default=0, nullable=False)
    #: Solo per opzioni di tipo colore: usato dalla UI per lo swatch.
    hex_color: str | None = Field(default=None, sa_type=String(9))

    option: ProductOption | None = Relationship(back_populates="values")


class Variant(UUIDPrimaryKey, Timestamps, table=True):
    """Unità vendibile. `available = stock_on_hand - stock_reserved`."""

    __tablename__ = "variants"
    __table_args__ = (
        UniqueConstraint("sku", name="uq_variants_sku"),
        CheckConstraint("price_cents >= 0", name="ck_variants_price_non_negative"),
        CheckConstraint("stock_on_hand >= 0", name="ck_variants_stock_non_negative"),
        CheckConstraint("stock_reserved >= 0", name="ck_variants_reserved_non_negative"),
        CheckConstraint("stock_reserved <= stock_on_hand", name="ck_variants_reserved_le_stock"),
        Index("ix_variants_product_active", "product_id", "is_active"),
    )

    product_id: uuid.UUID = Field(foreign_key="products.id", nullable=False, ondelete="CASCADE")
    sku: str = Field(sa_type=String(64), nullable=False, index=True)
    #: Etichetta leggibile composta dalle opzioni, es. «M / Nero».
    name: str = Field(sa_type=String(160), nullable=False, default="")
    price_cents: int = money()
    compare_at_cents: int | None = money(default=None, nullable=True)
    cost_cents: int | None = money(default=None, nullable=True)
    barcode: str | None = Field(default=None, sa_type=String(64))
    weight_grams: int | None = Field(default=None)
    stock_on_hand: int = Field(default=0, nullable=False)
    stock_reserved: int = Field(default=0, nullable=False)
    low_stock_threshold: int = Field(default=5, nullable=False)
    image_url: str | None = Field(default=None, sa_type=String(500))
    is_active: bool = Field(default=True, nullable=False)
    position: int = Field(default=0, nullable=False)

    product: Product | None = Relationship(back_populates="variants")
    option_values: list["VariantOptionValue"] = Relationship(
        back_populates="variant",
        sa_relationship_kwargs={"cascade": "all, delete-orphan", "lazy": "selectin"},
    )

    @property
    def available_qty(self) -> int:
        return max(0, self.stock_on_hand - self.stock_reserved)

    @property
    def in_stock(self) -> bool:
        return self.is_active and self.available_qty > 0

    @property
    def is_low_stock(self) -> bool:
        return 0 < self.available_qty <= self.low_stock_threshold


class VariantOptionValue(UUIDPrimaryKey, table=True):
    """Associazione variante ↔ valore di opzione (una riga per asse)."""

    __tablename__ = "variant_option_values"
    __table_args__ = (
        UniqueConstraint("variant_id", "option_value_id", name="uq_variant_option_value"),
    )

    variant_id: uuid.UUID = Field(foreign_key="variants.id", nullable=False, ondelete="CASCADE")
    option_value_id: uuid.UUID = Field(
        foreign_key="product_option_values.id", nullable=False, ondelete="CASCADE"
    )

    variant: Variant | None = Relationship(back_populates="option_values")


class Review(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "reviews"
    __table_args__ = (
        UniqueConstraint("product_id", "user_id", name="uq_reviews_product_user"),
        CheckConstraint("rating BETWEEN 1 AND 5", name="ck_reviews_rating_range"),
        Index("ix_reviews_product_approved", "product_id", "is_approved"),
    )

    product_id: uuid.UUID = Field(foreign_key="products.id", nullable=False, ondelete="CASCADE")
    user_id: uuid.UUID | None = Field(default=None, foreign_key="users.id", ondelete="SET NULL")
    author_name: str = Field(sa_type=String(120), nullable=False)
    rating: int = Field(nullable=False)
    title: str | None = Field(default=None, sa_type=String(160))
    body: str = Field(sa_type=Text, nullable=False)
    is_approved: bool = Field(default=True, nullable=False)
