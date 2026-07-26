"""Endpoint di checkout (API_CONTRACT § 5).

Solo HTTP: validazione, status code, idempotenza, commit. La logica di dominio sta in
`app/services/checkout.py`.

Due regole che vivono qui e non altrove:

- l'`Idempotency-Key` si controlla **prima** di leggere il carrello. Alla seconda chiamata
  con la stessa chiave il carrello è già `converted` (quindi `GET` darebbe 404): la risposta
  memorizzata deve tornare comunque, identica alla prima;
- l'email si prende dal corpo oppure, se la richiesta è autenticata, dall'utente.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, status
from fastapi.responses import JSONResponse

from app.api.v1.deps import CartToken, CurrentUserOptional, IdempotencyKeyDep, SessionDep
from app.core.errors import validation
from app.core.idempotency import IdempotencyGuard
from app.schemas.common import CartTotalsOut
from app.schemas.order import CheckoutIn, CheckoutOut, CheckoutQuoteIn, CheckoutQuoteOut
from app.schemas.payment import PaymentIntentOut
from app.services import carts, checkout, orders

logger = logging.getLogger("app.api.checkout")

router = APIRouter(prefix="/checkout", tags=["checkout"])

_CHECKOUT_ENDPOINT = "POST /checkout"


@router.post(
    "/quote",
    response_model=CheckoutQuoteOut,
    status_code=status.HTTP_200_OK,
    summary="Preventivo del checkout",
    description=(
        "Totali del carrello per il metodo di spedizione scelto e opzioni disponibili.\n\n"
        "Di sola lettura: nessuna riservazione di stock, nessun ordine. I prezzi delle "
        "opzioni sono **effettivi** (soglia di spedizione gratuita e coupon già applicati)."
    ),
    operation_id="checkoutQuote",
    responses={404: {"description": "Carrello sconosciuto o scaduto"}},
)
def checkout_quote(
    session: SessionDep, token: CartToken, body: CheckoutQuoteIn
) -> CheckoutQuoteOut:
    """Un carrello vuoto non è un errore: risponde con totali a zero (la UI mostra il vuoto)."""
    cart = carts.get_cart_by_token(session, token)
    totals, options = checkout.quote_response(
        session, cart=cart, shipping_method=body.shipping_method
    )
    return CheckoutQuoteOut(
        totals=CartTotalsOut.model_validate(totals), shipping_options=options
    )


@router.post(
    "",
    response_model=CheckoutOut,
    status_code=status.HTTP_201_CREATED,
    summary="Crea l'ordine dal carrello",
    description=(
        "Header `Idempotency-Key` **obbligatorio**: la stessa chiave restituisce la stessa "
        "risposta e non crea un secondo ordine; la stessa chiave con un corpo diverso è un "
        "409.\n\n"
        "Una sola transazione: lock delle varianti → disponibilità → ordine con i dati "
        "congelati → riservazione dello stock → pagamento in `requires_payment` → carrello "
        "`converted`. L'ordine nasce in `pending_payment`: diventa `paid` solo con il "
        "webhook firmato del provider."
    ),
    operation_id="createCheckout",
    responses={
        402: {"description": "Pagamento rifiutato"},
        409: {
            "description": (
                "`CART_EMPTY`, `OUT_OF_STOCK`, `COUPON_INVALID` o chiave di idempotenza riusata"
            )
        },
        422: {"description": "Input non valido (`VALIDATION_ERROR`)"},
    },
)
def create_checkout(
    session: SessionDep,
    token: CartToken,
    body: CheckoutIn,
    idempotency_key: IdempotencyKeyDep,
    user: CurrentUserOptional,
) -> Any:
    guard = IdempotencyGuard(
        session,
        key=idempotency_key,
        endpoint=_CHECKOUT_ENDPOINT,
        # Il token del carrello fa parte dell'impronta: la stessa chiave su un altro
        # carrello è un errore del client, non un retry.
        payload={"cart_token": token, **body.model_dump(mode="json")},
        user_id=user.id if user is not None else None,
    )
    if (stored := guard.begin()) is not None:
        logger.info("Checkout ripetuto con la stessa Idempotency-Key: risposta memorizzata")
        return JSONResponse(status_code=stored[0], content=stored[1])

    email = body.email or (user.email if user is not None else None)
    if not email:
        raise validation(
            "Email obbligatoria per il checkout come ospite.", fields={"email": "obbligatoria"}
        )

    cart = carts.get_cart_by_token(session, token)
    result = checkout.place_order(
        session,
        cart=cart,
        email=email,
        shipping_address=body.shipping_address.model_dump(),
        billing_address=body.billing_address.model_dump() if body.billing_address else None,
        shipping_method=body.shipping_method,
        customer_note=body.customer_note,
        user=user,
        create_account=body.create_account,
    )

    response = CheckoutOut(
        order=orders.serialize_order(session, result.order),
        payment=PaymentIntentOut(
            payment_id=str(result.payment.id),
            status=result.payment.status,
            amount_cents=result.payment.amount_cents,
            client_token=result.client_token,
            next_action=result.next_action,
        ),
    )
    guard.complete(status.HTTP_201_CREATED, response.model_dump(mode="json"))
    session.commit()
    logger.info("Checkout completato: ordine %s", result.order.number)
    return response
