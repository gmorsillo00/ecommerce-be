"""Punto di ingresso dell'API.

File di **cablaggio**: gli agent di feature non lo modificano. Ogni modulo elencato in
`ROUTER_MODULES` deve esporre una variabile `router` di tipo `APIRouter` con il proprio
`prefix` già impostato.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings
from app.core.errors import register_exception_handlers
from app.db.session import check_db

logging.basicConfig(
    level=logging.DEBUG if settings.DEBUG else logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
logger = logging.getLogger("app")

#: Moduli router, nell'ordine di registrazione. Ognuno espone `router: APIRouter`.
ROUTER_MODULES: tuple[str, ...] = (
    "app.api.v1.system",
    "app.api.v1.auth",
    "app.api.v1.catalog",
    "app.api.v1.drops",
    "app.api.v1.cart",
    "app.api.v1.checkout",
    "app.api.v1.payments",
    "app.api.v1.orders",
    "app.api.v1.profile",
    "app.api.v1.admin_stats",
    "app.api.v1.admin_orders",
    "app.api.v1.admin_catalog",
    "app.api.v1.admin_customers",
)

#: Moduli non caricati (visibili in /health): durante lo sviluppo può mancarne qualcuno,
#: in produzione l'avvio deve fallire.
MISSING_ROUTERS: list[str] = []


def _load_routers(app: FastAPI) -> None:
    for module_path in ROUTER_MODULES:
        try:
            module = importlib.import_module(module_path)
            router: APIRouter = module.router
        except (ImportError, AttributeError) as exc:
            if settings.is_production:
                raise
            MISSING_ROUTERS.append(f"{module_path}: {exc}")
            logger.warning("Router non caricato — %s: %s", module_path, exc)
            continue
        app.include_router(router, prefix=settings.API_V1_PREFIX)
        logger.info("Router registrato: %s", module_path)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logger.info("Avvio API %s (env=%s)", settings.VERSION, settings.ENV)
    if not check_db():
        logger.error("Database non raggiungibile all'avvio: %s", settings.DATABASE_URL.split("@")[-1])
    if MISSING_ROUTERS:
        logger.warning("Router mancanti: %s", ", ".join(MISSING_ROUTERS))
    yield
    logger.info("Arresto API")


app = FastAPI(
    title="E-commerce API",
    version=settings.VERSION,
    description=(
        "API di un e-commerce custom. Contratto autorevole in `docs/API_CONTRACT.md`.\n\n"
        "Importi sempre **interi in centesimi**, date ISO-8601 UTC, aliquote in basis point."
    ),
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["X-Cart-Token", "Content-Disposition"],
    max_age=600,
)

register_exception_handlers(app)
_load_routers(app)


@app.get("/health", tags=["system"], summary="Stato del servizio", operation_id="healthCheck")
def health() -> dict[str, object]:
    db_ok = check_db()
    payload: dict[str, object] = {
        "status": "ok" if db_ok else "degraded",
        "db": "ok" if db_ok else "down",
        "version": settings.VERSION,
    }
    if MISSING_ROUTERS:
        payload["routers_missing"] = MISSING_ROUTERS
    return payload
