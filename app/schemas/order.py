"""DTO di checkout e ordini del cliente (API_CONTRACT § 5 e § 6).

I nomi dei campi sono **contratto**: il frontend Angular li consuma senza conversioni.
Importi interi in centesimi, aliquote in basis point, date ISO-8601 UTC con `Z`.

Due scelte da conoscere:

1. gli indirizzi in uscita (`OrderAddressOut`) sono **snapshot congelati** letti da JSONB,
   quindi hanno tutti i campi con un default: un ordine storico con lo snapshot incompleto
   deve restare leggibile, non far esplodere un 500 su `GET /orders/{number}`;
2. l'input degli indirizzi passa invece da `AddressInput` (`app/schemas/common.py`), che
   valida davvero: la validazione sta sul confine d'ingresso, non sulla lettura dello storico.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models import ActorType, OrderStatus, ShippingMethod
from app.schemas.auth import Email
from app.schemas.common import AddressInput, CartTotalsOut
from app.schemas.payment import PaymentIntentOut, PaymentSummaryOut

#: Lunghezza massima della nota del cliente (il campo a DB è `text`, il limite è di buon senso).
MAX_CUSTOMER_NOTE = 1000


# --- indirizzi ------------------------------------------------------------------------------


class OrderAddressOut(BaseModel):
    """`Address` di API_CONTRACT § 7 letto dallo snapshot congelato sull'ordine.

    `id`, `is_default_*` e `created_at` esistono per compatibilità con il tipo `Address`
    del contratto: sullo snapshot d'ordine non hanno un valore vero (l'indirizzo del
    profilo può essere stato modificato o cancellato dopo l'acquisto) e restano ai default.
    """

    model_config = ConfigDict(from_attributes=True)

    first_name: str = ""
    last_name: str = ""
    company: str | None = None
    line1: str = ""
    line2: str | None = None
    city: str = ""
    province: str = ""
    postal_code: str = ""
    country_code: str = "IT"
    phone: str | None = None

    id: str | None = None
    is_default_shipping: bool = False
    is_default_billing: bool = False
    created_at: str | None = None


# --- ordine ---------------------------------------------------------------------------------


class OrderItemOut(BaseModel):
    """Riga d'ordine: dati **congelati** al momento del checkout."""

    model_config = ConfigDict(from_attributes=True)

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


class OrderEventOut(BaseModel):
    """Riga di audit della macchina a stati (append-only, ordine cronologico)."""

    model_config = ConfigDict(from_attributes=True)

    from_status: OrderStatus | None = None
    to_status: OrderStatus
    actor_type: ActorType
    message: str | None = None
    created_at: str


class OrderDetailOut(BaseModel):
    """`OrderDetail` di API_CONTRACT § 6."""

    model_config = ConfigDict(from_attributes=True)

    number: str
    status: OrderStatus
    currency: str = "EUR"
    email: str

    subtotal_cents: int
    discount_cents: int
    shipping_cents: int
    tax_cents: int
    total_cents: int
    refunded_total_cents: int = 0

    coupon_code: str | None = None
    shipping_method: ShippingMethod = ShippingMethod.STANDARD
    tracking_number: str | None = None
    carrier: str | None = None

    shipping_address: OrderAddressOut = Field(default_factory=OrderAddressOut)
    #: `billing_address: null` in ingresso ⇒ qui è già uguale alla spedizione.
    billing_address: OrderAddressOut = Field(default_factory=OrderAddressOut)

    customer_note: str | None = None
    items: list[OrderItemOut] = Field(default_factory=list)
    payment: PaymentSummaryOut | None = None
    events: list[OrderEventOut] = Field(default_factory=list)

    placed_at: str | None = None
    paid_at: str | None = None
    shipped_at: str | None = None
    delivered_at: str | None = None
    cancelled_at: str | None = None

    #: Calcolato dalla macchina a stati (`Order.can_cancel`), non dal frontend.
    can_cancel: bool = False


class OrderListItemOut(BaseModel):
    """`OrderListItem` di API_CONTRACT § 6: quel che serve alla lista «I miei ordini»."""

    model_config = ConfigDict(from_attributes=True)

    number: str
    status: OrderStatus
    total_cents: int
    currency: str = "EUR"
    item_count: int
    placed_at: str | None = None
    first_item_image_url: str | None = None
    first_item_name: str = ""


# --- checkout: ingresso ---------------------------------------------------------------------


class CheckoutQuoteIn(BaseModel):
    """Corpo di `POST /checkout/quote`.

    `shipping_address` è ammesso nullo (il contratto lo elenca senza `?`, ma il preventivo
    è di sola lettura e la UI lo chiede mentre l'indirizzo è ancora incompleto): oggi non
    influenza i totali, perché la spedizione è a tariffa unica e l'IVA è quella del prodotto.
    """

    shipping_address: AddressInput | None = None
    shipping_method: ShippingMethod = ShippingMethod.STANDARD


class CheckoutIn(BaseModel):
    """Corpo di `POST /checkout` (header `Idempotency-Key` obbligatorio).

    `email` può mancare **solo** se la richiesta è autenticata: in quel caso si usa quella
    dell'utente. `billing_address: null` ⇒ uguale alla spedizione.

    L'email passa dal tipo `Email` di `app/schemas/auth.py` (non da `EmailStr`): quello
    accetta i TLD riservati come `.test`, che è ciò che usa tutta la configurazione di
    sviluppo. Con `EmailStr` un utente registrato con `@alba.test` non potrebbe pagare.
    """

    email: Email | None = None
    shipping_address: AddressInput
    billing_address: AddressInput | None = None
    shipping_method: ShippingMethod = ShippingMethod.STANDARD
    customer_note: Annotated[str | None, Field(default=None, max_length=MAX_CUSTOMER_NOTE)] = None
    create_account: bool = False

    @field_validator("email", mode="before")
    @classmethod
    def _normalize_email(cls, value: Any) -> Any:
        """Le email si confrontano in minuscolo, e `""` equivale ad «assente»."""
        if isinstance(value, str):
            cleaned = value.strip().lower()
            return cleaned or None
        return value


# --- checkout: uscita -----------------------------------------------------------------------


class ShippingOptionOut(BaseModel):
    """Opzione di spedizione con il prezzo **effettivo** per questo carrello.

    «Effettivo» significa che soglia di gratuità e coupon `free_shipping` sono già
    applicati: se `price_cents` è 0 il cliente non paga la spedizione scegliendo quel metodo.
    """

    model_config = ConfigDict(from_attributes=True)

    code: ShippingMethod
    label: str
    price_cents: int
    eta_days: int


class CheckoutQuoteOut(BaseModel):
    """Risposta di `POST /checkout/quote`."""

    totals: CartTotalsOut
    shipping_options: list[ShippingOptionOut] = Field(default_factory=list)


class CheckoutOut(BaseModel):
    """Risposta di `POST /checkout` (201)."""

    order: OrderDetailOut
    payment: PaymentIntentOut


__all__ = [
    "MAX_CUSTOMER_NOTE",
    "CheckoutIn",
    "CheckoutOut",
    "CheckoutQuoteIn",
    "CheckoutQuoteOut",
    "OrderAddressOut",
    "OrderDetailOut",
    "OrderEventOut",
    "OrderItemOut",
    "OrderListItemOut",
    "ShippingOptionOut",
]
