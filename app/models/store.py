"""Impostazioni del negozio, modificabili senza deploy."""

from __future__ import annotations

from typing import Any

from sqlalchemy import String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Column, Field

from app.models.base import Timestamps


class StoreSetting(Timestamps, table=True):
    """Coppia chiave/valore tipizzata come JSONB.

    Chiavi usate: `store_name`, `currency`, `shipping_flat_cents`,
    `shipping_express_cents`, `free_shipping_threshold_cents`, `default_tax_rate_bp`,
    `support_email`.
    """

    __tablename__ = "store_settings"

    key: str = Field(sa_type=String(80), primary_key=True)
    value: dict[str, Any] | list[Any] | str | int | bool | None = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )
    description: str | None = Field(default=None, sa_type=Text)
