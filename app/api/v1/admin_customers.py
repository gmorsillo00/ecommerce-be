"""Clienti lato admin — API_CONTRACT § 8.

Elenco e scheda cliente: ordini, speso complessivo (sui soli stati d'incasso),
indirizzi e ultimi ordini. Nessun dato sensibile oltre a quello che serve al supporto:
la password non esiste in questi DTO e `UserPublic` non la espone mai.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status

from app.api.v1.deps import SessionDep, get_current_admin
from app.schemas.admin import AdminCustomerDetailOut, AdminCustomerListItemOut
from app.schemas.common import Page, PaginationParams, pagination
from app.services import analytics

router = APIRouter(
    prefix="/admin/customers",
    tags=["admin"],
    dependencies=[Depends(get_current_admin)],
    responses={
        401: {"description": "Token assente o scaduto"},
        403: {"description": "Utente non amministratore"},
    },
)

PaginationDep = Annotated[PaginationParams, Depends(pagination)]
UserIdPath = Annotated[uuid.UUID, Path(description="Id del cliente")]


@router.get(
    "",
    response_model=Page[AdminCustomerListItemOut],
    summary="Elenco clienti",
    description=(
        "Clienti registrati, dal più alto valore speso. `orders_count` e "
        "`total_spent_cents` contano solo gli ordini in stato d'incasso valido "
        "(`paid`, `processing`, `shipped`, `delivered`, `partially_refunded`). "
        "Gli ordini da ospite non hanno un cliente: si trovano nell'elenco ordini."
    ),
    operation_id="adminListCustomers",
)
def list_customers(
    session: SessionDep,
    page_params: PaginationDep,
    q: Annotated[str | None, Query(max_length=120, description="Nome o email")] = None,
) -> Page[AdminCustomerListItemOut]:
    items, total = analytics.list_customers(
        session, page=page_params.page, size=page_params.size, q=q
    )
    return Page.build(items, page=page_params.page, size=page_params.size, total=total)


@router.get(
    "/{user_id}",
    response_model=AdminCustomerDetailOut,
    summary="Scheda cliente",
    description="Anagrafica, totali, indirizzi salvati e ultimi 10 ordini (tutti gli stati).",
    operation_id="adminGetCustomer",
    responses={status.HTTP_404_NOT_FOUND: {"description": "Cliente inesistente"}},
)
def get_customer(session: SessionDep, user_id: UserIdPath) -> AdminCustomerDetailOut:
    return analytics.customer_detail(session, user_id)
