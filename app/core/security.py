"""Primitive di sicurezza: hashing password, JWT, refresh token opachi, firma HMAC.

Qui stanno solo le primitive senza stato. La logica di sessione (rotazione, revoca,
rilevamento del riuso) vive in `app/services/auth.py`.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import bcrypt
import jwt

from app.core.config import settings

# --- password -------------------------------------------------------------------------------

_BCRYPT_ROUNDS = 12
_BCRYPT_MAX_BYTES = 72  # limite dell'algoritmo: oltre, bcrypt tronca silenziosamente


def hash_password(password: str) -> str:
    pwd = _prehash(password)
    return bcrypt.hashpw(pwd, bcrypt.gensalt(rounds=_BCRYPT_ROUNDS)).decode()


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(_prehash(password), password_hash.encode())
    except (ValueError, TypeError):
        return False


def _prehash(password: str) -> bytes:
    """Pre-hash SHA-256 se la password supera i 72 byte di bcrypt.

    Evita il troncamento silenzioso senza rifiutare passphrase lunghe.
    """
    raw = password.encode("utf-8")
    if len(raw) <= _BCRYPT_MAX_BYTES:
        return raw
    return hashlib.sha256(raw).hexdigest().encode("ascii")


# --- access token (JWT) ---------------------------------------------------------------------

TokenType = Literal["access"]


def create_access_token(
    *, subject: str | uuid.UUID, role: str, extra: dict[str, Any] | None = None
) -> tuple[str, int]:
    """Restituisce `(token, expires_in_seconds)`."""
    now = datetime.now(UTC)
    ttl = settings.ACCESS_TOKEN_TTL_SECONDS
    payload: dict[str, Any] = {
        "sub": str(subject),
        "role": role,
        "type": "access",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl)).timestamp()),
        "jti": uuid.uuid4().hex,
    }
    if extra:
        payload.update(extra)
    token = jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
    return token, ttl


def decode_access_token(token: str) -> dict[str, Any] | None:
    """Decodifica e valida; `None` se scaduto, manomesso o del tipo sbagliato."""
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALGORITHM],
            options={"require": ["exp", "sub"]},
        )
    except jwt.PyJWTError:
        return None
    if payload.get("type") != "access":
        return None
    return payload


# --- refresh token opaco --------------------------------------------------------------------


def new_refresh_token() -> tuple[str, str]:
    """`(token_in_chiaro, sha256_hex)`. In DB si salva **solo** l'hash."""
    token = secrets.token_urlsafe(32)
    return token, hash_refresh_token(token)


def hash_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def refresh_expires_at() -> datetime:
    return datetime.now(UTC) + timedelta(seconds=settings.REFRESH_TOKEN_TTL_SECONDS)


# --- token opachi generici (carrello, reset password) ---------------------------------------


def new_opaque_token(nbytes: int = 24) -> str:
    return secrets.token_urlsafe(nbytes)


# --- firma webhook (formato compatibile Stripe) ---------------------------------------------


def sign_webhook(payload: bytes, *, secret: str | None = None, timestamp: int | None = None) -> str:
    """Header `t=<unix>,v1=<hmac_sha256(f"{t}.{payload}")>`."""
    ts = timestamp or int(time.time())
    key = (secret or settings.PAYMENT_WEBHOOK_SECRET).encode()
    signed = f"{ts}.".encode() + payload
    mac = hmac.new(key, signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def verify_webhook_signature(
    payload: bytes,
    header: str | None,
    *,
    secret: str | None = None,
    tolerance_seconds: int | None = None,
) -> bool:
    """Confronto a tempo costante + finestra temporale contro i replay."""
    if not header:
        return False
    parts: dict[str, str] = {}
    for chunk in header.split(","):
        key, _, value = chunk.strip().partition("=")
        if key and value:
            parts[key] = value
    ts_raw, provided = parts.get("t"), parts.get("v1")
    if not ts_raw or not provided:
        return False
    try:
        ts = int(ts_raw)
    except ValueError:
        return False
    tolerance = tolerance_seconds or settings.PAYMENT_WEBHOOK_TOLERANCE_SECONDS
    if abs(int(time.time()) - ts) > tolerance:
        return False
    key = (secret or settings.PAYMENT_WEBHOOK_SECRET).encode()
    expected = hmac.new(key, f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, provided)


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
