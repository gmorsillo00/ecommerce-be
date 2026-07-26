"""Endpoint dei pagamenti: conferma e webhook (API_CONTRACT § 5).

Solo HTTP: validazione, status code, idempotenza, commit. La logica sta in
`app.services.payments`.

Percorsi (espliciti, il router non ha prefisso):
- `POST /api/v1/payments/{payment_id}/confirm`
- `POST /api/v1/webhooks/payments`
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import APIRouter, Header, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlmodel import Session

from app.api.v1.deps import CurrentUserOptional, IdempotencyKeyDep, SessionDep
from app.core.errors import AppError
from app.core.idempotency import IdempotencyGuard
from app.models import PaymentStatus
from app.schemas.payment import PaymentConfirmIn, PaymentConfirmOut, WebhookAck
from app.services import payments
from app.services.payments.base import CardInput

logger = logging.getLogger("app.api.payments")

router = APIRouter(tags=["payments"])

_CONFIRM_ENDPOINT = "POST /payments/{payment_id}/confirm"


@router.post(
    "/payments/{payment_id}/confirm",
    response_model=PaymentConfirmOut,
    status_code=status.HTTP_200_OK,
    summary="Conferma un pagamento",
    description=(
        "Conferma l'intent presso il provider. **Non** porta l'ordine a `paid`: quello "
        "avviene solo con l'evento webhook firmato, quindi il client fa polling su "
        "`GET /orders/{number}`.\n\n"
        "Carte di test: `4242424242424242` successo · `4000000000000002` rifiutata · "
        "`4000000000000995` fondi insufficienti · `4000000000003220` richiede 3DS."
    ),
    operation_id="confirmPayment",
    responses={
        402: {"description": "Pagamento rifiutato (`PAYMENT_FAILED`)"},
        404: {"description": "Pagamento inesistente"},
        409: {"description": "Ordine non più pagabile o chiave di idempotenza riusata"},
    },
)
def confirm_payment(
    payment_id: uuid.UUID,
    body: PaymentConfirmIn,
    session: SessionDep,
    idempotency_key: IdempotencyKeyDep,
    user: CurrentUserOptional,
) -> Any:
    payment = payments.get_payment(session, payment_id, for_update=True)

    guard = IdempotencyGuard(
        session,
        key=idempotency_key,
        endpoint=_CONFIRM_ENDPOINT,
        # Il PAN entra solo in un digest SHA-256 (mai salvato in chiaro, mai loggato).
        payload={"payment_id": str(payment_id), **body.model_dump()},
        user_id=user.id if user else None,
    )
    if (stored := guard.begin()) is not None:
        logger.info("Conferma ripetuta con la stessa Idempotency-Key: risposta memorizzata")
        return JSONResponse(status_code=stored[0], content=stored[1])

    outcome = payments.confirm_payment(
        session,
        payment=payment,
        card=CardInput(
            number=body.card_number,
            exp_month=body.exp_month,
            exp_year=body.exp_year,
            cvc=body.cvc,
            holder_name=body.holder_name,
        ),
    )

    if outcome.status == PaymentStatus.FAILED:
        error = AppError(
            "PAYMENT_FAILED",
            outcome.failure_message or "Pagamento rifiutato.",
            status.HTTP_402_PAYMENT_REQUIRED,
            {
                "payment_id": str(payment.id),
                "status": str(outcome.status),
                "order_number": outcome.order_number,
                "order_status": outcome.order_status,
                "failure_code": outcome.failure_code,
                "failure_message": outcome.failure_message,
            },
        )
        # La stessa chiave deve restituire lo stesso 402, e il rifiuto va conservato.
        guard.complete(status.HTTP_402_PAYMENT_REQUIRED, error.to_dict())
        session.commit()
        payments.deliver_events(outcome.events)
        raise error

    response = PaymentConfirmOut(
        payment_id=str(payment.id),
        status=outcome.status,
        order_number=outcome.order_number,
        order_status=outcome.order_status,
        next_action=outcome.next_action,
        failure_code=outcome.failure_code,
        failure_message=outcome.failure_message,
    )
    guard.complete(status.HTTP_200_OK, response.model_dump(mode="json"))
    session.commit()
    # Dopo il commit: l'evento (che gira su un'altra sessione) deve vedere i dati scritti.
    payments.deliver_events(outcome.events)
    return response


@router.post(
    "/webhooks/payments",
    response_model=WebhookAck,
    status_code=status.HTTP_200_OK,
    summary="Webhook dei pagamenti",
    description=(
        "Fonte di verità sull'incasso. Header `X-Payment-Signature: t=<unix>,v1=<hmac>`.\n\n"
        "Firma non valida → 400. Evento duplicato, fuori ordine o non applicabile → 200 "
        "senza effetti (un 4xx farebbe ritentare il provider all'infinito)."
    ),
    operation_id="paymentsWebhook",
    responses={400: {"description": "Firma non valida o payload illeggibile"}},
)
async def payments_webhook(
    request: Request,
    session: SessionDep,
    x_payment_signature: str | None = Header(default=None, alias="X-Payment-Signature"),
) -> WebhookAck:
    # Il corpo grezzo serve per verificare la firma **prima** di qualunque parsing.
    raw = await request.body()
    return await run_in_threadpool(_handle_webhook, session, raw, x_payment_signature)


def _handle_webhook(session: Session, raw: bytes, signature: str | None) -> WebhookAck:
    result = payments.process_webhook(session, payload=raw, signature=signature)
    session.commit()
    return WebhookAck(received=bool(result.get("received", True)))
