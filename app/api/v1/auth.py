"""Endpoint di autenticazione — API_CONTRACT § 3.

Doppio trasporto dei token (voluto, non ridondanza):

- **body**: `AuthResponse` contiene i token in chiaro, per i client API/mobile che usano
  `Authorization: Bearer`;
- **cookie HttpOnly**: `access_token` e `refresh_token`, per il web con SSR, dove tenere
  un JWT in JavaScript significa regalarlo al primo XSS.

Il cookie di refresh ha `Path=/api/v1/auth`: non viene allegato alle chiamate al
catalogo o al carrello, quindi la superficie su cui può essere esfiltrato è minima.
`SameSite=Lax` blocca l'invio cross-site su POST, che è la difesa CSRF di base per
un'API che accetta solo JSON.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body, Depends, Request, Response, status

from app.api.v1.deps import CurrentUser, SessionDep, client_ip, user_agent
from app.core.config import settings
from app.schemas.auth import (
    AuthResponse,
    LoginRequest,
    RefreshRequest,
    RegisterRequest,
    UserPublic,
)
from app.services import auth as auth_service

router = APIRouter(prefix="/auth", tags=["auth"])

ACCESS_COOKIE = "access_token"
REFRESH_COOKIE = "refresh_token"

#: L'access token serve a ogni endpoint dell'API, il refresh solo a `/auth/*`.
ACCESS_COOKIE_PATH = "/"
REFRESH_COOKIE_PATH = f"{settings.API_V1_PREFIX}/auth"


# --- cookie ---------------------------------------------------------------------------------


def _set_cookie(response: Response, name: str, value: str, *, path: str, max_age: int) -> None:
    response.set_cookie(
        key=name,
        value=value,
        max_age=max_age,
        path=path,
        domain=settings.COOKIE_DOMAIN,
        secure=settings.COOKIE_SECURE,
        httponly=True,
        samesite="lax",
    )


def set_auth_cookies(response: Response, *, access_token: str, expires_in: int, refresh_token: str) -> None:
    _set_cookie(response, ACCESS_COOKIE, access_token, path=ACCESS_COOKIE_PATH, max_age=expires_in)
    _set_cookie(
        response,
        REFRESH_COOKIE,
        refresh_token,
        path=REFRESH_COOKIE_PATH,
        max_age=settings.REFRESH_TOKEN_TTL_SECONDS,
    )


def clear_auth_cookies(response: Response) -> None:
    """`path` e `domain` devono coincidere con quelli usati in scrittura, altrimenti
    il browser tiene il cookie vecchio."""
    for name, path in ((ACCESS_COOKIE, ACCESS_COOKIE_PATH), (REFRESH_COOKIE, REFRESH_COOKIE_PATH)):
        response.delete_cookie(
            key=name,
            path=path,
            domain=settings.COOKIE_DOMAIN,
            secure=settings.COOKIE_SECURE,
            httponly=True,
            samesite="lax",
        )


def _auth_payload(
    response: Response, user, access_token: str, expires_in: int, refresh_token: str
) -> AuthResponse:
    set_auth_cookies(
        response, access_token=access_token, expires_in=expires_in, refresh_token=refresh_token
    )
    return AuthResponse(
        access_token=access_token,
        token_type="bearer",
        expires_in=expires_in,
        refresh_token=refresh_token,
        user=UserPublic.from_user(user),
    )


def _read_refresh_token(request: Request, payload: RefreshRequest | None) -> str:
    """Body prima, cookie poi (API_CONTRACT § 3)."""
    if payload and payload.refresh_token:
        return payload.refresh_token.strip()
    return (request.cookies.get(REFRESH_COOKIE) or "").strip()


# --- endpoint -------------------------------------------------------------------------------


@router.post(
    "/register",
    response_model=AuthResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Registrazione di un nuovo cliente",
    operation_id="register",
)
def register(
    payload: RegisterRequest,
    response: Response,
    session: SessionDep,
    ip: Annotated[str, Depends(client_ip)],
    ua: Annotated[str | None, Depends(user_agent)],
) -> AuthResponse:
    """→ 201 `AuthResponse` · 409 `EMAIL_ALREADY_USED` · 422 `VALIDATION_ERROR` · 429 `RATE_LIMITED`."""
    auth_service.enforce_rate_limit(
        auth_service.register_limiter, ip, auth_service.normalize_email(payload.email)
    )
    user = auth_service.register(
        session,
        email=payload.email,
        password=payload.password,
        full_name=payload.full_name,
    )
    access_token, expires_in, refresh_token = auth_service.issue_tokens(
        session, user, user_agent=ua, ip=ip
    )
    return _auth_payload(response, user, access_token, expires_in, refresh_token)


@router.post(
    "/login",
    response_model=AuthResponse,
    summary="Accesso con email e password",
    operation_id="login",
)
def login(
    payload: LoginRequest,
    response: Response,
    session: SessionDep,
    ip: Annotated[str, Depends(client_ip)],
    ua: Annotated[str | None, Depends(user_agent)],
) -> AuthResponse:
    """→ 200 `AuthResponse` · 401 `INVALID_CREDENTIALS` · 429 `RATE_LIMITED`.

    Il limite è applicato sia sull'IP (attaccante che prova molti account) sia
    sull'email (attaccante distribuito che prova molte password su un account).
    """
    auth_service.enforce_rate_limit(
        auth_service.login_limiter, ip, auth_service.normalize_email(payload.email)
    )
    user = auth_service.authenticate(session, email=payload.email, password=payload.password)
    access_token, expires_in, refresh_token = auth_service.issue_tokens(
        session, user, user_agent=ua, ip=ip
    )
    return _auth_payload(response, user, access_token, expires_in, refresh_token)


@router.post(
    "/refresh",
    response_model=AuthResponse,
    summary="Rinnovo dei token con rotazione del refresh",
    operation_id="refreshToken",
)
def refresh(
    request: Request,
    response: Response,
    session: SessionDep,
    ip: Annotated[str, Depends(client_ip)],
    ua: Annotated[str | None, Depends(user_agent)],
    payload: Annotated[RefreshRequest | None, Body()] = None,
) -> AuthResponse:
    """→ 200 `AuthResponse` · 401 se assente, scaduto o **già consumato**.

    Il refresh precedente viene invalidato: chi lo ripresenta fa cadere l'intera
    famiglia di sessioni (rilevamento del furto, vedi `services/auth.py`).
    """
    token = _read_refresh_token(request, payload)
    user, access_token, expires_in, new_refresh = auth_service.rotate_refresh(
        session, token, user_agent=ua, ip=ip
    )
    return _auth_payload(response, user, access_token, expires_in, new_refresh)


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Chiude la sessione corrente",
    operation_id="logout",
)
def logout(
    request: Request,
    session: SessionDep,
    payload: Annotated[RefreshRequest | None, Body()] = None,
) -> Response:
    """→ 204 sempre. Non richiede l'access token: un token scaduto deve poter
    comunque chiudere la propria sessione, e non confermiamo la validità del refresh."""
    token = _read_refresh_token(request, payload)
    if token:
        auth_service.revoke_session(session, token)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_auth_cookies(response)
    return response


@router.post(
    "/logout-all",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Chiude tutte le sessioni dell'utente",
    operation_id="logoutAll",
)
def logout_all(user: CurrentUser, session: SessionDep) -> Response:
    """→ 204. Revoca ogni refresh vivo: utile dopo il furto di un dispositivo."""
    auth_service.revoke_all(session, user)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_auth_cookies(response)
    return response


@router.get(
    "/me",
    response_model=UserPublic,
    summary="Utente autenticato",
    operation_id="getCurrentUser",
)
def me(user: CurrentUser) -> UserPublic:
    """→ 200 `UserPublic` · 401 `UNAUTHENTICATED`."""
    return UserPublic.from_user(user)
