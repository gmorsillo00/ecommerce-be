"""Statistiche del back-office — API_CONTRACT § 8.

Solo HTTP: parametri, status code, DTO. Le formule stanno in `app/services/analytics.py`.

L'autorizzazione è dichiarata **una volta sul router** (`dependencies=[...]`): così non
può succedere che un endpoint nuovo nasca senza controllo del ruolo.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.v1.deps import SessionDep, get_current_admin
from app.schemas.admin import (
    CustomersStatsOut,
    Granularity,
    OrderStatusResponse,
    OverviewOut,
    SeriesOut,
    TopProductsBy,
    TopProductsResponse,
)
from app.services import analytics

router = APIRouter(
    prefix="/admin/stats",
    tags=["admin"],
    dependencies=[Depends(get_current_admin)],
    responses={
        401: {"description": "Token assente o scaduto"},
        403: {"description": "Utente non amministratore"},
    },
)

#: `from`/`to` sono date ISO in `Europe/Rome`, intervallo `[from, to)`.
#: `from` è una parola chiave Python: il parametro si chiama `date_from` con alias `from`.
DateFrom = Annotated[
    date | None,
    Query(alias="from", description="Data iniziale inclusa (ISO, Europe/Rome)", examples=["2026-06-25"]),
]
DateTo = Annotated[
    date | None,
    Query(alias="to", description="Data finale **esclusa** (ISO, Europe/Rome)", examples=["2026-07-26"]),
]


@router.get(
    "/overview",
    response_model=OverviewOut,
    summary="KPI di sintesi con confronto sul periodo precedente",
    description=(
        "Incasso lordo e netto, ordini, valore medio ordine, articoli venduti, clienti "
        "nuovi e ricorrenti, tasso di conversione, ordini in attesa e da evadere, scorte "
        "basse. Ogni `*_delta_pct` confronta il periodo precedente di **pari durata** ed è "
        "`null` se quel periodo è a zero. Default: ultimi 30 giorni, oggi incluso."
    ),
    operation_id="adminStatsOverview",
)
def stats_overview(session: SessionDep, date_from: DateFrom = None, date_to: DateTo = None) -> OverviewOut:
    return analytics.overview(session, date_from=date_from, date_to=date_to)


@router.get(
    "/revenue-series",
    response_model=SeriesOut,
    summary="Serie temporale degli incassi",
    description=(
        "Serie senza buchi: i bucket senza ordini valgono `0`. Granularità automatica se "
        "omessa (`hour` se il range è ≤ 2 giorni, `month` se ≥ 6 mesi, altrimenti `day`), "
        "raggruppata `AT TIME ZONE 'Europe/Rome'`."
    ),
    operation_id="adminStatsRevenueSeries",
)
def stats_revenue_series(
    session: SessionDep,
    date_from: DateFrom = None,
    date_to: DateTo = None,
    granularity: Annotated[Granularity | None, Query(description="Automatica se omessa")] = None,
) -> SeriesOut:
    return analytics.revenue_series(
        session, date_from=date_from, date_to=date_to, granularity=granularity
    )


@router.get(
    "/top-products",
    response_model=TopProductsResponse,
    summary="Prodotti più venduti",
    description="Ordinati per ricavo (default) o per quantità. I dati vengono dalle righe d'ordine congelate.",
    operation_id="adminStatsTopProducts",
)
def stats_top_products(
    session: SessionDep,
    date_from: DateFrom = None,
    date_to: DateTo = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
    by: Annotated[TopProductsBy, Query(description="Criterio di ordinamento")] = "revenue",
) -> TopProductsResponse:
    items, period = analytics.top_products(
        session, date_from=date_from, date_to=date_to, limit=limit, by=by
    )
    return TopProductsResponse(items=items, period=period.as_dto())


@router.get(
    "/order-status",
    response_model=OrderStatusResponse,
    summary="Distribuzione degli ordini per stato",
    description="Tutti gli stati sono presenti, anche quelli a zero (qui non si filtra sugli stati d'incasso).",
    operation_id="adminStatsOrderStatus",
)
def stats_order_status(
    session: SessionDep, date_from: DateFrom = None, date_to: DateTo = None
) -> OrderStatusResponse:
    items, period = analytics.order_status_breakdown(session, date_from=date_from, date_to=date_to)
    return OrderStatusResponse(items=items, period=period.as_dto())


@router.get(
    "/customers",
    response_model=CustomersStatsOut,
    summary="Clienti nuovi, ricorrenti e migliori",
    description=(
        "Nuovo = primo ordine valido nel periodo; ricorrente = ordine nel periodo con "
        "almeno un ordine valido precedente. `avg_ltv_cents` è l'incasso *lifetime* dei "
        "clienti attivi nel periodo diviso il loro numero."
    ),
    operation_id="adminStatsCustomers",
)
def stats_customers(
    session: SessionDep,
    date_from: DateFrom = None,
    date_to: DateTo = None,
    limit: Annotated[int, Query(ge=1, le=50, description="Quanti clienti in classifica")] = 10,
) -> CustomersStatsOut:
    return analytics.customers_stats(session, date_from=date_from, date_to=date_to, limit=limit)
