"""Dipendenze condivise dagli endpoint: sessione, utente corrente, ruoli, carrello, idempotenza.

File di **cablaggio**: gli agent non lo modificano senza segnalarlo (vedi CLAUDE.md).
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import Depends, Header, Request
from sqlmodel import Session, select

from app.core.errors import forbidden, unauthenticated, validation
from app.core.security import decode_access_token
from app.db.session import get_session
from app.models import User, UserRole

SessionDep = Annotated[Session, Depends(get_session)]


def _extract_token(request: Request) -> str | None:
    """Bearer header (client API/mobile) oppure cookie HttpOnly (web SSR)."""
    header = request.headers.get("authorization")
    if header and header.lower().startswith("bearer "):
        token = header[7:].strip()
        if token:
            return token
    cookie = request.cookies.get("access_token")
    return cookie or None


def get_current_user_optional(request: Request, session: SessionDep) -> User | None:
    """Utente se autenticato, altrimenti `None`. Per endpoint pubblici che si arricchiscono."""
    token = _extract_token(request)
    if not token:
        return None
    payload = decode_access_token(token)
    if not payload:
        return None
    try:
        user_id = uuid.UUID(str(payload.get("sub")))
    except (TypeError, ValueError):
        return None
    user = session.get(User, user_id)
    if user is None or not user.is_active or user.anonymized_at is not None:
        return None
    return user


def get_current_user(user: Annotated[User | None, Depends(get_current_user_optional)]) -> User:
    if user is None:
        raise unauthenticated()
    return user


def get_current_admin(user: Annotated[User, Depends(get_current_user)]) -> User:
    if user.role != UserRole.ADMIN:
        raise forbidden("Accesso riservato agli amministratori.")
    return user


CurrentUserOptional = Annotated[User | None, Depends(get_current_user_optional)]
CurrentUser = Annotated[User, Depends(get_current_user)]
AdminUser = Annotated[User, Depends(get_current_admin)]


# --- carrello -------------------------------------------------------------------------------


def get_cart_token(x_cart_token: Annotated[str | None, Header(alias="X-Cart-Token")] = None) -> str | None:
    return x_cart_token.strip() if x_cart_token else None


def require_cart_token(token: Annotated[str | None, Depends(get_cart_token)]) -> str:
    if not token:
        raise validation("Header X-Cart-Token mancante.", fields={"X-Cart-Token": "obbligatorio"})
    return token


CartTokenOptional = Annotated[str | None, Depends(get_cart_token)]
CartToken = Annotated[str, Depends(require_cart_token)]


# --- idempotenza ----------------------------------------------------------------------------


def require_idempotency_key(
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> str:
    if not idempotency_key or len(idempotency_key.strip()) < 8:
        raise validation(
            "Header Idempotency-Key obbligatorio (almeno 8 caratteri, tipicamente un UUID).",
            fields={"Idempotency-Key": "obbligatorio"},
        )
    return idempotency_key.strip()[:120]


IdempotencyKeyDep = Annotated[str, Depends(require_idempotency_key)]


# --- utilità --------------------------------------------------------------------------------


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def user_agent(request: Request) -> str | None:
    ua = request.headers.get("user-agent")
    return ua[:255] if ua else None


def find_user_by_email(session: Session, email: str) -> User | None:
    """Lookup normalizzato: le email sono sempre salvate in minuscolo."""
    return session.exec(select(User).where(User.email == email.strip().lower())).first()
