"""Fondamenta dei modelli: enum di dominio, mixin, helper.

Regole (CLAUDE.md):
- il denaro è **int in centesimi** su colonna BIGINT;
- le aliquote sono int in **basis point**;
- i datetime sono **timezone-aware** in UTC;
- gli enum sono `StrEnum` mappati su VARCHAR (non ENUM nativi: le migrazioni Alembic
  con ENUM Postgres sono una fonte inesauribile di dolore).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import BigInteger, DateTime
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_uuid() -> uuid.UUID:
    return uuid.uuid4()


# --- enum di dominio ------------------------------------------------------------------------


class UserRole(StrEnum):
    CUSTOMER = "customer"
    ADMIN = "admin"


class OrderStatus(StrEnum):
    PENDING_PAYMENT = "pending_payment"
    PAYMENT_FAILED = "payment_failed"
    PAID = "paid"
    PROCESSING = "processing"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"
    PARTIALLY_REFUNDED = "partially_refunded"
    REFUNDED = "refunded"


#: Stati che contano come incasso valido nelle statistiche (vedi admin-analytics).
REVENUE_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.PAID,
        OrderStatus.PROCESSING,
        OrderStatus.SHIPPED,
        OrderStatus.DELIVERED,
        OrderStatus.PARTIALLY_REFUNDED,
    }
)

#: Stati terminali: nessuna transizione in uscita.
TERMINAL_STATUSES: frozenset[OrderStatus] = frozenset({OrderStatus.CANCELLED, OrderStatus.REFUNDED})


class PaymentStatus(StrEnum):
    REQUIRES_PAYMENT = "requires_payment"
    REQUIRES_ACTION = "requires_action"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"
    REFUNDED = "refunded"
    PARTIALLY_REFUNDED = "partially_refunded"


class PaymentMethod(StrEnum):
    CARD = "card"
    PAYPAL = "paypal"
    BANK_TRANSFER = "bank_transfer"
    CASH_ON_DELIVERY = "cash_on_delivery"


class RefundStatus(StrEnum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class CartStatus(StrEnum):
    ACTIVE = "active"
    CONVERTED = "converted"
    ABANDONED = "abandoned"


class CouponKind(StrEnum):
    PERCENT = "percent"
    FIXED = "fixed"
    FREE_SHIPPING = "free_shipping"


class ActorType(StrEnum):
    SYSTEM = "system"
    CUSTOMER = "customer"
    ADMIN = "admin"
    WEBHOOK = "webhook"


class ShippingMethod(StrEnum):
    STANDARD = "standard"
    EXPRESS = "express"


# --- mixin ----------------------------------------------------------------------------------


class UUIDPrimaryKey(SQLModel):
    id: uuid.UUID = Field(default_factory=new_uuid, primary_key=True, index=True)


class CreatedAt(SQLModel):
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_type=DateTime(timezone=True),
        nullable=False,
        index=True,
    )


class Timestamps(CreatedAt):
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_type=DateTime(timezone=True),
        nullable=False,
        sa_column_kwargs={"onupdate": utcnow},
    )


# --- helper di campo ------------------------------------------------------------------------


def money(default: int | None = None, *, nullable: bool = False, **kwargs) -> Field:  # type: ignore[valid-type]
    """Campo monetario: sempre BIGINT, sempre in centesimi."""
    if default is None and not nullable:
        return Field(sa_type=BigInteger, nullable=False, **kwargs)
    return Field(default=default, sa_type=BigInteger, nullable=nullable, **kwargs)


def tz_datetime(*, nullable: bool = True, default: datetime | None = None, index: bool = False):
    return Field(default=default, sa_type=DateTime(timezone=True), nullable=nullable, index=index)
