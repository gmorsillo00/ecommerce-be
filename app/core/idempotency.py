"""Idempotenza delle operazioni critiche (checkout, conferma pagamento).

Uso tipico in un endpoint:

    guard = IdempotencyGuard(session, key=key, endpoint="POST /checkout", payload=body)
    if (stored := guard.begin()) is not None:
        return JSONResponse(status_code=stored[0], content=stored[1])
    ...  # operazione reale
    guard.complete(201, response.model_dump(mode="json"))

Semantica scelta: se l'operazione fallisce, il rollback della sessione rimuove anche la
chiave, quindi il client **può ritentare**. Se l'operazione riesce, la stessa chiave
restituisce per sempre la stessa risposta.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core.errors import AppError
from app.models import IdempotencyKey, utcnow


def hash_payload(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()


class IdempotencyGuard:
    def __init__(
        self,
        session: Session,
        *,
        key: str,
        endpoint: str,
        payload: Any,
        user_id: Any | None = None,
    ) -> None:
        self.session = session
        self.key = key
        self.endpoint = endpoint
        self.request_hash = hash_payload(payload)
        self.user_id = user_id
        self._row: IdempotencyKey | None = None

    def begin(self) -> tuple[int, dict[str, Any]] | None:
        """`None` se è la prima volta (si procede), altrimenti la risposta memorizzata.

        Solleva 409 se la stessa chiave è usata con un corpo diverso, o se un'altra
        richiesta con la stessa chiave è ancora in corso.
        """
        existing = self.session.exec(
            select(IdempotencyKey).where(
                IdempotencyKey.key == self.key, IdempotencyKey.endpoint == self.endpoint
            )
        ).first()

        if existing is None:
            row = IdempotencyKey(
                key=self.key,
                endpoint=self.endpoint,
                user_id=self.user_id,
                request_hash=self.request_hash,
            )
            self.session.add(row)
            try:
                self.session.flush()
            except IntegrityError:
                # Corsa fra due richieste identiche: la seconda rilegge la prima.
                self.session.rollback()
                existing = self.session.exec(
                    select(IdempotencyKey).where(
                        IdempotencyKey.key == self.key, IdempotencyKey.endpoint == self.endpoint
                    )
                ).first()
                if existing is None:
                    raise
            else:
                self._row = row
                return None

        assert existing is not None
        if existing.request_hash != self.request_hash:
            raise AppError(
                "IDEMPOTENCY_KEY_REUSED",
                "La stessa Idempotency-Key è stata usata con una richiesta diversa.",
                409,
            )
        if existing.completed_at is None:
            raise AppError(
                "REQUEST_IN_PROGRESS",
                "Una richiesta identica è ancora in elaborazione. Riprova tra un istante.",
                409,
            )
        self._row = existing
        return existing.response_status, dict(existing.response_body or {})

    def complete(self, status_code: int, body: dict[str, Any]) -> None:
        """Memorizza la risposta. Va chiamato **prima** del commit finale."""
        if self._row is None:
            return
        self._row.response_status = status_code
        self._row.response_body = body
        self._row.completed_at = utcnow()
        self.session.add(self._row)
        self.session.flush()
