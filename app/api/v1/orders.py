"""Endpoint degli ordini del cliente (API_CONTRACT § 6).

Autorizzazione a livello di risorsa: un ordine che non è tuo risponde **404**, non 403.
Un 403 confermerebbe che quel numero d'ordine esiste, e i numeri sono sequenziali.

L'annullamento passa da `orders.transition(..., actor_type=CUSTOMER)`: la macchina a stati
decide, non il router (409 `ILLEGAL_TRANSITION` se la merce è già partita).
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, status

from app.api.v1.deps import CurrentUser, SessionDep
from app.models import ActorType, OrderStatus
from app.schemas.common import Page, PaginationParams, pagination
from app.schemas.order import OrderDetailOut, OrderListItemOut
from app.services import checkout, orders

logger = logging.getLogger("app.api.orders")

router = APIRouter(prefix="/orders", tags=["orders"])


@router.get(
    "",
    response_model=Page[OrderListItemOut],
    summary="I miei ordini",
    description=(
        "Ordini del cliente autenticato, dal più recente. Comprende gli ordini fatti come "
        "ospite con la stessa email."
    ),
    operation_id="listOrders",
)
def list_orders(
    session: SessionDep,
    user: CurrentUser,
    params: Annotated[PaginationParams, Depends(pagination)],
) -> Page[OrderListItemOut]:
    rows, total = checkout.list_customer_orders(
        session, user=user, page=params.page, size=params.size
    )
    return Page.build(
        [checkout.serialize_order_list_item(order) for order in rows],
        page=params.page,
        size=params.size,
        total=total,
    )


@router.get(
    "/{number}",
    response_model=OrderDetailOut,
    summary="Dettaglio di un ordine",
    description="404 anche quando l'ordine esiste ma è di un altro cliente.",
    operation_id="getOrder",
    responses={404: {"description": "Ordine inesistente o non tuo"}},
)
def get_order(session: SessionDep, user: CurrentUser, number: str) -> OrderDetailOut:
    order = orders.get_order_for_user(session, number, user)
    return orders.serialize_order(session, order)


@router.post(
    "/{number}/cancel",
    response_model=OrderDetailOut,
    status_code=status.HTTP_200_OK,
    summary="Annulla un ordine",
    description=(
        "Consentito solo da `pending_payment`, `payment_failed` e `paid`: dopo la "
        "preparazione decide l'assistenza. Rilascia la riservazione dello stock (o lo "
        "ripristina se era già stato scaricato) e rimborsa il pagamento se incassato."
    ),
    operation_id="cancelOrder",
    responses={
        404: {"description": "Ordine inesistente o non tuo"},
        409: {"description": "`ILLEGAL_TRANSITION` se l'ordine è già spedito o annullato"},
    },
)
def cancel_order(session: SessionDep, user: CurrentUser, number: str) -> OrderDetailOut:
    order = orders.get_order_for_user(session, number, user)
    # Lock sulla riga: due annullamenti simultanei non devono rilasciare lo stock due volte.
    order = orders.get_order(session, order.number, for_update=True)
    orders.transition(
        session,
        order,
        OrderStatus.CANCELLED,
        actor_type=ActorType.CUSTOMER,
        actor_id=user.id,
        message="Annullato dal cliente",
        meta={"reason": "Annullamento richiesto dal cliente"},
    )
    session.commit()
    logger.info("Ordine %s annullato dal cliente %s", order.number, user.id)
    return orders.serialize_order(session, order)
