"""Gestione ordini lato admin — API_CONTRACT § 8.

Regole non negoziabili rispettate qui:

- lo stato dell'ordine cambia **solo** tramite `app.services.orders.transition()`
  (nessuna scrittura diretta di `orders.status`);
- il rimborso passa **sempre** dal provider di pagamento
  (`app.services.payments.refund_order()`), che scrive la riga in `refunds`;
- l'ordine viene bloccato (`SELECT ... FOR UPDATE`) prima di ogni operazione di
  scrittura: due admin sulla stessa spedizione non si sovrappongono.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status
from fastapi.responses import StreamingResponse

from app.api.v1.deps import AdminUser, SessionDep, get_current_admin
from app.models import ActorType, OrderStatus
from app.schemas.admin import (
    AdminOrderDetailOut,
    AdminOrderListItemOut,
    AdminOrderSort,
    OrderRefundRequest,
    OrderTransitionRequest,
)
from app.schemas.common import Page, PaginationParams, pagination
from app.services import analytics
from app.services import orders as orders_service
from app.services import payments as payments_service

router = APIRouter(
    prefix="/admin/orders",
    tags=["admin"],
    dependencies=[Depends(get_current_admin)],
    responses={
        401: {"description": "Token assente o scaduto"},
        403: {"description": "Utente non amministratore"},
    },
)

PaginationDep = Annotated[PaginationParams, Depends(pagination)]
NumberPath = Annotated[str, Path(min_length=1, max_length=24, description="Numero ordine, es. ORD-2026-000123")]
DateFrom = Annotated[date | None, Query(alias="from", description="Data iniziale inclusa (Europe/Rome)")]
DateTo = Annotated[date | None, Query(alias="to", description="Data finale esclusa (Europe/Rome)")]

_NOT_FOUND = {status.HTTP_404_NOT_FOUND: {"description": "Ordine inesistente"}}


def order_filters(
    status_filter: Annotated[OrderStatus | None, Query(alias="status", description="Filtro per stato")] = None,
    q: Annotated[str | None, Query(max_length=120, description="Numero ordine, email o nome cliente")] = None,
    date_from: DateFrom = None,
    date_to: DateTo = None,
    sort: Annotated[AdminOrderSort, Query(description="Ordinamento")] = "newest",
) -> analytics.OrderFilters:
    """Filtri condivisi da elenco ed export: gli stessi parametri, lo stesso WHERE."""
    return analytics.OrderFilters(
        status=str(status_filter) if status_filter else None,
        q=q,
        date_from=date_from,
        date_to=date_to,
        sort=sort,
    )


FiltersDep = Annotated[analytics.OrderFilters, Depends(order_filters)]


@router.get(
    "",
    response_model=Page[AdminOrderListItemOut],
    summary="Elenco ordini",
    description=(
        "Tabella operativa: ricerca su numero/email/nome, filtro per stato, intervallo di "
        "date `[from, to)` e ordinamento. Senza `from`/`to` non c'è filtro temporale."
    ),
    operation_id="adminListOrders",
)
def list_orders(
    session: SessionDep, filters: FiltersDep, page_params: PaginationDep
) -> Page[AdminOrderListItemOut]:
    items, total = analytics.list_orders(
        session, filters=filters, page=page_params.page, size=page_params.size
    )
    return Page.build(items, page=page_params.page, size=page_params.size, total=total)


@router.get(
    "/export.csv",
    response_class=StreamingResponse,
    summary="Export CSV degli ordini",
    description=(
        "Stessi filtri dell'elenco. CSV in **streaming** con BOM UTF-8, separatore `;` e "
        "decimali con la virgola: si apre con doppio clic in Excel italiano."
    ),
    operation_id="adminExportOrdersCsv",
    responses={200: {"content": {"text/csv": {}}, "description": "File CSV"}},
)
def export_orders_csv(filters: FiltersDep) -> StreamingResponse:
    filename = analytics.csv_filename(filters)
    return StreamingResponse(
        analytics.stream_orders_csv(filters),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/{number}",
    response_model=AdminOrderDetailOut,
    summary="Dettaglio ordine",
    description="`OrderDetail` completo più la nota interna e l'account cliente collegato (se esiste).",
    operation_id="adminGetOrder",
    responses=_NOT_FOUND,
)
def get_order(session: SessionDep, number: NumberPath) -> AdminOrderDetailOut:
    order = orders_service.get_order_admin(session, number)
    return AdminOrderDetailOut.model_validate(analytics.order_detail_admin(session, order))


@router.post(
    "/{number}/transition",
    response_model=AdminOrderDetailOut,
    summary="Cambia stato dell'ordine",
    description=(
        "Unico modo di cambiare stato: passa da `orders.transition()`, che valida contro la "
        "macchina a stati e scrive l'evento di audit. `tracking_number` e `carrier` sono "
        "obbligatori per `shipped`."
    ),
    operation_id="adminTransitionOrder",
    responses=_NOT_FOUND
    | {
        status.HTTP_409_CONFLICT: {"description": "`ILLEGAL_TRANSITION`: transizione non permessa"},
        422: {"description": "`TRACKING_REQUIRED` su `shipped`"},
    },
)
def transition_order(
    session: SessionDep, admin: AdminUser, number: NumberPath, payload: OrderTransitionRequest
) -> AdminOrderDetailOut:
    order = orders_service.get_order(session, number, for_update=True)
    meta: dict[str, str] = {}
    if payload.tracking_number:
        meta["tracking_number"] = payload.tracking_number
    if payload.carrier:
        meta["carrier"] = payload.carrier

    orders_service.transition(
        session,
        order,
        payload.to_status,
        actor_type=ActorType.ADMIN,
        actor_id=admin.id,
        message=payload.message,
        meta=meta,
    )
    session.commit()
    session.refresh(order)
    return AdminOrderDetailOut.model_validate(analytics.order_detail_admin(session, order))


@router.post(
    "/{number}/refund",
    response_model=AdminOrderDetailOut,
    summary="Rimborsa l'ordine",
    description=(
        "`amount_cents` omesso ⇒ rimborso totale del residuo. Il denaro passa dal provider "
        "di pagamento e l'ordine transita a `refunded` o `partially_refunded`."
    ),
    operation_id="adminRefundOrder",
    responses=_NOT_FOUND
    | {
        status.HTTP_409_CONFLICT: {
            "description": "`REFUND_EXCEEDS_CAPTURED` / `NO_CAPTURED_PAYMENT` / `ILLEGAL_TRANSITION`"
        }
    },
)
def refund_order(
    session: SessionDep, admin: AdminUser, number: NumberPath, payload: OrderRefundRequest
) -> AdminOrderDetailOut:
    order = orders_service.get_order(session, number, for_update=True)
    payments_service.refund_order(
        session,
        order,
        amount_cents=payload.amount_cents,
        reason=payload.reason,
        actor_type=ActorType.ADMIN,
        actor_id=admin.id,
    )
    session.commit()
    session.refresh(order)
    return AdminOrderDetailOut.model_validate(analytics.order_detail_admin(session, order))
