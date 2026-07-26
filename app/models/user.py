"""Utenti, sessioni di refresh, indirizzi."""

import uuid
from datetime import datetime

from sqlalchemy import Index, String, UniqueConstraint
from sqlmodel import Field, Relationship

from app.models.base import Timestamps, UserRole, UUIDPrimaryKey, tz_datetime


class User(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("email", name="uq_users_email"),
        Index("ix_users_role_active", "role", "is_active"),
    )

    email: str = Field(sa_type=String(255), nullable=False, description="Sempre normalizzata in minuscolo")
    password_hash: str = Field(sa_type=String(255), nullable=False)
    full_name: str = Field(sa_type=String(160), nullable=False)
    phone: str | None = Field(default=None, sa_type=String(40))
    role: UserRole = Field(default=UserRole.CUSTOMER, sa_type=String(20), nullable=False)
    is_active: bool = Field(default=True, nullable=False)
    #: Impostato dalla cancellazione GDPR: i dati personali sono anonimizzati ma gli ordini restano.
    anonymized_at: datetime | None = tz_datetime()
    last_login_at: datetime | None = tz_datetime()

    sessions: list["UserSession"] = Relationship(
        back_populates="user",
        sa_relationship_kwargs={"cascade": "all, delete-orphan", "lazy": "selectin"},
    )
    addresses: list["Address"] = Relationship(
        back_populates="user",
        sa_relationship_kwargs={"cascade": "all, delete-orphan", "lazy": "selectin"},
    )

    @property
    def is_admin(self) -> bool:
        return self.role == UserRole.ADMIN


class UserSession(UUIDPrimaryKey, Timestamps, table=True):
    """Refresh token, salvato **solo** come hash SHA-256.

    `family_id` raggruppa la catena di rotazioni: il riuso di un token già consumato
    è segnale di furto e fa revocare l'intera famiglia (vedi services/auth.py).
    """

    __tablename__ = "user_sessions"
    __table_args__ = (
        UniqueConstraint("refresh_token_hash", name="uq_user_sessions_token"),
        Index("ix_user_sessions_user_active", "user_id", "revoked_at"),
        Index("ix_user_sessions_family", "family_id"),
    )

    user_id: uuid.UUID = Field(foreign_key="users.id", nullable=False, index=True, ondelete="CASCADE")
    refresh_token_hash: str = Field(sa_type=String(64), nullable=False)
    family_id: uuid.UUID = Field(nullable=False)
    user_agent: str | None = Field(default=None, sa_type=String(255))
    ip_address: str | None = Field(default=None, sa_type=String(64))
    expires_at: datetime = tz_datetime(nullable=False, index=True)
    revoked_at: datetime | None = tz_datetime()
    #: Sessione che ha sostituito questa durante la rotazione.
    replaced_by_id: uuid.UUID | None = Field(default=None)

    user: User | None = Relationship(back_populates="sessions")


class Address(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "addresses"
    __table_args__ = (Index("ix_addresses_user_default", "user_id", "is_default_shipping"),)

    user_id: uuid.UUID | None = Field(
        default=None, foreign_key="users.id", index=True, ondelete="CASCADE"
    )
    first_name: str = Field(sa_type=String(80), nullable=False)
    last_name: str = Field(sa_type=String(80), nullable=False)
    company: str | None = Field(default=None, sa_type=String(120))
    line1: str = Field(sa_type=String(200), nullable=False)
    line2: str | None = Field(default=None, sa_type=String(200))
    city: str = Field(sa_type=String(120), nullable=False)
    province: str = Field(sa_type=String(4), nullable=False, description="Sigla provincia, es. MI")
    postal_code: str = Field(sa_type=String(16), nullable=False)
    country_code: str = Field(default="IT", sa_type=String(2), nullable=False)
    phone: str | None = Field(default=None, sa_type=String(40))
    is_default_shipping: bool = Field(default=False, nullable=False)
    is_default_billing: bool = Field(default=False, nullable=False)

    user: User | None = Relationship(back_populates="addresses")

    def as_snapshot(self) -> dict[str, str | None]:
        """Copia congelata da salvare sull'ordine (JSONB)."""
        return {
            "first_name": self.first_name,
            "last_name": self.last_name,
            "company": self.company,
            "line1": self.line1,
            "line2": self.line2,
            "city": self.city,
            "province": self.province,
            "postal_code": self.postal_code,
            "country_code": self.country_code,
            "phone": self.phone,
        }
