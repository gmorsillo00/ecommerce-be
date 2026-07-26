"""DTO dei drop. Vedi docs/API_CONTRACT.md § 10 — i nomi dei campi sono contratto."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.schemas.catalog import ProductListItemOut, VariantOut


def iso_z(value: datetime | None) -> str | None:
    """ISO-8601 UTC con suffisso `Z`, come tutto il resto del contratto."""
    if value is None:
        return None
    return value.isoformat().replace("+00:00", "Z")


class DropListItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    slug: str
    name: str
    tagline: str | None = None
    hero_image_url: str | None = None
    state: str = Field(description="scheduled | open | sold_out | closed")
    opens_at: str
    closes_at: str | None = None
    #: 0 se già aperto. Il client lo usa come punto di partenza del countdown.
    seconds_to_open: int = 0
    purchase_limit_per_customer: int
    product_count: int = 0
    remaining_units: int = 0
    total_units: int = 0


class DropVariantOut(VariantOut):
    """Variante con la disponibilità **residua nel drop**, che è ciò che il cliente guarda."""

    drop_remaining: int = 0


class DropItemOut(ProductListItemOut):
    variants: list[DropVariantOut] = []
    is_sold_out: bool = False


class DropDetailOut(DropListItemOut):
    description: str | None = None
    #: Ora del server: il client calcola l'offset del proprio orologio una volta sola.
    server_time: str
    #: Sempre `true`: senza account il limite per cliente si aggira cambiando email.
    requires_account: bool = True
    reservation_minutes: int
    queue_enabled: bool = False
    items: list[DropItemOut] = []
    #: Presenti solo se autenticato.
    my_purchased_qty: int | None = None
    still_allowed: int | None = None


class DropListResponse(BaseModel):
    items: list[DropListItemOut]
    page: int
    size: int
    total: int
    pages: int
    server_time: str


class ServerTimeOut(BaseModel):
    server_time: str


class DropNotifyIn(BaseModel):
    email: EmailStr


class DropNotifyOut(BaseModel):
    subscribed: bool = True


class QueueOut(BaseModel):
    """Esito della sala d'attesa.

    `admitted` porta un token da mandare in `X-Drop-Admission`; `waiting` porta la posizione
    e quanto riprovare fra. Non si restituisce mai un errore per «sei in coda»: la coda è il
    funzionamento previsto, non un guasto.
    """

    state: str = Field(description="admitted | waiting")
    position: int
    ahead: int = 0
    token: str | None = None
    expires_at: str | None = None
    eta_seconds: int | None = None
    retry_after_seconds: int | None = None


# --- admin ----------------------------------------------------------------------------------


class AdminDropInput(BaseModel):
    slug: str = Field(min_length=2, max_length=160, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: str = Field(min_length=2, max_length=180)
    tagline: str | None = Field(default=None, max_length=300)
    description: str | None = None
    hero_image_url: str | None = Field(default=None, max_length=500)
    opens_at: datetime
    closes_at: datetime | None = None
    teaser_visible_at: datetime | None = None
    purchase_limit_per_customer: int = Field(default=5, ge=1, le=100)
    reservation_minutes: int = Field(default=10, ge=1, le=120)
    queue_admit_per_second: int = Field(default=0, ge=0, le=10_000)
    is_published: bool = False


class AdminDropUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=180)
    tagline: str | None = Field(default=None, max_length=300)
    description: str | None = None
    hero_image_url: str | None = Field(default=None, max_length=500)
    opens_at: datetime | None = None
    closes_at: datetime | None = None
    teaser_visible_at: datetime | None = None
    purchase_limit_per_customer: int | None = Field(default=None, ge=1, le=100)
    reservation_minutes: int | None = Field(default=None, ge=1, le=120)
    queue_admit_per_second: int | None = Field(default=None, ge=0, le=10_000)
    is_published: bool | None = None


class AdminDropListItemOut(DropListItemOut):
    id: uuid.UUID
    is_published: bool
    teaser_visible_at: str | None = None
    queue_admit_per_second: int = 0
    units_sold: int = 0
    revenue_cents: int = 0
    #: Percentuale di merce venduta sul totale messo a disposizione.
    sell_through_pct: float = 0.0


class AdminDropProductsIn(BaseModel):
    product_ids: list[uuid.UUID] = Field(min_length=1)


class AdminDropPromoteIn(BaseModel):
    #: Omesso ⇒ promuove tutto l'invenduto del drop al catalogo permanente.
    product_ids: list[uuid.UUID] | None = None


class AdminDropPromoteOut(BaseModel):
    promoted: int


class LedgerEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    action: str
    variant_id: uuid.UUID
    sku: str | None = None
    product_name: str | None = None
    user_id: uuid.UUID | None = None
    qty: int
    remaining_after: int
    amount_cents: int
    created_at: str
