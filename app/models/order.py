"""Ordini, righe d'ordine, eventi di stato.

Invariante: la riga d'ordine **congela** i dati del prodotto (nome, SKU, prezzo, aliquota).
Modificare il catalogo non deve mai alterare un ordine già emesso.
`order_events` è append-only: nessun UPDATE, nessun DELETE.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, Index, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Column, Field, Relationship

from app.models.base import (
    ActorType,
    CreatedAt,
    OrderStatus,
    ShippingMethod,
    Timestamps,
    UUIDPrimaryKey,
    money,
    tz_datetime,
)


class Order(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("number", name="uq_orders_number"),
        CheckConstraint("total_cents >= 0", name="ck_orders_total_non_negative"),
        CheckConstraint("discount_cents >= 0", name="ck_orders_discount_non_negative"),
        CheckConstraint(
            "refunded_total_cents >= 0 AND refunded_total_cents <= total_cents",
            name="ck_orders_refund_within_total",
        ),
        Index("ix_orders_status_created", "status", "created_at"),
        Index("ix_orders_user_created", "user_id", "created_at"),
        Index("ix_orders_email", "email"),
        Index("ix_orders_paid_at", "paid_at"),
    )

    #: Numero leggibile, es. ORD-2026-000123. Generato da sequenza Postgres.
    number: str = Field(sa_type=String(24), nullable=False, index=True)
    user_id: uuid.UUID | None = Field(default=None, foreign_key="users.id", index=True, ondelete="SET NULL")
    email: str = Field(sa_type=String(255), nullable=False)
    status: OrderStatus = Field(default=OrderStatus.PENDING_PAYMENT, sa_type=String(24), nullable=False)
    currency: str = Field(default="EUR", sa_type=String(3), nullable=False)

    # --- totali (interi in centesimi, IVA inclusa nei prezzi) ---
    subtotal_cents: int = money(default=0)
    discount_cents: int = money(default=0)
    shipping_cents: int = money(default=0)
    tax_cents: int = money(default=0, description="IVA scorporata, informativa")
    total_cents: int = money(default=0)
    refunded_total_cents: int = money(default=0)

    coupon_code: str | None = Field(default=None, sa_type=String(40))
    shipping_method: ShippingMethod = Field(
        default=ShippingMethod.STANDARD, sa_type=String(20), nullable=False
    )
    carrier: str | None = Field(default=None, sa_type=String(60))
    tracking_number: str | None = Field(default=None, sa_type=String(120))

    #: Snapshot congelati (JSONB): l'indirizzo dell'ordine non cambia se l'utente modifica il suo.
    shipping_address: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    )
    billing_address: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    )

    customer_note: str | None = Field(default=None, sa_type=Text)
    internal_note: str | None = Field(default=None, sa_type=Text, description="Solo admin")

    placed_at: datetime | None = tz_datetime(index=True)
    paid_at: datetime | None = tz_datetime()
    shipped_at: datetime | None = tz_datetime()
    delivered_at: datetime | None = tz_datetime()
    cancelled_at: datetime | None = tz_datetime()

    items: list["OrderItem"] = Relationship(
        back_populates="order",
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "lazy": "selectin",
            "order_by": "OrderItem.created_at",
        },
    )
    events: list["OrderEvent"] = Relationship(
        back_populates="order",
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "lazy": "selectin",
            "order_by": "OrderEvent.created_at",
        },
    )

    @property
    def item_count(self) -> int:
        return sum(item.qty for item in self.items)

    @property
    def can_cancel(self) -> bool:
        return self.status in {
            OrderStatus.PENDING_PAYMENT,
            OrderStatus.PAYMENT_FAILED,
            OrderStatus.PAID,
        }

    @property
    def refundable_cents(self) -> int:
        return max(0, self.total_cents - self.refunded_total_cents)


class OrderItem(UUIDPrimaryKey, Timestamps, table=True):
    """Riga d'ordine con i dati **congelati** al momento dell'acquisto."""

    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("qty > 0", name="ck_order_items_qty_positive"),
        CheckConstraint("unit_price_cents >= 0", name="ck_order_items_price_non_negative"),
        Index("ix_order_items_order", "order_id"),
        Index("ix_order_items_product", "product_id"),
    )

    order_id: uuid.UUID = Field(foreign_key="orders.id", nullable=False, ondelete="CASCADE")
    #: Riferimenti debolissimi: il catalogo può cambiare o sparire, l'ordine resta.
    variant_id: uuid.UUID | None = Field(default=None, foreign_key="variants.id", ondelete="SET NULL")
    product_id: uuid.UUID | None = Field(default=None, foreign_key="products.id", ondelete="SET NULL")

    product_slug: str | None = Field(default=None, sa_type=String(180))
    product_name: str = Field(sa_type=String(200), nullable=False)
    variant_name: str = Field(sa_type=String(160), nullable=False, default="")
    sku: str = Field(sa_type=String(64), nullable=False)
    image_url: str | None = Field(default=None, sa_type=String(500))

    unit_price_cents: int = money()
    qty: int = Field(nullable=False)
    tax_rate_bp: int = Field(default=2200, nullable=False)
    line_discount_cents: int = money(default=0)
    line_tax_cents: int = money(default=0)
    line_total_cents: int = money(default=0)

    order: Order | None = Relationship(back_populates="items")


class OrderEvent(UUIDPrimaryKey, CreatedAt, table=True):
    """Audit append-only delle transizioni di stato."""

    __tablename__ = "order_events"
    __table_args__ = (Index("ix_order_events_order_created", "order_id", "created_at"),)

    order_id: uuid.UUID = Field(foreign_key="orders.id", nullable=False, ondelete="CASCADE")
    from_status: OrderStatus | None = Field(default=None, sa_type=String(24))
    to_status: OrderStatus = Field(sa_type=String(24), nullable=False)
    actor_type: ActorType = Field(default=ActorType.SYSTEM, sa_type=String(20), nullable=False)
    actor_id: uuid.UUID | None = Field(default=None)
    message: str | None = Field(default=None, sa_type=String(500))
    meta: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    )

    order: Order | None = Relationship(back_populates="events")
