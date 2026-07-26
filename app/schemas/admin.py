"""DTO della sezione admin — API_CONTRACT § 8.

Nomi dei campi e forma delle risposte sono **contratto**: il client Angular consuma
questi stessi nomi senza conversione.

Due note sulle scelte fatte qui:

- `period.from` / `period.to` sono parole chiave Python: i campi si chiamano
  `date_from` / `date_to` con alias JSON `from` / `to` (FastAPI serializza per alias).
- gli importi sono interi in centesimi; le percentuali sono `float` con **una**
  cifra decimale e valgono `null` quando il periodo di confronto è a zero
  (mai `+inf`, mai `0` finto).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from app.models.base import OrderStatus, PaymentStatus
from app.schemas.auth import UserPublic, iso_utc
from app.schemas.common import AddressOut

#: Granularità della serie temporale degli incassi.
Granularity = Literal["hour", "day", "month"]

#: Ordinamenti ammessi sull'elenco ordini admin.
AdminOrderSort = Literal["newest", "oldest", "total_desc", "total_asc"]

#: Criterio dei «top prodotti».
TopProductsBy = Literal["revenue", "qty"]


class AdminBase(BaseModel):
    """Base dei DTO admin: costruibili da ORM o da dict, alias popolabili per nome."""

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


# --- periodo --------------------------------------------------------------------------------


class PeriodOut(AdminBase):
    """Periodo **effettivamente** usato: inclusivo a sinistra, esclusivo a destra,
    interpretato in `Europe/Rome`. Restituito da ogni endpoint di statistica così la UI
    non deve indovinare cosa ha calcolato il server."""

    date_from: date = Field(alias="from", examples=["2026-06-25"])
    date_to: date = Field(alias="to", examples=["2026-07-25"])
    granularity: Granularity = "day"


# --- statistiche ----------------------------------------------------------------------------


class OverviewOut(AdminBase):
    """`GET /admin/stats/overview`. Definizioni in `app/services/analytics.py`."""

    period: PeriodOut
    currency: str = "EUR"

    gross_revenue_cents: int
    gross_revenue_delta_pct: float | None = None
    net_revenue_cents: int
    orders_count: int
    orders_count_delta_pct: float | None = None
    aov_cents: int
    aov_delta_pct: float | None = None
    items_sold: int
    items_sold_delta_pct: float | None = None

    pending_orders: int
    to_ship_orders: int
    refunds_cents: int
    new_customers: int
    returning_customers: int
    conversion_rate_pct: float
    low_stock_count: int


class SeriesPointOut(AdminBase):
    """Un punto della serie. `bucket` è l'inizio dell'intervallo in ora locale:
    `2026-07-01` (day), `2026-07-01T14:00` (hour), `2026-07` (month)."""

    bucket: str
    revenue_cents: int
    orders_count: int


class SeriesOut(AdminBase):
    """`GET /admin/stats/revenue-series` — nessun buco: i bucket vuoti valgono `0`."""

    granularity: Granularity
    points: list[SeriesPointOut] = Field(default_factory=list)
    period: PeriodOut
    currency: str = "EUR"


class TopProductOut(AdminBase):
    product_id: uuid.UUID | None = None
    slug: str | None = None
    name: str
    image_url: str | None = None
    qty: int
    revenue_cents: int


class TopProductsResponse(AdminBase):
    items: list[TopProductOut] = Field(default_factory=list)
    period: PeriodOut
    currency: str = "EUR"


class StatusBucketOut(AdminBase):
    status: OrderStatus
    count: int
    total_cents: int


class OrderStatusResponse(AdminBase):
    """Distribuzione per stato: **tutti** gli stati, anche quelli a zero."""

    items: list[StatusBucketOut] = Field(default_factory=list)
    period: PeriodOut
    currency: str = "EUR"


class TopCustomerOut(AdminBase):
    #: `null` per gli ordini da ospite (nessun account collegato).
    user_id: uuid.UUID | None = None
    full_name: str
    email: str
    orders_count: int
    total_spent_cents: int


class CustomersStatsOut(AdminBase):
    new_customers: int
    returning_customers: int
    avg_ltv_cents: int
    top: list[TopCustomerOut] = Field(default_factory=list)
    period: PeriodOut
    currency: str = "EUR"


# --- ordini ---------------------------------------------------------------------------------


class AdminOrderListItemOut(AdminBase):
    number: str
    status: OrderStatus
    customer_name: str
    customer_email: str
    item_count: int
    total_cents: int
    currency: str = "EUR"
    payment_status: PaymentStatus | None = None
    placed_at: datetime

    @field_serializer("placed_at")
    def _ser_placed_at(self, value: datetime) -> str | None:
        return iso_utc(value)


class AdminOrderItemOut(AdminBase):
    id: str
    product_slug: str | None = None
    product_name: str
    variant_name: str = ""
    sku: str
    image_url: str | None = None
    unit_price_cents: int
    qty: int
    tax_rate_bp: int
    line_total_cents: int


class AdminOrderEventOut(AdminBase):
    from_status: str | None = None
    to_status: str
    actor_type: str
    message: str | None = None
    #: Già ISO-8601 UTC con `Z` (viene da `orders.order_detail_payload`).
    created_at: str


class AdminOrderPaymentOut(AdminBase):
    status: str
    method: str | None = None
    card_brand: str | None = None
    card_last4: str | None = None


class AdminOrderDetailOut(AdminBase):
    """`OrderDetail` (API_CONTRACT § 6) + `internal_note` e `customer`.

    Costruito da `app.services.orders.order_detail_payload`, che restituisce già le date
    come stringhe ISO-8601 UTC: qui restano stringhe, senza riconversioni.
    Gli indirizzi sono gli **snapshot** JSONB congelati sull'ordine, quindi dizionari
    liberi (non hanno `id`, non sono `Address`).
    """

    number: str
    status: OrderStatus
    currency: str = "EUR"
    email: str
    subtotal_cents: int
    discount_cents: int
    shipping_cents: int
    tax_cents: int
    total_cents: int
    refunded_total_cents: int
    coupon_code: str | None = None
    shipping_method: str
    tracking_number: str | None = None
    carrier: str | None = None
    shipping_address: dict[str, Any] = Field(default_factory=dict)
    billing_address: dict[str, Any] = Field(default_factory=dict)
    customer_note: str | None = None
    items: list[AdminOrderItemOut] = Field(default_factory=list)
    payment: AdminOrderPaymentOut | None = None
    events: list[AdminOrderEventOut] = Field(default_factory=list)
    placed_at: str | None = None
    paid_at: str | None = None
    shipped_at: str | None = None
    delivered_at: str | None = None
    cancelled_at: str | None = None
    can_cancel: bool = False

    internal_note: str | None = None
    customer: UserPublic | None = None


class OrderTransitionRequest(BaseModel):
    """Corpo di `POST /admin/orders/{number}/transition`.

    `tracking_number` e `carrier` sono obbligatori per `shipped` (422 `TRACKING_REQUIRED`,
    lo verifica `orders.transition`, non questo DTO: la regola è di dominio).
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    to_status: OrderStatus
    tracking_number: str | None = Field(default=None, max_length=120)
    carrier: str | None = Field(default=None, max_length=60)
    message: str | None = Field(default=None, max_length=500)


