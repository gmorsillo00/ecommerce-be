"""Endpoint pubblici dei drop. Vedi docs/API_CONTRACT.md § 10.

Il livello HTTP resta sottile: valida, chiama `app.services.drops`, mappa in DTO. Ogni regola
di dominio (finestra, limite per cliente, ammissione) vive nel servizio, così vale anche per
il checkout e non solo per queste rotte.
"""

from math import ceil
from typing import Annotated

from fastapi import APIRouter, Header, Query, Response
from sqlmodel import select

from app.api.v1.deps import CurrentUser, CurrentUserOptional, SessionDep
from app.core import redis_client
from app.core.config import settings
from app.core.errors import AppError, not_found
from app.models import Drop, DropSubscriber
from app.schemas.drop import (
    DropListResponse,
    DropNotifyIn,
    DropNotifyOut,
    QueueOut,
    ServerTimeOut,
    iso_z,
)
from app.services import drops as drop_service

router = APIRouter(tags=["drops"])


@router.get(
    "/time",
    response_model=ServerTimeOut,
    summary="Ora del server",
    operation_id="getServerTime",
)
def get_server_time(response: Response) -> ServerTimeOut:
    """Riferimento temporale per i countdown.

    Il client calcola **una volta** l'offset del proprio orologio. Senza questo, chi ha il
    dispositivo avanti di due minuti vede «aperto», clicca e riceve un rifiuto.
    Mai in cache: è l'unica risposta il cui valore è il fatto di essere fresca.
    """
    response.headers["Cache-Control"] = "no-store"

    return ServerTimeOut(server_time=iso_z(drop_service.server_time()) or "")


