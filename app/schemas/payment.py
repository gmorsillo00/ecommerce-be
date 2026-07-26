"""DTO dei pagamenti (API_CONTRACT § 5).

Nota di sicurezza: `PaymentConfirmIn` è l'unico posto in cui transitano i dati di carta.
Non viene mai persistito né loggato: il servizio lo converte in `CardInput` e conserva
solo brand e ultimi 4.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models import PaymentStatus

# --- ingresso -------------------------------------------------------------------------------


class PaymentConfirmIn(BaseModel):
    """Corpo di `POST /payments/{payment_id}/confirm`."""

    card_number: Annotated[str, Field(min_length=12, max_length=25, examples=["4242424242424242"])]
    exp_month: Annotated[int, Field(ge=1, le=12, examples=[12])]
    exp_year: Annotated[int, Field(ge=2000, le=2100, examples=[2030])]
    cvc: Annotated[str, Field(min_length=3, max_length=4, examples=["123"])]
    holder_name: str | None = Field(default=None, max_length=120, examples=["Mario Rossi"])

    @field_validator("card_number", "cvc", mode="before")
    @classmethod
    def _digits(cls, value: Any) -> Any:
        """Il cliente può inviare spazi o trattini: si normalizza qui."""
        if isinstance(value, str):
            return "".join(ch for ch in value if ch.isdigit())
        return value

    @field_validator("exp_year", mode="before")
    @classmethod
    def _four_digit_year(cls, value: Any) -> Any:
        if isinstance(value, int) and 0 <= value <= 99:
            return 2000 + value
        return value

    def masked(self) -> str:
        """Rappresentazione sicura per log e messaggi."""
        return f"****{self.card_number[-4:]}" if len(self.card_number) >= 4 else "****"


class RefundIn(BaseModel):
    """Corpo di `POST /admin/orders/{number}/refund` (usato dall'agent *admin*)."""

    amount_cents: int | None = Field(default=None, ge=1)
    reason: Annotated[str, Field(min_length=1, max_length=300)]


# --- uscita ---------------------------------------------------------------------------------


class PaymentIntentOut(BaseModel):
    """Blocco `payment` della risposta di `POST /checkout`."""

    model_config = ConfigDict(from_attributes=True)

    payment_id: str
    status: PaymentStatus
    amount_cents: int
    client_token: str | None = None
    next_action: dict[str, Any] | None = None


class PaymentConfirmOut(BaseModel):
    """Risposta di `POST /payments/{payment_id}/confirm`."""

    model_config = ConfigDict(from_attributes=True)

    payment_id: str
    status: PaymentStatus
    order_number: str
    order_status: str
    next_action: dict[str, Any] | None = None
    failure_code: str | None = None
    failure_message: str | None = None


class PaymentSummaryOut(BaseModel):
    """Blocco `payment` di `OrderDetail`: mai più di brand e ultimi 4."""

    model_config = ConfigDict(from_attributes=True)

    status: PaymentStatus
    method: str | None = None
    card_brand: str | None = None
    card_last4: str | None = None


class RefundOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    order_id: str
    amount_cents: int
    currency: str = "EUR"
    reason: str | None = None
    status: str
    created_at: str | None = None


class WebhookAck(BaseModel):
    """Risposta di `POST /webhooks/payments`: sempre `{"received": true}`."""

    received: bool = True


__all__ = [
    "PaymentConfirmIn",
    "PaymentConfirmOut",
    "PaymentIntentOut",
    "PaymentSummaryOut",
    "RefundIn",
    "RefundOut",
    "WebhookAck",
]
