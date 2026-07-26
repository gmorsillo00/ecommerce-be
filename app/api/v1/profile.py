"""Endpoint del profilo cliente — API_CONTRACT § 7.

Autorizzazione a livello di risorsa: ogni query sugli indirizzi filtra **anche** su
`user_id`. Un indirizzo di un altro utente risponde 404, non 403: un 403 confermerebbe
che quell'id esiste.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Request, Response, status
from sqlalchemy import func
from sqlmodel import Session, col, select

from app.api.v1.auth import REFRESH_COOKIE, clear_auth_cookies
from app.api.v1.deps import CurrentUser, SessionDep
from app.core.errors import not_found
from app.core.security import verify_password
from app.models import REVENUE_STATUSES, Address, Order, User
from app.schemas.auth import (
    AddressCreateRequest,
    AddressListResponse,
    AddressUpdateRequest,
    ChangePasswordRequest,
    DeleteAccountRequest,
    ProfileResponse,
    ProfileUpdateRequest,
    UserPublic,
    serialize_address,
)
from app.schemas.common import AddressOut
from app.services import auth as auth_service

router = APIRouter(prefix="/profile", tags=["profile"])


# --- helper ---------------------------------------------------------------------------------


def _user_addresses(session: Session, user: User) -> list[Address]:
    return list(
        session.exec(
            select(Address)
            .where(Address.user_id == user.id)
            .order_by(
                col(Address.is_default_shipping).desc(),
                col(Address.created_at).desc(),
            )
        ).all()
    )


def _get_own_address(session: Session, user: User, address_id: uuid.UUID) -> Address:
    """404 anche quando l'indirizzo esiste ma è di un altro utente."""
    address = session.exec(
        select(Address).where(Address.id == address_id, Address.user_id == user.id)
    ).first()
    if address is None:
        raise not_found("Indirizzo")
    return address


def _clear_other_defaults(session: Session, user: User, keep: Address, *, shipping: bool, billing: bool) -> None:
    """Un solo indirizzo predefinito per tipo: il flag è esclusivo."""
    if not (shipping or billing):
        return
    for other in session.exec(select(Address).where(Address.user_id == user.id)).all():
        if other.id == keep.id:
            continue
        changed = False
        if shipping and other.is_default_shipping:
            other.is_default_shipping = False
            changed = True
        if billing and other.is_default_billing:
            other.is_default_billing = False
            changed = True
        if changed:
            session.add(other)


def _order_stats(session: Session, user: User) -> tuple[int, int]:
    """`(orders_count, total_spent_cents)`.

    `orders_count` conta tutti gli ordini emessi (è quello che vede in «I miei ordini»);
    la spesa somma solo gli stati che valgono incasso, al netto dei rimborsi.
    """
    orders_count = session.exec(
        select(func.count()).select_from(Order).where(Order.user_id == user.id)
    ).one()
    total_spent = session.exec(
        select(func.coalesce(func.sum(Order.total_cents - Order.refunded_total_cents), 0)).where(
            Order.user_id == user.id,
            col(Order.status).in_(list(REVENUE_STATUSES)),
        )
    ).one()
    return int(orders_count or 0), int(total_spent or 0)


# --- profilo --------------------------------------------------------------------------------


@router.get(
    "",
    response_model=ProfileResponse,
    summary="Profilo dell'utente autenticato",
    operation_id="getProfile",
)
def get_profile(user: CurrentUser, session: SessionDep) -> ProfileResponse:
    """→ 200 `UserPublic & { orders_count, total_spent_cents, default_shipping_address_id }`."""
    orders_count, total_spent = _order_stats(session, user)
    default_shipping = next(
        (a.id for a in _user_addresses(session, user) if a.is_default_shipping), None
    )
    return ProfileResponse(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=user.role,
        created_at=user.created_at,
        orders_count=orders_count,
        total_spent_cents=total_spent,
        default_shipping_address_id=default_shipping,
    )


@router.patch(
    "",
    response_model=UserPublic,
    summary="Aggiorna nome e/o email",
    operation_id="updateProfile",
)
def update_profile(
    payload: ProfileUpdateRequest, user: CurrentUser, session: SessionDep
) -> UserPublic:
    """→ 200 `UserPublic` · 409 `EMAIL_ALREADY_USED` · 422 `VALIDATION_ERROR`."""
    if payload.full_name is not None:
        user.full_name = payload.full_name[:160]
        session.add(user)
        session.commit()
    if payload.email is not None:
        user = auth_service.change_email(session, user, email=str(payload.email))
    return UserPublic.from_user(user)


