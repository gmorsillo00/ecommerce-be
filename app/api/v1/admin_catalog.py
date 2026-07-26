"""Catalogo lato admin: prodotti, varianti, giacenze — API_CONTRACT § 8.

Prefisso `/admin` (non `/admin/products`) perché il contratto raccoglie qui tre risorse
diverse: `/admin/products`, `/admin/variants/{id}/stock`, `/admin/inventory/low-stock`.

`DELETE /admin/products/{id}` è una **disattivazione logica**: le righe d'ordine puntano
al prodotto e la storia commerciale non si cancella.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status

from app.api.v1.deps import SessionDep, get_current_admin
from app.schemas.admin import (
    AdminProductCreate,
    AdminProductListItemOut,
    AdminProductUpdate,
    LowStockResponse,
    VariantStockUpdate,
)
from app.schemas.catalog import ProductDetailOut, VariantOut
from app.schemas.common import Page, PaginationParams, pagination
from app.services import analytics

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(get_current_admin)],
    responses={
        401: {"description": "Token assente o scaduto"},
        403: {"description": "Utente non amministratore"},
    },
)

PaginationDep = Annotated[PaginationParams, Depends(pagination)]
ProductIdPath = Annotated[uuid.UUID, Path(description="Id del prodotto")]
VariantIdPath = Annotated[uuid.UUID, Path(description="Id della variante")]

_NOT_FOUND = {status.HTTP_404_NOT_FOUND: {"description": "Risorsa inesistente"}}


@router.get(
    "/products",
    response_model=Page[AdminProductListItemOut],
    summary="Elenco prodotti (anche disattivati)",
    description=(
        "Prezzo minimo tra le varianti attive, numero varianti e giacenza fisica totale "
        "arrivano da aggregati SQL. `is_active` omesso ⇒ attivi e disattivati insieme."
    ),
    operation_id="adminListProducts",
)
def list_products(
    session: SessionDep,
    page_params: PaginationDep,
    q: Annotated[str | None, Query(max_length=120, description="Nome, slug o marca")] = None,
    category: Annotated[str | None, Query(max_length=140, description="Slug della categoria")] = None,
    is_active: Annotated[bool | None, Query(description="Filtro sullo stato di pubblicazione")] = None,
) -> Page[AdminProductListItemOut]:
    items, total = analytics.list_admin_products(
        session,
        page=page_params.page,
        size=page_params.size,
        q=q,
        category=category,
        is_active=is_active,
    )
    return Page.build(items, page=page_params.page, size=page_params.size, total=total)


@router.post(
    "/products",
    response_model=ProductDetailOut,
    status_code=status.HTTP_201_CREATED,
    summary="Crea un prodotto",
    description="Slug derivato dal nome se omesso (e reso unico). Immagini e varianti sono opzionali.",
    operation_id="adminCreateProduct",
    responses={status.HTTP_409_CONFLICT: {"description": "`SKU_TAKEN`: SKU già usato"}},
)
def create_product(session: SessionDep, payload: AdminProductCreate) -> ProductDetailOut:
    return analytics.create_product(session, payload)


@router.patch(
    "/products/{product_id}",
    response_model=ProductDetailOut,
    summary="Modifica un prodotto",
    description="PATCH parziale: si aggiorna solo ciò che arriva. Le varianti hanno endpoint propri.",
    operation_id="adminUpdateProduct",
    responses=_NOT_FOUND,
)
def update_product(
    session: SessionDep, product_id: ProductIdPath, payload: AdminProductUpdate
) -> ProductDetailOut:
    return analytics.update_product(session, product_id, payload)


@router.delete(
    "/products/{product_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Disattiva un prodotto",
    description="Disattivazione logica (`is_active = false`): nessuna cancellazione fisica.",
    operation_id="adminDeactivateProduct",
    responses=_NOT_FOUND,
)
def deactivate_product(session: SessionDep, product_id: ProductIdPath) -> None:
    analytics.deactivate_product(session, product_id)


@router.patch(
    "/variants/{variant_id}/stock",
    response_model=VariantOut,
    summary="Rettifica la giacenza di una variante",
    description=(
        "Imposta `stock_on_hand` con lock sulla riga. Non può scendere sotto lo stock già "
        "riservato (409 `STOCK_BELOW_RESERVED`)."
    ),
    operation_id="adminSetVariantStock",
    responses=_NOT_FOUND
    | {status.HTTP_409_CONFLICT: {"description": "`STOCK_BELOW_RESERVED`"}},
)
def set_variant_stock(
    session: SessionDep, variant_id: VariantIdPath, payload: VariantStockUpdate
) -> VariantOut:
    return analytics.set_variant_stock(session, variant_id, payload.stock_on_hand)


@router.get(
    "/inventory/low-stock",
    response_model=LowStockResponse,
    summary="Scorte basse",
    description=(
        "Varianti attive di prodotti attivi con disponibilità "
        "(`stock_on_hand − stock_reserved`) minore o uguale alla soglia, esaurite comprese, "
        "dalla più critica."
    ),
    operation_id="adminLowStock",
)
def low_stock(
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=500, description="Massimo di righe")] = 100,
) -> LowStockResponse:
    return LowStockResponse(items=analytics.low_stock(session, limit=limit))
