"""Carrello, righe, coupon, riservazioni di stock.

Il carrello è **server-side**: il client conserva solo un token opaco. Le righe
memorizzano `variant_id` e `qty`; il prezzo si rilegge sempre dal catalogo, mai dal client.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, Index, String, UniqueConstraint
from sqlmodel import Field, Relationship

from app.models.base import CartStatus, CouponKind, Timestamps, UUIDPrimaryKey, money, tz_datetime


class Cart(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "carts"
    __table_args__ = (
        UniqueConstraint("token", name="uq_carts_token"),
        Index("ix_carts_user_status", "user_id", "status"),
    )

    token: str = Field(sa_type=String(64), nullable=False, index=True)
    user_id: uuid.UUID | None = Field(default=None, foreign_key="users.id", index=True, ondelete="SET NULL")
    status: CartStatus = Field(default=CartStatus.ACTIVE, sa_type=String(20), nullable=False)
    currency: str = Field(default="EUR", sa_type=String(3), nullable=False)
    coupon_code: str | None = Field(default=None, sa_type=String(40))
    expires_at: datetime | None = tz_datetime(index=True)
    converted_order_id: uuid.UUID | None = Field(default=None)

    items: list["CartItem"] = Relationship(
        back_populates="cart",
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "lazy": "selectin",
            "order_by": "CartItem.created_at",
        },
    )


class CartItem(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "cart_items"
    __table_args__ = (
        UniqueConstraint("cart_id", "variant_id", name="uq_cart_items_variant"),
        CheckConstraint("qty > 0", name="ck_cart_items_qty_positive"),
    )

    cart_id: uuid.UUID = Field(foreign_key="carts.id", nullable=False, index=True, ondelete="CASCADE")
    variant_id: uuid.UUID = Field(foreign_key="variants.id", nullable=False, index=True, ondelete="CASCADE")
    qty: int = Field(nullable=False)

    cart: Cart | None = Relationship(back_populates="items")


class Coupon(UUIDPrimaryKey, Timestamps, table=True):
    """Codice sconto. `value` è in basis point per `percent`, in centesimi per `fixed`."""

    __tablename__ = "coupons"
    __table_args__ = (
        UniqueConstraint("code", name="uq_coupons_code"),
        CheckConstraint("value >= 0", name="ck_coupons_value_non_negative"),
    )

    code: str = Field(sa_type=String(40), nullable=False, index=True, description="Sempre in MAIUSCOLO")
    kind: CouponKind = Field(sa_type=String(20), nullable=False)
    value: int = Field(nullable=False)
    label: str = Field(sa_type=String(140), nullable=False, default="")
    min_subtotal_cents: int = money(default=0)
    max_discount_cents: int | None = money(default=None, nullable=True)
    usage_limit: int | None = Field(default=None)
    used_count: int = Field(default=0, nullable=False)
    per_customer_limit: int | None = Field(default=1)
    starts_at: datetime | None = tz_datetime()
    ends_at: datetime | None = tz_datetime(index=True)
    is_active: bool = Field(default=True, nullable=False)


class StockReservation(UUIDPrimaryKey, Timestamps, table=True):
    """Riservazione temporanea di stock.

    Finché non è `released_at`, la quantità è conteggiata in `variants.stock_reserved`.
    Le riservazioni scadute vengono liberate dal job di pulizia.
    """

    __tablename__ = "stock_reservations"
    __table_args__ = (
        CheckConstraint("qty > 0", name="ck_reservations_qty_positive"),
        Index("ix_reservations_expiry_open", "expires_at", "released_at"),
    )

    variant_id: uuid.UUID = Field(foreign_key="variants.id", nullable=False, index=True, ondelete="CASCADE")
    cart_id: uuid.UUID | None = Field(default=None, foreign_key="carts.id", ondelete="SET NULL")
    order_id: uuid.UUID | None = Field(default=None, foreign_key="orders.id", index=True, ondelete="CASCADE")
    qty: int = Field(nullable=False)
    expires_at: datetime = tz_datetime(nullable=False, index=True)
    released_at: datetime | None = tz_datetime()
