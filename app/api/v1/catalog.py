"""Catalogo pubblico — API_CONTRACT § 2.

Un solo router per tutte le risorse di lettura del catalogo (`/products`, `/categories`,
`/search/suggest`, `/products/{slug}/reviews`): i path sono espliciti perché il contratto
non li raccoglie sotto un prefisso comune. Il router viene incluso da `app/main.py` con
`prefix=/api/v1`.

Qui non c'è logica di dominio né SQL: validazione dell'input, chiamata a
`app.services.catalog`, status code.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status

from app.api.v1.deps import CurrentUser, SessionDep
from app.schemas.catalog import (
    CategoryListResponse,
    CategoryOut,
    ProductDetailOut,
    ProductListItemOut,
    ProductSort,
    ReviewCreate,
    ReviewOut,
    SuggestResponse,
)
from app.schemas.common import Page, PaginationParams, pagination
from app.services import catalog as catalog_service

router = APIRouter(tags=["catalog"])

PaginationDep = Annotated[PaginationParams, Depends(pagination)]
SlugPath = Annotated[str, Path(min_length=1, max_length=180, description="Slug del prodotto")]

#: Risposte d'errore documentate in OpenAPI (il corpo è `{"error": {...}}`).
_NOT_FOUND = {status.HTTP_404_NOT_FOUND: {"description": "Prodotto inesistente o non attivo"}}


@router.get(
    "/categories",
    response_model=CategoryListResponse,
    summary="Albero delle categorie",
    description="Elenco piatto delle categorie attive; il client ricostruisce l'albero con `parent_id`.",
    operation_id="listCategories",
)
def list_categories(session: SessionDep) -> CategoryListResponse:
    return CategoryListResponse(
        items=[
            CategoryOut(
                id=category.id,
                slug=category.slug,
                name=category.name,
                description=category.description,
                image_url=category.image_url,
                parent_id=category.parent_id,
                position=category.position,
                product_count=count,
            )
            for category, count in catalog_service.list_categories(session)
        ]
    )


@router.get(
    "/products",
    response_model=Page[ProductListItemOut],
    summary="Elenco prodotti con ricerca e filtri",
    description=(
        "`price_cents` è il minimo tra le varianti attive, `available_qty` la somma delle "
        "disponibilità. `sort=relevance` richiede `q`: senza, si comporta come `newest`."
    ),
    operation_id="listProducts",
)
def list_products(
    session: SessionDep,
    page: PaginationDep,
    q: Annotated[str | None, Query(max_length=120, description="Ricerca full-text italiana")] = None,
    category: Annotated[str | None, Query(max_length=140, description="Slug di categoria")] = None,
    min_price_cents: Annotated[int | None, Query(ge=0)] = None,
    max_price_cents: Annotated[int | None, Query(ge=0)] = None,
    sort: Annotated[ProductSort, Query()] = "newest",
    featured: Annotated[bool | None, Query()] = None,
    in_stock: Annotated[bool | None, Query()] = None,
) -> Page[ProductListItemOut]:
    items, total = catalog_service.list_product_items(
        session,
        page=page.page,
        size=page.size,
        q=q,
        category=category,
        min_price_cents=min_price_cents,
        max_price_cents=max_price_cents,
        sort=sort,
        featured=featured,
        in_stock=in_stock,
    )
    return Page.build(items, page=page.page, size=page.size, total=total)


@router.get(
    "/search/suggest",
    response_model=SuggestResponse,
    summary="Suggerimenti per la barra di ricerca",
    description="Massimo 5 prodotti e 3 categorie. Query vuota ⇒ liste vuote, non un errore.",
    operation_id="suggestSearch",
)
def suggest_search(
    session: SessionDep,
    q: Annotated[str, Query(max_length=120, description="Testo digitato dall'utente")] = "",
) -> SuggestResponse:
    return catalog_service.suggest_response(session, q)


@router.get(
    "/products/{slug}",
    response_model=ProductDetailOut,
    responses=_NOT_FOUND,
    summary="Scheda prodotto",
    operation_id="getProductBySlug",
)
def get_product(session: SessionDep, slug: SlugPath) -> ProductDetailOut:
    product = catalog_service.get_product_by_slug(session, slug)
    return catalog_service.serialize_product_detail(session, product)


@router.get(
    "/products/{slug}/reviews",
    response_model=Page[ReviewOut],
    responses=_NOT_FOUND,
    summary="Recensioni approvate del prodotto",
    operation_id="listProductReviews",
)
def list_product_reviews(session: SessionDep, slug: SlugPath, page: PaginationDep) -> Page[ReviewOut]:
    # `lean`: qui lo slug serve solo a risolvere il prodotto, non a serializzarlo.
    product = catalog_service.get_product_by_slug(session, slug, lean=True)
    reviews, total = catalog_service.list_reviews(session, product, page=page.page, size=page.size)
    return Page.build(
        [catalog_service.serialize_review(r) for r in reviews],
        page=page.page,
        size=page.size,
        total=total,
    )


@router.post(
    "/products/{slug}/reviews",
    response_model=ReviewOut,
    status_code=status.HTTP_201_CREATED,
    responses={
        **_NOT_FOUND,
        status.HTTP_409_CONFLICT: {"description": "L'utente ha già recensito questo prodotto"},
    },
    summary="Scrivi una recensione",
    description="Una sola recensione per utente e prodotto. Aggiorna la media del prodotto.",
    operation_id="createProductReview",
)
def create_product_review(
    session: SessionDep, slug: SlugPath, payload: ReviewCreate, user: CurrentUser
) -> ReviewOut:
    product = catalog_service.get_product_by_slug(session, slug, lean=True)
    review = catalog_service.create_review(
        session,
        product,
        user,
        rating=payload.rating,
        title=payload.title,
        body=payload.body,
    )
    return catalog_service.serialize_review(review)