@router.get(
    "/drops",
    response_model=DropListResponse,
    summary="Elenco dei drop visibili",
    operation_id="listDrops",
)
def list_drops(
    session: SessionDep,
    response: Response,
    status: Annotated[str | None, Query(pattern="^(upcoming|open|past)$")] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> DropListResponse:

    now = drop_service.server_time()
    # Elenco cacheabile: migliaia di persone lo aprono nei minuti prima dell'apertura, ed è
    # il primo picco — prima di quello d'acquisto.
    response.headers["Cache-Control"] = f"public, max-age={settings.DROP_CACHE_TTL_SECONDS}"

    candidates = [
        drop
        for drop in session.exec(select(Drop).order_by(Drop.opens_at.desc())).all()  # type: ignore[attr-defined]
        if drop_service.is_visible(drop, now=now)
    ]

    if status == "upcoming":
        candidates = [d for d in candidates if now < d.opens_at]
    elif status == "open":
        candidates = [
            d for d in candidates if d.opens_at <= now and not drop_service.is_closed(d, now=now)
        ]
    elif status == "past":
        candidates = [d for d in candidates if drop_service.is_closed(d, now=now)]

    total = len(candidates)
    window = candidates[(page - 1) * size : (page - 1) * size + size]

    return DropListResponse(
        items=[drop_service.serialize_drop_list_item(session, d, now=now) for d in window],
        page=page,
        size=size,
        total=total,
        pages=max(1, ceil(total / size)) if total else 0,
        server_time=iso_z(now) or "",
    )


def _visible_drop_or_404(session: SessionDep, slug: str) -> Drop:
    drop = session.exec(select(Drop).where(Drop.slug == slug)).first()
    if drop is None or not drop_service.is_visible(drop):
        raise not_found("Drop", feminine=False, slug=slug)
    return drop


@router.get(
    "/drops/{slug}",
    response_model=None,
    summary="Dettaglio di un drop",
    operation_id="getDropBySlug",
)
def get_drop(
    session: SessionDep,
    response: Response,
    slug: str,
    user: CurrentUserOptional,
) -> object:
    drop = _visible_drop_or_404(session, slug)
    # Con un utente autenticato la risposta è personale (`my_purchased_qty`): non va in
    # cache condivisa, altrimenti un cliente vedrebbe la quota di un altro.
    response.headers["Cache-Control"] = (
        "private, no-store" if user is not None else f"public, max-age={settings.DROP_CACHE_TTL_SECONDS}"
    )
    return drop_service.serialize_drop_detail(session, drop, user=user)


@router.post(
    "/drops/{slug}/notify",
    response_model=DropNotifyOut,
    status_code=201,
    summary="Avvisami quando apre",
    operation_id="subscribeToDrop",
)
def notify_me(
    session: SessionDep,
    slug: str,
    body: DropNotifyIn,
    user: CurrentUserOptional,
) -> DropNotifyOut:
    """Non richiede account: raccogliere l'email prima del drop è metà del marketing.

    Idempotente sulla coppia (drop, email): iscriversi due volte non è un errore da mostrare.
    """
    drop = _visible_drop_or_404(session, slug)
    if drop_service.is_closed(drop):
        raise AppError("DROP_CLOSED", f"«{drop.name}» è concluso.", 409, {"drop_slug": drop.slug})

    email = str(body.email).strip().lower()
    existing = session.exec(
        select(DropSubscriber).where(
            DropSubscriber.drop_id == drop.id, DropSubscriber.email == email
        )
    ).first()
    if existing is None:
        session.add(
            DropSubscriber(
                drop_id=drop.id,
                email=email,
                user_id=user.id if user is not None else None,
            )
        )
        session.commit()
    return DropNotifyOut(subscribed=True)


@router.post(
    "/drops/{slug}/queue",
    response_model=QueueOut,
    summary="Sala d'attesa: posizione e turno",
    operation_id="joinDropQueue",
)
def join_queue(
    session: SessionDep,
    response: Response,
    slug: str,
    user: CurrentUser,
    x_forwarded_for: Annotated[str | None, Header(alias="X-Forwarded-For")] = None,
) -> QueueOut:
    """Posizione stabile e, quando è il turno, il token da mandare in `X-Drop-Admission`.

    Essere in coda **non è un errore**: si risponde 200 con `state: "waiting"`. Un 4xx
    farebbe scattare i retry aggressivi dei client proprio nel momento peggiore.
    """

    drop = _visible_drop_or_404(session, slug)
    response.headers["Cache-Control"] = "private, no-store"

    # Il polling della coda è il traffico più intenso del drop: va limitato, altrimenti
    # sono i nostri stessi client a fare da attacco.
    ip = (x_forwarded_for or "").split(",")[0].strip() or "unknown"
    hits = redis_client.rate_limit_hit(f"rl:queue:{drop.slug}:{ip}:{user.id}", 10)
    if hits is not None and hits > 20:
        raise AppError(
            "RATE_LIMITED",
            "Troppe richieste: la pagina si aggiorna da sola, non serve insistere.",
            429,
            {"retry_after_seconds": 5},
        )

    status = drop_service.queue_status(drop, user)
    if not status.admitted:
        response.headers["Retry-After"] = str(status.retry_after_seconds or 5)
        return QueueOut(
            state="waiting",
            position=status.position,
            ahead=status.ahead,
            eta_seconds=status.eta_seconds,
            retry_after_seconds=status.retry_after_seconds or 5,
        )

    token, expires_at = drop_service.issue_admission_token(drop, user)
    session.commit()
    return QueueOut(
        state="admitted",
        position=status.position,
        ahead=0,
        token=token,
        expires_at=iso_z(expires_at),
    )


@router.get(
    "/drops/{slug}/archive",
    response_model=None,
    summary="Archivio di un drop concluso",
    operation_id="getDropArchive",
)
def get_archive(session: SessionDep, response: Response, slug: str) -> object:
    """Un drop concluso resta consultabile: è memoria del marchio, non merce.

    I pezzi invenduti restano qui, non acquistabili, finché l'amministrazione non decide di
    promuoverli al catalogo permanente.
    """
    drop = _visible_drop_or_404(session, slug)
    response.headers["Cache-Control"] = "public, max-age=60"
    return drop_service.serialize_drop_detail(session, drop)