class OrderRefundRequest(BaseModel):
    """Corpo di `POST /admin/orders/{number}/refund`. `amount_cents` omesso ⇒ totale."""

    model_config = ConfigDict(str_strip_whitespace=True)

    amount_cents: int | None = Field(default=None, gt=0, description="Omesso ⇒ rimborso totale")
    reason: str = Field(min_length=1, max_length=300)


# --- catalogo -------------------------------------------------------------------------------


class AdminProductListItemOut(AdminBase):
    id: uuid.UUID
    slug: str
    name: str
    category_name: str | None = None
    image_url: str | None = None
    #: Prezzo minimo tra le varianti attive (0 se il prodotto non ne ha).
    price_cents: int
    variant_count: int
    #: Somma di `stock_on_hand` di tutte le varianti (giacenza fisica, riservazioni incluse).
    total_stock: int
    is_active: bool
    updated_at: datetime

    @field_serializer("updated_at")
    def _ser_updated_at(self, value: datetime) -> str | None:
        return iso_utc(value)


class AdminVariantInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    sku: str = Field(min_length=1, max_length=64)
    name: str = Field(default="", max_length=160)
    price_cents: int = Field(ge=0)
    compare_at_cents: int | None = Field(default=None, ge=0)
    cost_cents: int | None = Field(default=None, ge=0)
    stock_on_hand: int = Field(default=0, ge=0)
    low_stock_threshold: int = Field(default=5, ge=0)
    barcode: str | None = Field(default=None, max_length=64)
    weight_grams: int | None = Field(default=None, ge=0)
    image_url: str | None = Field(default=None, max_length=500)
    is_active: bool = True
    position: int = 0


class AdminProductImageInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    url: str = Field(min_length=1, max_length=500)
    alt: str | None = Field(default=None, max_length=250)
    position: int = 0
    is_primary: bool = False


class AdminProductCreate(BaseModel):
    """Corpo di `POST /admin/products`. `slug` è derivato dal nome se omesso."""

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=200)
    slug: str | None = Field(default=None, min_length=1, max_length=180)
    subtitle: str | None = Field(default=None, max_length=300)
    description: str | None = None
    brand: str | None = Field(default=None, max_length=120)
    category_id: uuid.UUID | None = None
    tax_rate_bp: int = Field(default=2200, ge=0, le=10_000)
    is_active: bool = True
    is_featured: bool = False
    attributes: dict[str, str] = Field(default_factory=dict)
    images: list[AdminProductImageInput] = Field(default_factory=list)
    variants: list[AdminVariantInput] = Field(default_factory=list)

    @field_validator("slug")
    @classmethod
    def _clean_slug(cls, value: str | None) -> str | None:
        return value.strip().lower() if value else None


class AdminProductUpdate(BaseModel):
    """`PATCH /admin/products/{id}`: si aggiorna solo ciò che arriva."""

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=200)
    slug: str | None = Field(default=None, min_length=1, max_length=180)
    subtitle: str | None = Field(default=None, max_length=300)
    description: str | None = None
    brand: str | None = Field(default=None, max_length=120)
    category_id: uuid.UUID | None = None
    tax_rate_bp: int | None = Field(default=None, ge=0, le=10_000)
    is_active: bool | None = None
    is_featured: bool | None = None
    attributes: dict[str, str] | None = None

    @field_validator("slug")
    @classmethod
    def _clean_slug(cls, value: str | None) -> str | None:
        return value.strip().lower() if value else None


class VariantStockUpdate(BaseModel):
    """`PATCH /admin/variants/{id}/stock`: rettifica della giacenza fisica."""

    stock_on_hand: int = Field(ge=0)


class LowStockItemOut(AdminBase):
    variant_id: uuid.UUID
    sku: str
    product_name: str
    variant_name: str = ""
    available_qty: int
    low_stock_threshold: int


class LowStockResponse(AdminBase):
    items: list[LowStockItemOut] = Field(default_factory=list)


# --- clienti --------------------------------------------------------------------------------


class AdminCustomerListItemOut(AdminBase):
    id: uuid.UUID
    full_name: str
    email: str
    orders_count: int
    total_spent_cents: int
    created_at: datetime
    last_order_at: datetime | None = None

    @field_serializer("created_at", "last_order_at")
    def _ser_dates(self, value: datetime | None) -> str | None:
        return iso_utc(value)


class AdminOrderSummaryOut(AdminBase):
    """`OrderListItem` (API_CONTRACT § 6), usato negli ordini recenti del cliente."""

    number: str
    status: OrderStatus
    total_cents: int
    currency: str = "EUR"
    item_count: int
    placed_at: datetime
    first_item_image_url: str | None = None
    first_item_name: str = ""

    @field_serializer("placed_at")
    def _ser_placed_at(self, value: datetime) -> str | None:
        return iso_utc(value)


class AdminCustomerDetailOut(AdminBase):
    user: UserPublic
    orders_count: int
    total_spent_cents: int
    addresses: list[AddressOut] = Field(default_factory=list)
    recent_orders: list[AdminOrderSummaryOut] = Field(default_factory=list)


__all__ = [
    "AdminCustomerDetailOut",
    "AdminCustomerListItemOut",
    "AdminOrderDetailOut",
    "AdminOrderEventOut",
    "AdminOrderItemOut",
    "AdminOrderListItemOut",
    "AdminOrderPaymentOut",
    "AdminOrderSort",
    "AdminOrderSummaryOut",
    "AdminProductCreate",
    "AdminProductImageInput",
    "AdminProductListItemOut",
    "AdminProductUpdate",
    "AdminVariantInput",
    "CustomersStatsOut",
    "Granularity",
    "LowStockItemOut",
    "LowStockResponse",
    "OrderRefundRequest",
    "OrderStatusResponse",
    "OrderTransitionRequest",
    "OverviewOut",
    "PeriodOut",
    "SeriesOut",
    "SeriesPointOut",
    "StatusBucketOut",
    "TopCustomerOut",
    "TopProductOut",
    "TopProductsBy",
    "TopProductsResponse",
    "VariantStockUpdate",
]