@router.post(
    "/change-password",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Cambio password",
    operation_id="changePassword",
)
def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
) -> Response:
    """→ 204 · 401 `INVALID_CREDENTIALS` se la password attuale è errata.

    Dopo il cambio, tutte le **altre** sessioni vengono revocate: se la password è stata
    cambiata perché sospettavamo un accesso non autorizzato, quel dispositivo esce subito.
    La sessione da cui arriva la richiesta resta viva per non fare logout all'utente.
    """
    auth_service.change_password(
        session, user, current_password=payload.current_password, new_password=payload.new_password
    )
    auth_service.revoke_all_except(
        session, user, keep_refresh_token=request.cookies.get(REFRESH_COOKIE)
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Cancellazione dell'account (GDPR)",
    operation_id="deleteProfile",
)
def delete_profile(
    payload: DeleteAccountRequest, user: CurrentUser, session: SessionDep
) -> Response:
    """→ 204 · 401 `INVALID_CREDENTIALS`.

    Anonimizza i dati personali e revoca le sessioni. **Gli ordini non vengono
    cancellati**: la loro conservazione è un obbligo fiscale e i dati congelati
    sull'ordine sono documenti contabili.
    """
    if not verify_password(payload.password, user.password_hash):
        raise auth_service.invalid_credentials()
    auth_service.anonymize_user(session, user)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_auth_cookies(response)
    return response


# --- indirizzi ------------------------------------------------------------------------------


@router.get(
    "/addresses",
    response_model=AddressListResponse,
    summary="Rubrica indirizzi",
    operation_id="listAddresses",
)
def list_addresses(user: CurrentUser, session: SessionDep) -> AddressListResponse:
    """→ 200 `{ "items": Address[] }`."""
    return AddressListResponse(items=[serialize_address(a) for a in _user_addresses(session, user)])


@router.post(
    "/addresses",
    response_model=AddressOut,
    status_code=status.HTTP_201_CREATED,
    summary="Aggiunge un indirizzo",
    operation_id="createAddress",
)
def create_address(
    payload: AddressCreateRequest, user: CurrentUser, session: SessionDep
) -> AddressOut:
    """→ 201 `Address`. Il primo indirizzo diventa automaticamente quello predefinito."""
    existing = _user_addresses(session, user)
    is_first = not existing
    address = Address(
        user_id=user.id,
        first_name=payload.first_name,
        last_name=payload.last_name,
        company=payload.company,
        line1=payload.line1,
        line2=payload.line2,
        city=payload.city,
        province=payload.province.upper(),
        postal_code=payload.postal_code,
        country_code=payload.country_code.upper(),
        phone=payload.phone,
        is_default_shipping=payload.is_default_shipping or is_first,
        is_default_billing=payload.is_default_billing or is_first,
    )
    session.add(address)
    session.flush()
    _clear_other_defaults(
        session,
        user,
        address,
        shipping=address.is_default_shipping,
        billing=address.is_default_billing,
    )
    session.commit()
    session.refresh(address)
    return serialize_address(address)


@router.patch(
    "/addresses/{address_id}",
    response_model=AddressOut,
    summary="Modifica un indirizzo",
    operation_id="updateAddress",
)
def update_address(
    address_id: uuid.UUID,
    payload: AddressUpdateRequest,
    user: CurrentUser,
    session: SessionDep,
) -> AddressOut:
    """→ 200 `Address` · 404 se l'indirizzo non è tuo."""
    address = _get_own_address(session, user, address_id)
    data = payload.model_dump(exclude_unset=True)
    for field in ("first_name", "last_name", "company", "line1", "line2", "city", "postal_code", "phone"):
        if field in data:
            setattr(address, field, data[field])
    if data.get("province"):
        address.province = str(data["province"]).upper()
    if data.get("country_code"):
        address.country_code = str(data["country_code"]).upper()
    if data.get("is_default_shipping") is not None:
        address.is_default_shipping = bool(data["is_default_shipping"])
    if data.get("is_default_billing") is not None:
        address.is_default_billing = bool(data["is_default_billing"])

    session.add(address)
    _clear_other_defaults(
        session,
        user,
        address,
        shipping=bool(data.get("is_default_shipping")),
        billing=bool(data.get("is_default_billing")),
    )
    session.commit()
    session.refresh(address)
    return serialize_address(address)


@router.delete(
    "/addresses/{address_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Elimina un indirizzo",
    operation_id="deleteAddress",
)
def delete_address(address_id: uuid.UUID, user: CurrentUser, session: SessionDep) -> Response:
    """→ 204 · 404 se l'indirizzo non è tuo.

    Gli ordini non sono toccati: conservano il proprio snapshot dell'indirizzo.
    """
    address = _get_own_address(session, user, address_id)
    was_default_shipping = address.is_default_shipping
    was_default_billing = address.is_default_billing
    session.delete(address)
    session.commit()

    # Se abbiamo rimosso il predefinito, promuoviamo il più recente rimasto.
    if was_default_shipping or was_default_billing:
        remaining = _user_addresses(session, user)
        if remaining:
            promoted = remaining[0]
            promoted.is_default_shipping = promoted.is_default_shipping or was_default_shipping
            promoted.is_default_billing = promoted.is_default_billing or was_default_billing
            session.add(promoted)
            session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
