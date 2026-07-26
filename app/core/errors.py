"""Errori applicativi con codici stabili, esposti in un formato unico.

Vedi docs/API_CONTRACT.md § Errori. Il `code` è parte del contratto:
il frontend ci costruisce sopra i messaggi, quindi non si rinomina a cuor leggero.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger("app.errors")


class AppError(Exception):
    """Errore di dominio o applicativo con codice stabile."""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = status.HTTP_400_BAD_REQUEST,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return {"error": payload}


# --- scorciatoie usate spesso ---------------------------------------------------------------


def not_found(what: str = "Risorsa", *, feminine: bool = True, **details: Any) -> AppError:
    """`feminine=False` per i sostantivi maschili: «Prodotto non trovato», non «non trovata»."""
    suffix = "non trovata" if feminine else "non trovato"
    return AppError("NOT_FOUND", f"{what} {suffix}.", status.HTTP_404_NOT_FOUND, details or None)


def forbidden(message: str = "Operazione non consentita.") -> AppError:
    return AppError("FORBIDDEN", message, status.HTTP_403_FORBIDDEN)


def unauthenticated(message: str = "Autenticazione richiesta.") -> AppError:
    return AppError("UNAUTHENTICATED", message, status.HTTP_401_UNAUTHORIZED)


def conflict(code: str, message: str, **details: Any) -> AppError:
    return AppError(code, message, status.HTTP_409_CONFLICT, details or None)


def validation(message: str, **details: Any) -> AppError:
    return AppError("VALIDATION_ERROR", message, status.HTTP_422_UNPROCESSABLE_ENTITY, details or None)


def out_of_stock(variant_id: Any, available: int, requested: int, name: str = "") -> AppError:
    suffix = f" per {name}" if name else ""
    return AppError(
        "OUT_OF_STOCK",
        f"Disponibilità insufficiente{suffix}: richiesti {requested}, disponibili {available}.",
        status.HTTP_409_CONFLICT,
        {"variant_id": str(variant_id), "available": available, "requested": requested},
    )


def illegal_transition(current: str, target: str) -> AppError:
    return AppError(
        "ILLEGAL_TRANSITION",
        f"Non è possibile passare da «{current}» a «{target}».",
        status.HTTP_409_CONFLICT,
        {"from_status": current, "to_status": target},
    )


# --- handler globali ------------------------------------------------------------------------


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        if exc.status_code >= 500:
            logger.error("AppError %s: %s", exc.code, exc.message, extra={"details": exc.details})
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict())

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        fields: dict[str, str] = {}
        for err in exc.errors():
            loc = ".".join(str(p) for p in err.get("loc", ()) if p not in ("body", "query", "path"))
            fields[loc or "_"] = err.get("msg", "valore non valido")
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Alcuni campi non sono validi.",
                    "details": {"fields": fields},
                }
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {
            401: "UNAUTHENTICATED",
            403: "FORBIDDEN",
            404: "NOT_FOUND",
            405: "METHOD_NOT_ALLOWED",
            409: "CONFLICT",
            429: "RATE_LIMITED",
        }.get(exc.status_code, "HTTP_ERROR")
        detail = exc.detail if isinstance(exc.detail, str) else "Richiesta non valida."
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": code, "message": detail}},
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Errore non gestito su %s %s", request.method, request.url.path, exc_info=exc)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"error": {"code": "INTERNAL_ERROR", "message": "Errore interno del server."}},
        )
