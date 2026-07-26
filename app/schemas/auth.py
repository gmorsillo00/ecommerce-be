"""DTO di autenticazione, sessione e profilo.

Vedi docs/API_CONTRACT.md § 3 (Autenticazione) e § 7 (Profilo).
I nomi dei campi sono parte del contratto: non si rinominano.

Nota sulle date: il contratto vuole ISO-8601 UTC con `Z`. Pydantic serializzerebbe
`+00:00`, quindi i campi datetime esposti passano da `iso_utc`.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Annotated

from email_validator import EmailNotValidError, validate_email
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
)

from app.core.config import settings
from app.models import Address, User, UserRole
from app.schemas.common import AddressInput, AddressOut

# Limiti di lunghezza: validazione lato server sempre, anche se il client la fa (OWASP).
MAX_EMAIL_LEN = 255
MAX_NAME_LEN = 160
MAX_PASSWORD_LEN = 200
MIN_PASSWORD_LEN = 8

_HAS_LETTER = re.compile(r"[A-Za-z]")
_HAS_DIGIT = re.compile(r"\d")


def normalize_email_value(value: str) -> str:
    """Valida la sintassi e restituisce l'email **normalizzata in minuscolo**.

    Non si usa `EmailStr` di Pydantic perché rifiuta i TLD riservati (`.test`), e tutta
    la configurazione di sviluppo di questo progetto (`ADMIN_EMAIL`, `SUPPORT_EMAIL`,
    `DEMO_CUSTOMER_EMAIL`) usa `@alba.test`. In produzione la restrizione resta attiva.
    `check_deliverability=False`: nessuna query DNS nel percorso di una richiesta HTTP
    (latenza imprevedibile e un canale per l'enumerazione dei domini).
    """
    candidate = value.strip()
    if len(candidate) > MAX_EMAIL_LEN:
        raise ValueError("L'indirizzo email è troppo lungo.")
    try:
        info = validate_email(
            candidate,
            check_deliverability=False,
            test_environment=not settings.is_production,
        )
    except EmailNotValidError as exc:
        raise ValueError(f"Indirizzo email non valido: {exc}") from exc
    return info.normalized.lower()


#: Email validata **e già normalizzata**: chi la riceve non deve rinormalizzarla.
Email = Annotated[str, AfterValidator(normalize_email_value)]


def iso_utc(value: datetime | None) -> str | None:
    """ISO-8601 in UTC con suffisso `Z`."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def validate_password_strength(value: str) -> str:
    """min 8 caratteri, almeno una lettera e una cifra (API_CONTRACT § 3)."""
    if len(value) < MIN_PASSWORD_LEN:
        raise ValueError("La password deve contenere almeno 8 caratteri.")
    if len(value) > MAX_PASSWORD_LEN:
        raise ValueError("La password non può superare 200 caratteri.")
    if not _HAS_LETTER.search(value) or not _HAS_DIGIT.search(value):
        raise ValueError("La password deve contenere almeno una lettera e una cifra.")
    return value


# --- utente ---------------------------------------------------------------------------------


class UserPublic(BaseModel):
    """Rappresentazione pubblica dell'utente. Mai `password_hash`, mai flag interni."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    full_name: str
    role: UserRole
    created_at: datetime

    @field_serializer("created_at")
    def _serialize_created_at(self, value: datetime) -> str | None:
        return iso_utc(value)

    @classmethod
    def from_user(cls, user: User) -> UserPublic:
        return cls.model_validate(user)


# --- richieste di autenticazione ------------------------------------------------------------


class RegisterRequest(BaseModel):
    email: Email = Field(max_length=MAX_EMAIL_LEN)
    password: str = Field(min_length=MIN_PASSWORD_LEN, max_length=MAX_PASSWORD_LEN)
    full_name: str = Field(min_length=1, max_length=MAX_NAME_LEN)

    @field_validator("password")
    @classmethod
    def _check_password(cls, value: str) -> str:
        return validate_password_strength(value)

    @field_validator("full_name")
    @classmethod
    def _trim_name(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("Il nome è obbligatorio.")
        return trimmed


class LoginRequest(BaseModel):
    """Volutamente **senza** `EmailStr`: un'email malformata deve dare 401
    `INVALID_CREDENTIALS` come una password errata, non un 422 che rivela il formato."""

    email: str = Field(min_length=1, max_length=MAX_EMAIL_LEN)
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LEN)


class RefreshRequest(BaseModel):
    """Il refresh token può arrivare dal body (client API) o dal cookie HttpOnly (web SSR)."""

    refresh_token: str | None = Field(default=None, max_length=512)


class AuthResponse(BaseModel):
    """API_CONTRACT § 3: esattamente questi cinque campi."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int
    refresh_token: str
    user: UserPublic


# --- profilo --------------------------------------------------------------------------------


class ProfileResponse(UserPublic):
    orders_count: int = 0
    total_spent_cents: int = 0
    default_shipping_address_id: uuid.UUID | None = None


class ProfileUpdateRequest(BaseModel):
    full_name: str | None = Field(default=None, min_length=1, max_length=MAX_NAME_LEN)
    email: Email | None = Field(default=None, max_length=MAX_EMAIL_LEN)

    @field_validator("full_name")
    @classmethod
    def _trim_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("Il nome non può essere vuoto.")
        return trimmed


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=MAX_PASSWORD_LEN)
    new_password: str = Field(min_length=MIN_PASSWORD_LEN, max_length=MAX_PASSWORD_LEN)

    @field_validator("new_password")
    @classmethod
    def _check_password(cls, value: str) -> str:
        return validate_password_strength(value)


class DeleteAccountRequest(BaseModel):
    """Cancellazione GDPR: richiede la password come conferma d'identità."""

    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LEN)


# --- indirizzi ------------------------------------------------------------------------------


class AddressCreateRequest(AddressInput):
    is_default_shipping: bool = False
    is_default_billing: bool = False


class AddressUpdateRequest(BaseModel):
    """PATCH: ogni campo è opzionale, si aggiorna solo ciò che arriva."""

    first_name: str | None = Field(default=None, min_length=1, max_length=80)
    last_name: str | None = Field(default=None, min_length=1, max_length=80)
    company: str | None = Field(default=None, max_length=120)
    line1: str | None = Field(default=None, min_length=1, max_length=200)
    line2: str | None = Field(default=None, max_length=200)
    city: str | None = Field(default=None, min_length=1, max_length=120)
    province: str | None = Field(default=None, min_length=2, max_length=4)
    postal_code: str | None = Field(default=None, min_length=4, max_length=16)
    country_code: str | None = Field(default=None, min_length=2, max_length=2)
    phone: str | None = Field(default=None, max_length=40)
    is_default_shipping: bool | None = None
    is_default_billing: bool | None = None


class AddressListResponse(BaseModel):
    items: list[AddressOut]


def serialize_address(address: Address) -> AddressOut:
    """`AddressOut` usa `id`/`created_at` come stringhe: conversione centralizzata qui."""
    return AddressOut(
        id=str(address.id),
        first_name=address.first_name,
        last_name=address.last_name,
        company=address.company,
        line1=address.line1,
        line2=address.line2,
        city=address.city,
        province=address.province,
        postal_code=address.postal_code,
        country_code=address.country_code,
        phone=address.phone,
        is_default_shipping=address.is_default_shipping,
        is_default_billing=address.is_default_billing,
        created_at=iso_utc(address.created_at),
    )
