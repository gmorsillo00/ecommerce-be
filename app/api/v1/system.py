"""Endpoint di sistema: impostazioni pubbliche del negozio."""

from __future__ import annotations

from fastapi import APIRouter
from sqlmodel import select

from app.api.v1.deps import SessionDep
from app.core.config import settings
from app.models import StoreSetting
from app.schemas.common import StoreSettingsResponse

router = APIRouter(prefix="/store", tags=["store"])


@router.get(
    "/settings",
    response_model=StoreSettingsResponse,
    summary="Impostazioni pubbliche del negozio",
    operation_id="getStoreSettings",
)
def get_store_settings(session: SessionDep) -> StoreSettingsResponse:
    """Valori dal DB, con fallback sulla configurazione d'ambiente.

    Permette di cambiare spese di spedizione e soglia di gratuità senza deploy.
    """
    overrides = {row.key: row.value for row in session.exec(select(StoreSetting)).all()}

    def value(key: str, fallback: object) -> object:
        raw = overrides.get(key)
        return raw if raw is not None else fallback

    return StoreSettingsResponse(
        store_name=str(value("store_name", settings.STORE_NAME)),
        currency=str(value("currency", settings.CURRENCY)),
        shipping_flat_cents=int(value("shipping_flat_cents", settings.SHIPPING_FLAT_CENTS)),  # type: ignore[arg-type]
        shipping_express_cents=int(value("shipping_express_cents", settings.SHIPPING_EXPRESS_CENTS)),  # type: ignore[arg-type]
        free_shipping_threshold_cents=int(
            value("free_shipping_threshold_cents", settings.FREE_SHIPPING_THRESHOLD_CENTS)  # type: ignore[arg-type]
        ),
        default_tax_rate_bp=int(value("default_tax_rate_bp", settings.DEFAULT_TAX_RATE_BP)),  # type: ignore[arg-type]
        support_email=str(value("support_email", settings.SUPPORT_EMAIL)),
    )
