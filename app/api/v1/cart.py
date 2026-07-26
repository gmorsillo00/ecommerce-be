"""Endpoint del carrello (API_CONTRACT § 4).

Solo HTTP: validazione dell'input, status code, header. La logica di dominio sta in
`app/services/carts.py`. Il token del carrello viaggia nell'header `X-Cart-Token`
(dipendenze `CartToken` / `CartTokenOptional`), mai nel body: il client non deve poter
inventare prezzi né appropriarsi di righe altrui.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Header, Response, status

from app.api.v1.deps import CartToken, CurrentUser, CurrentUserOptional, SessionDep
from app.schemas.cart import CartItemAddIn, CartItemUpdateIn, CartOut, CouponApplyIn
from app.services import carts

router = APIRouter(prefix="/cart", tags=["cart"])


@router.post(
    "",
    response_model=CartOut,
    status_code=status.HTTP_201_CREATED,
    summary="Crea un carrello",
    operation_id="createCart",
)
def create_cart(session: SessionDep, user: CurrentUserOptional, response: Response) -> CartOut:
    """Crea un carrello e restituisce il `token` da riusare in `X-Cart-Token`.

    Se la richiesta è autenticata e l'utente ha già un carrello attivo, restituisce quello:
    evita di riempire il database di carrelli orfani a ogni ricarica di pagina.
    """
    cart = (
        carts.get_or_create_user_cart(session, user)
        if user is not None
        else carts.create_cart(session)
    )
    response.headers["X-Cart-Token"] = cart.token
    return carts.serialize_cart(session, cart)


@router.get(
    "",
    response_model=CartOut,
    summary="Carrello corrente",
    operation_id="getCart",
)
def get_cart(session: SessionDep, token: CartToken) -> CartOut:
    """404 `NOT_FOUND` se il token è sconosciuto, scaduto o già convertito in ordine."""
    cart = carts.get_cart_by_token(session, token)
    return carts.serialize_cart(session, cart)


@router.post(
    "/items",
    response_model=CartOut,
    summary="Aggiunge una riga al carrello",
    operation_id="addCartItem",
)
def add_cart_item(
    session: SessionDep,
    token: CartToken,
    payload: CartItemAddIn,
    user: CurrentUserOptional,
    x_drop_admission: Annotated[
        str | None,
        Header(alias="X-Drop-Admission", description="Token della sala d'attesa, per i pezzi in drop"),
    ] = None,
) -> CartOut:
    """Il client manda solo `variant_id` e `qty`: il prezzo lo decide il catalogo.

    Se la variante è già presente le quantità si **sommano**. 409 `OUT_OF_STOCK` se la
    quantità risultante supera la disponibilità.

    Se la variante appartiene a un **drop** valgono anche le sue regole, applicate dal
    servizio: `DROP_NOT_OPEN`, `DROP_CLOSED`, `DROP_REQUIRES_ACCOUNT`, `DROP_LIMIT_REACHED`,
    `QUEUE_NOT_ADMITTED`. Vedi docs/API_CONTRACT.md § 10.
    """
    cart = carts.get_cart_by_token(session, token)
    cart = carts.add_item(
        session,
        cart,
        payload.variant_id,
        payload.qty,
        user=user,
        admission_token=x_drop_admission,
    )
    return carts.serialize_cart(session, cart)


@router.patch(
    "/items/{item_id}",
    response_model=CartOut,
    summary="Cambia la quantità di una riga",
    operation_id="updateCartItem",
)
def update_cart_item(
    session: SessionDep, token: CartToken, item_id: uuid.UUID, payload: CartItemUpdateIn
) -> CartOut:
    """`qty: 0` rimuove la riga. 409 `OUT_OF_STOCK` se la quantità non è disponibile."""
    cart = carts.get_cart_by_token(session, token)
    cart = carts.update_item(session, cart, item_id, payload.qty)
    return carts.serialize_cart(session, cart)


@router.delete(
    "/items/{item_id}",
    response_model=CartOut,
    summary="Rimuove una riga",
    operation_id="removeCartItem",
)
def remove_cart_item(session: SessionDep, token: CartToken, item_id: uuid.UUID) -> CartOut:
    cart = carts.get_cart_by_token(session, token)
    cart = carts.remove_item(session, cart, item_id)
    return carts.serialize_cart(session, cart)


@router.post(
    "/coupon",
    response_model=CartOut,
    summary="Applica un codice sconto",
    operation_id="applyCartCoupon",
)
def apply_cart_coupon(session: SessionDep, token: CartToken, payload: CouponApplyIn) -> CartOut:
    """409 `COUPON_INVALID` con il motivo in `details.reason`."""
    cart = carts.get_cart_by_token(session, token)
    cart = carts.apply_coupon(session, cart, payload.code)
    return carts.serialize_cart(session, cart)


@router.delete(
    "/coupon",
    response_model=CartOut,
    summary="Rimuove il codice sconto",
    operation_id="removeCartCoupon",
)
def remove_cart_coupon(session: SessionDep, token: CartToken) -> CartOut:
    cart = carts.get_cart_by_token(session, token)
    cart = carts.remove_coupon(session, cart)
    return carts.serialize_cart(session, cart)


@router.post(
    "/merge",
    response_model=CartOut,
    summary="Fonde il carrello anonimo in quello dell'utente",
    operation_id="mergeCart",
)
def merge_cart(
    session: SessionDep, token: CartToken, user: CurrentUser, response: Response
) -> CartOut:
    """Somma le quantità sulle varianti comuni, non duplica righe.

    Restituisce il carrello dell'utente: **il client deve salvare il nuovo `token`**
    (esposto anche nell'header `X-Cart-Token`).
    """
    anon_cart = carts.get_cart_by_token(session, token)
    cart = carts.merge_into_user_cart(session, anon_cart, user)
    response.headers["X-Cart-Token"] = cart.token
    return carts.serialize_cart(session, cart)
