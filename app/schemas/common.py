"""DTO condivisi: paginazione, risposte generiche, tipi riusati."""

from __future__ import annotations

from math import ceil
from typing import Annotated

from fastapi import Query
from pydantic import BaseModel, ConfigDict, Field


class Page[T](BaseModel):
    """Involucro di paginazione uniforme (vedi API_CONTRACT § Paginazione)."""

    items: list[T]
    page: int
    size: int
    total: int
    pages: int

    @classmethod
    def build(cls, items: list[T], *, page: int, size: int, total: int) -> Page[T]:
        return cls(
            items=items,
            page=page,
            size=size,
            total=total,
            pages=max(1, ceil(total / size)) if total else 0,
        )


class PaginationParams(BaseModel):
    page: int = 1
    size: int = 20

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.size


def pagination(
    page: Annotated[int, Query(ge=1, description="Pagina, da 1")] = 1,
    size: Annotated[int, Query(ge=1, le=100, description="Elementi per pagina")] = 20,
) -> PaginationParams:
    """Dipendenza FastAPI per i parametri di paginazione."""
    return PaginationParams(page=page, size=size)


class OkResponse(BaseModel):
    ok: bool = True
    message: str | None = None


class HealthResponse(BaseModel):
    status: str
    db: str
    version: str


class StoreSettingsResponse(BaseModel):
    store_name: str
    currency: str
    shipping_flat_cents: int
    shipping_express_cents: int
    free_shipping_threshold_cents: int
    default_tax_rate_bp: int
    support_email: str


class MoneyBase(BaseModel):
    """Base per i DTO che espongono importi: valuta sempre esplicita."""

    model_config = ConfigDict(from_attributes=True)
    currency: str = Field(default="EUR", examples=["EUR"])


class CartTotalsOut(MoneyBase):
    """Totali del carrello. Vedi API_CONTRACT § 9 per le formule."""

    subtotal_cents: int
    discount_cents: int
    shipping_cents: int
    tax_cents: int
    total_cents: int
    free_shipping_missing_cents: int = 0


class AddressInput(BaseModel):
    first_name: str = Field(min_length=1, max_length=80)
    last_name: str = Field(min_length=1, max_length=80)
    company: str | None = Field(default=None, max_length=120)
    line1: str = Field(min_length=1, max_length=200)
    line2: str | None = Field(default=None, max_length=200)
    city: str = Field(min_length=1, max_length=120)
    province: str = Field(min_length=2, max_length=4, examples=["MI"])
    postal_code: str = Field(min_length=4, max_length=16, examples=["20121"])
    country_code: str = Field(default="IT", min_length=2, max_length=2)
    phone: str | None = Field(default=None, max_length=40)


class AddressOut(AddressInput):
    model_config = ConfigDict(from_attributes=True)
    id: str
    is_default_shipping: bool = False
    is_default_billing: bool = False
    created_at: str | None = None
