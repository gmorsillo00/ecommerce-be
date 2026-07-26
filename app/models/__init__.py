"""Registro dei modelli.

**Importare questo package è obbligatorio** prima di usare i `Relationship` o
`SQLModel.metadata` (Alembic, test): SQLAlchemy risolve i riferimenti per nome e ha
bisogno che tutte le classi siano già state importate.
"""

from __future__ import annotations

from app.models.base import (
    REVENUE_STATUSES,
    TERMINAL_STATUSES,
    ActorType,
    CartStatus,
    CouponKind,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
    RefundStatus,
    ShippingMethod,
    UserRole,
    new_uuid,
    utcnow,
)
from app.models.cart import Cart, CartItem, Coupon, StockReservation
from app.models.catalog import (
    Category,
    Product,
    ProductImage,
    ProductOption,
    ProductOptionValue,
    Review,
    Variant,
    VariantOptionValue,
)
from app.models.drop import Drop, DropAdmission, DropStockLedger, DropSubscriber
from app.models.order import Order, OrderEvent, OrderItem
from app.models.payment import IdempotencyKey, Payment, Refund, WebhookEvent
from app.models.store import StoreSetting
from app.models.user import Address, User, UserSession

__all__ = [
    "REVENUE_STATUSES",
    "TERMINAL_STATUSES",
    "ActorType",
    "Address",
    "Cart",
    "CartItem",
    "CartStatus",
    "Category",
    "Coupon",
    "CouponKind",
    "Drop",
    "DropAdmission",
    "DropStockLedger",
    "DropSubscriber",
    "IdempotencyKey",
    "Order",
    "OrderEvent",
    "OrderItem",
    "OrderStatus",
    "Payment",
    "PaymentMethod",
    "PaymentStatus",
    "Product",
    "ProductImage",
    "ProductOption",
    "ProductOptionValue",
    "Refund",
    "RefundStatus",
    "Review",
    "ShippingMethod",
    "StockReservation",
    "StoreSetting",
    "User",
    "UserRole",
    "UserSession",
    "Variant",
    "VariantOptionValue",
    "WebhookEvent",
    "new_uuid",
    "utcnow",
]
