"""Pagamenti, rimborsi, eventi webhook, chiavi di idempotenza.

Principio: **la verità sull'incasso è il webhook verificato**, non la risposta sincrona
al browser. Ogni evento in arrivo è registrato una volta sola (`event_id` unico).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, Index, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Column, Field

from app.models.base import (
    CreatedAt,
    PaymentMethod,
    PaymentStatus,
    RefundStatus,
    Timestamps,
    UUIDPrimaryKey,
    money,
    tz_datetime,
)


class Payment(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "payments"
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_payments_amount_positive"),
        Index("ix_payments_order", "order_id"),
        Index("ix_payments_provider_ref", "provider", "provider_ref"),
        UniqueConstraint("provider", "provider_ref", name="uq_payments_provider_ref"),
    )

    order_id: uuid.UUID = Field(foreign_key="orders.id", nullable=False, ondelete="CASCADE")
    provider: str = Field(default="mock", sa_type=String(40), nullable=False)
    #: Identificativo lato provider (payment intent). Nullo finché non creato.
    provider_ref: str | None = Field(default=None, sa_type=String(120))
    status: PaymentStatus = Field(
        default=PaymentStatus.REQUIRES_PAYMENT, sa_type=String(24), nullable=False, index=True
    )
    method: PaymentMethod | None = Field(default=None, sa_type=String(24))
    amount_cents: int = money()
    currency: str = Field(default="EUR", sa_type=String(3), nullable=False)

    #: Mai il numero completo: solo brand e ultimi 4.
    card_brand: str | None = Field(default=None, sa_type=String(24))
    card_last4: str | None = Field(default=None, sa_type=String(4))

    failure_code: str | None = Field(default=None, sa_type=String(60))
    failure_message: str | None = Field(default=None, sa_type=String(300))
    #: Payload grezzo del provider, per riconciliazione e supporto.
    raw: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    )
    captured_at: datetime | None = tz_datetime()
    #: Marcato dal webhook quando l'importo dell'evento non combacia con l'ordine.
    needs_review: bool = Field(default=False, nullable=False)


class Refund(UUIDPrimaryKey, Timestamps, table=True):
    """Un rimborso = una riga. Mai una mutazione del pagamento."""

    __tablename__ = "refunds"
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_refunds_amount_positive"),
        Index("ix_refunds_order", "order_id"),
    )

    payment_id: uuid.UUID = Field(foreign_key="payments.id", nullable=False, ondelete="CASCADE")
    order_id: uuid.UUID = Field(foreign_key="orders.id", nullable=False, ondelete="CASCADE")
    amount_cents: int = money()
    currency: str = Field(default="EUR", sa_type=String(3), nullable=False)
    reason: str | None = Field(default=None, sa_type=String(300))
    provider_ref: str | None = Field(default=None, sa_type=String(120))
    status: RefundStatus = Field(default=RefundStatus.PENDING, sa_type=String(20), nullable=False)
    created_by: uuid.UUID | None = Field(default=None)


class WebhookEvent(UUIDPrimaryKey, CreatedAt, table=True):
    """Registro degli eventi in ingresso: garantisce l'elaborazione una sola volta."""

    __tablename__ = "webhook_events"
    __table_args__ = (
        UniqueConstraint("provider", "event_id", name="uq_webhook_events_provider_event"),
        Index("ix_webhook_events_processed", "processed_at"),
    )

    provider: str = Field(default="mock", sa_type=String(40), nullable=False)
    event_id: str = Field(sa_type=String(160), nullable=False)
    event_type: str = Field(sa_type=String(80), nullable=False)
    payload: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    )
    signature_valid: bool = Field(default=False, nullable=False)
    processed_at: datetime | None = tz_datetime()
    error: str | None = Field(default=None, sa_type=Text)


class IdempotencyKey(CreatedAt, table=True):
    """Deduplica le richieste non idempotenti (checkout, conferma pagamento).

    Alla seconda richiesta con la stessa chiave si restituisce la risposta memorizzata,
    senza rieseguire nulla.
    """

    __tablename__ = "idempotency_keys"
    __table_args__ = (Index("ix_idempotency_created", "created_at"),)

    key: str = Field(sa_type=String(120), primary_key=True)
    endpoint: str = Field(sa_type=String(120), primary_key=True)
    user_id: uuid.UUID | None = Field(default=None)
    #: SHA-256 del corpo: la stessa chiave con corpo diverso è un errore del client.
    request_hash: str = Field(sa_type=String(64), nullable=False)
    response_status: int = Field(default=0, nullable=False)
    response_body: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    )
    #: Nullo finché l'operazione è in corso: due richieste in parallelo non devono passare entrambe.
    completed_at: datetime | None = tz_datetime()
