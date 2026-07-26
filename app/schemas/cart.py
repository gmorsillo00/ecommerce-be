"""DTO del carrello (API_CONTRACT § 4).

I nomi dei campi sono contratto: il frontend Angular li consuma senza conversioni.
Gli importi sono interi in centesimi, le date ISO-8601 UTC con `Z`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, field_serializer

from app.schemas.common import CartTotalsOut

#: Limiti di quantità per riga (API_CONTRACT § 4).
MAX_QTY = 99


def iso_z(value: datetime) -> str:
    """ISO-8601 UTC con `Z`, come richiesto dal contratto."""
    if value.tzinfo is None:
        return value.isoformat() + "Z"
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class CartItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    variant_id: uuid.UUID
    product_id: uuid.UUID
    product_slug: str
    product_name: str
    variant_name: str
    sku: str
    image_url: str | None = None
    unit_price_cents: int
    qty: int
    line_total_cents: int
    #: Disponibilità attuale della variante: la UI avvisa se scende sotto `qty`.
    available_qty: int
    tax_rate_bp: int


class CartCouponOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    kind: str
    label: str


class CartOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    token: str
    currency: str = "EUR"
    items: list[CartItemOut] = Field(default_factory=list)
    coupon: CartCouponOut | None = None
    totals: CartTotalsOut
    #: Somma delle quantità, per il badge nell'header.
    item_count: int = 0
    updated_at: datetime

    @field_serializer("updated_at")
    def _serialize_updated_at(self, value: datetime) -> str:
        return iso_z(value)


# --- input ----------------------------------------------------------------------------------


class CartItemAddIn(BaseModel):
    variant_id: uuid.UUID
    qty: int = Field(default=1, ge=1, le=MAX_QTY)


class CartItemUpdateIn(BaseModel):
    #: `0` rimuove la riga (API_CONTRACT § 4).
    qty: int = Field(ge=0, le=MAX_QTY)


class CouponApplyIn(BaseModel):
    code: str = Field(min_length=1, max_length=40)
