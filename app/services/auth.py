"""Sessioni, credenziali e ciclo di vita dell'identità.

Le primitive crittografiche stanno in `app/core/security.py` e **non** vengono
reimplementate qui. Questo modulo contiene solo la logica con stato:

- registrazione e login (senza oracoli di enumerazione utenti);
- emissione della coppia access/refresh;
- **rotazione** del refresh con rilevamento del riuso (furto ⇒ revoca della famiglia);
- revoca singola e massiva;
- anonimizzazione GDPR che conserva gli ordini.

Modello di minaccia coperto qui
-------------------------------
1. *Furto del refresh token*: il refresh è opaco, salvato solo come SHA-256 e usabile
   una volta sola. Se un token già consumato torna indietro, non sappiamo chi sia il
   legittimo proprietario fra i due, quindi revochiamo l'intera `family_id`: il costo
   è un nuovo login, il beneficio è chiudere la sessione all'attaccante.
2. *Enumerazione utenti*: `authenticate` risponde `INVALID_CREDENTIALS` sia per email
   inesistente sia per password errata e nel primo caso esegue comunque un bcrypt
   fittizio, così il tempo di risposta non distingue i due casi.
3. *Brute force*: rate limit a finestra scorrevole per IP **e** per identità.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass

from fastapi import status
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from app.core.config import settings
from app.core.errors import AppError, conflict, unauthenticated
from app.core.security import (
    constant_time_equals,
    create_access_token,
    hash_password,
    hash_refresh_token,
    new_refresh_token,
    refresh_expires_at,
    verify_password,
)
from app.models import Address, User, UserRole, UserSession, utcnow

logger = logging.getLogger("app.auth")

#: Messaggio unico per ogni fallimento di login: nessuna informazione sull'esistenza dell'account.
_GENERIC_CREDENTIALS_MESSAGE = "Email o password non corretti."
_GENERIC_SESSION_MESSAGE = "Sessione non valida o scaduta. Effettua di nuovo l'accesso."

#: Dominio riservato da RFC 6761: non risolve e non può ricevere posta.
ANONYMIZED_EMAIL_DOMAIN = "rimosso.invalid"
ANONYMIZED_NAME = "Utente rimosso"
ANONYMIZED_PLACEHOLDER = "—"


# --- errori ---------------------------------------------------------------------------------


def invalid_credentials() -> AppError:
    return AppError("INVALID_CREDENTIALS", _GENERIC_CREDENTIALS_MESSAGE, status.HTTP_401_UNAUTHORIZED)


def rate_limited(retry_after_seconds: int) -> AppError:
    return AppError(
        "RATE_LIMITED",
        "Troppe richieste. Riprova più tardi.",
        status.HTTP_429_TOO_MANY_REQUESTS,
        {"retry_after_seconds": retry_after_seconds},
    )


# --- rate limit in-process ------------------------------------------------------------------
#
# ATTENZIONE (documentato anche nel report): questo contatore vive nella memoria del
# singolo processo. Con più worker/istanze ogni processo ha la propria finestra, quindi
# il limite effettivo è `limite × numero di processi`. Per un limite globale serve uno
# store condiviso (Redis con INCR + EXPIRE, o un token bucket su Redis).


@dataclass
class SlidingWindowRateLimiter:
    """Finestra scorrevole: teniamo i timestamp dei tentativi e scartiamo i vecchi."""

    limit: int
    window_seconds: int
    name: str = "generic"
    #: Oltre questo numero di chiavi distinte facciamo pulizia (difesa da crescita illimitata).
    max_keys: int = 20_000

    def __post_init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, bucket: deque[float], now: float) -> None:
        cutoff = now - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def check(self, key: str) -> int:
        """Registra un tentativo. Ritorna 0 se consentito, altrimenti i secondi di attesa."""
        if self.limit <= 0:
            return 0
        now = time.monotonic()
        with self._lock:
            if len(self._hits) > self.max_keys:
                self._gc(now)
            bucket = self._hits[key]
            self._prune(bucket, now)
            if len(bucket) >= self.limit:
                return max(1, int(self.window_seconds - (now - bucket[0])) + 1)
            bucket.append(now)
            return 0

    def _gc(self, now: float) -> None:
        cutoff = now - self.window_seconds
        for key in [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]:
            self._hits.pop(key, None)

    def reset(self, key: str | None = None) -> None:
        """Solo per i test e per il seed."""
        with self._lock:
            if key is None:
                self._hits.clear()
            else:
                self._hits.pop(key, None)


login_limiter = SlidingWindowRateLimiter(
    limit=settings.RATE_LIMIT_LOGIN_PER_MINUTE, window_seconds=60, name="login"
)
register_limiter = SlidingWindowRateLimiter(
    limit=settings.RATE_LIMIT_REGISTER_PER_HOUR, window_seconds=3600, name="register"
)


def enforce_rate_limit(limiter: SlidingWindowRateLimiter, *keys: str | None) -> None:
    """Applica il limite su più dimensioni (IP e identità). Solleva `RATE_LIMITED` (429)."""
    worst = 0
    for raw in keys:
        if not raw:
            continue
        retry_after = limiter.check(f"{limiter.name}:{raw}"[:200])
        worst = max(worst, retry_after)
    if worst:
        # Nessuna email nei log: solo il nome del limite (niente PII a livello warning).
        logger.warning("Rate limit superato su %s", limiter.name)
        raise rate_limited(worst)


# --- normalizzazione ------------------------------------------------------------------------


def normalize_email(email: str) -> str:
    """Le email sono salvate e cercate **sempre** in minuscolo, senza spazi ai bordi."""
    return email.strip().lower()[:255]


def get_user_by_email(session: Session, email: str) -> User | None:
    return session.exec(select(User).where(User.email == normalize_email(email))).first()


_dummy_hash: str | None = None
_dummy_lock = threading.Lock()


def _burn_password_time(password: str) -> None:
    """bcrypt fittizio quando l'utente non esiste.

    Senza questo, "email inesistente" risponderebbe in microsecondi e "password errata"
    in ~250 ms: un oracolo temporale per enumerare gli account registrati.
    """
    global _dummy_hash
    if _dummy_hash is None:
        with _dummy_lock:
            if _dummy_hash is None:
                _dummy_hash = hash_password(secrets.token_urlsafe(24))
    verify_password(password, _dummy_hash)


# --- registrazione e login ------------------------------------------------------------------


def register(session: Session, *, email: str, password: str, full_name: str) -> User:
    """Crea un cliente. Solleva `EMAIL_ALREADY_USED` (409) se l'email è già presa."""
    normalized = normalize_email(email)
    if get_user_by_email(session, normalized) is not None:
        raise conflict("EMAIL_ALREADY_USED", "Esiste già un account con questa email.")

    user = User(
        email=normalized,
        password_hash=hash_password(password),
        full_name=full_name.strip()[:160],
        role=UserRole.CUSTOMER,
    )
    session.add(user)
    try:
        session.commit()
    except IntegrityError:
        # Corsa fra due registrazioni simultanee: il vincolo unico è la verità.
        session.rollback()
        raise conflict("EMAIL_ALREADY_USED", "Esiste già un account con questa email.") from None
    logger.info("Nuovo account registrato: %s", user.id)
    return user


def authenticate(session: Session, *, email: str, password: str) -> User:
    """Verifica le credenziali. Solleva sempre `INVALID_CREDENTIALS` (401) in caso di fallimento.

    Account inesistente, disattivato, anonimizzato o password errata sono
    indistinguibili per il chiamante, sia nel messaggio sia nel tempo di risposta.
    """
    user = get_user_by_email(session, email)
    if user is None:
        _burn_password_time(password)
        raise invalid_credentials()
    if not verify_password(password, user.password_hash):
        raise invalid_credentials()
    if not user.is_active or user.anonymized_at is not None:
        raise invalid_credentials()

    user.last_login_at = utcnow()
    session.add(user)
    session.commit()
    return user


# --- sessioni di refresh --------------------------------------------------------------------


def _create_session_row(
    session: Session,
    user: User,
    *,
    family_id: uuid.UUID,
    user_agent: str | None,
    ip: str | None,
) -> tuple[UserSession, str]:
    """Crea la riga `user_sessions` salvando **solo** l'hash del refresh token."""
    plain, token_hash = new_refresh_token()
    row = UserSession(
        user_id=user.id,
        refresh_token_hash=token_hash,
        family_id=family_id,
        user_agent=user_agent[:255] if user_agent else None,
        ip_address=ip[:64] if ip else None,
        expires_at=refresh_expires_at(),
    )
    session.add(row)
    return row, plain


def issue_tokens(
    session: Session,
    user: User,
    *,
    user_agent: str | None = None,
    ip: str | None = None,
    family_id: uuid.UUID | None = None,
) -> tuple[str, int, str]:
    """Emette `(access_token, expires_in, refresh_token_in_chiaro)`.

    `family_id` assente ⇒ nuova famiglia (login/registrazione). Passandolo si continua
    la catena di rotazioni della stessa sessione logica.
    """
    _, plain_refresh = _create_session_row(
        session,
        user,
        family_id=family_id or uuid.uuid4(),
        user_agent=user_agent,
        ip=ip,
    )
    access_token, expires_in = create_access_token(subject=user.id, role=str(user.role))
    session.commit()
    return access_token, expires_in, plain_refresh


def _find_session(
    session: Session, refresh_token: str, *, for_update: bool = False
) -> UserSession | None:
    """Lookup per hash. `for_update` serializza le rotazioni concorrenti.

    Senza il lock, due richieste simultanee con lo **stesso** refresh leggerebbero
    entrambe `revoked_at IS NULL` e ruoterebbero entrambe, lasciando due sessioni vive
    nella famiglia e mancando il rilevamento del riuso. Con `SELECT ... FOR UPDATE` la
    seconda aspetta, poi vede il token già consumato e fa cadere la famiglia.
    """
    token_hash = hash_refresh_token(refresh_token)
    statement = select(UserSession).where(UserSession.refresh_token_hash == token_hash)
    if for_update:
        statement = statement.with_for_update()
    return session.exec(statement).first()


def _revoke_family(session: Session, family_id: uuid.UUID) -> int:
    """Revoca ogni sessione viva della famiglia. Ritorna quante ne ha chiuse."""
    rows = session.exec(select(UserSession).where(UserSession.family_id == family_id)).all()
    now = utcnow()
    revoked = 0
    for row in rows:
        if row.revoked_at is None:
            row.revoked_at = now
            session.add(row)
            revoked += 1
    return revoked


def rotate_refresh(
    session: Session,
    refresh_token: str,
    *,
    user_agent: str | None = None,
    ip: str | None = None,
) -> tuple[User, str, int, str]:
    """Consuma il refresh ed emette la coppia successiva.

    Ritorna `(user, access_token, expires_in, nuovo_refresh_in_chiaro)`.

    Il vecchio refresh viene revocato e collegato al nuovo con `replaced_by_id`.
    Il riuso di un token **già consumato** è trattato come furto: revoca dell'intera
    famiglia, log dell'evento e `UNAUTHENTICATED` (401).
    """
    if not refresh_token:
        raise unauthenticated(_GENERIC_SESSION_MESSAGE)

    row = _find_session(session, refresh_token, for_update=True)
    if row is None:
        # Token mai emesso o famiglia già ripulita: nessun dettaglio verso il client.
        raise unauthenticated(_GENERIC_SESSION_MESSAGE)

    if row.revoked_at is not None or row.replaced_by_id is not None:
        revoked = _revoke_family(session, row.family_id)
        session.commit()
        logger.warning(
            "Riuso di refresh token rilevato: famiglia %s revocata (%d sessioni chiuse), utente %s",
            row.family_id,
            revoked,
            row.user_id,
        )
        raise unauthenticated(_GENERIC_SESSION_MESSAGE)

    if row.expires_at <= utcnow():
        row.revoked_at = utcnow()
        session.add(row)
        session.commit()
        raise unauthenticated(_GENERIC_SESSION_MESSAGE)

    user = session.get(User, row.user_id)
    if user is None or not user.is_active or user.anonymized_at is not None:
        _revoke_family(session, row.family_id)
        session.commit()
        raise unauthenticated(_GENERIC_SESSION_MESSAGE)

    new_row, plain_refresh = _create_session_row(
        session,
        user,
        family_id=row.family_id,
        user_agent=user_agent,
        ip=ip,
    )
    session.flush()  # serve l'id della nuova riga per il collegamento
    row.revoked_at = utcnow()
    row.replaced_by_id = new_row.id
    session.add(row)

    access_token, expires_in = create_access_token(subject=user.id, role=str(user.role))
    session.commit()
    return user, access_token, expires_in, plain_refresh


def revoke_session(session: Session, refresh_token: str) -> None:
    """Logout: chiude la sessione corrispondente. Idempotente e silenzioso.

    Non segnala se il token non esiste: un logout deve rispondere 204 in ogni caso e
    non deve confermare la validità di un token a chi lo prova.
    """
    if not refresh_token:
        return
    row = _find_session(session, refresh_token)
    if row is None:
        return
    if row.revoked_at is None:
        row.revoked_at = utcnow()
        session.add(row)
        session.commit()


def _live_sessions(session: Session, user: User) -> list[UserSession]:
    return list(
        session.exec(
            select(UserSession).where(
                UserSession.user_id == user.id, col(UserSession.revoked_at).is_(None)
            )
        ).all()
    )


def _revoke_rows(session: Session, rows: list[UserSession]) -> int:
    now = utcnow()
    for row in rows:
        row.revoked_at = now
        session.add(row)
    return len(rows)


def revoke_all(session: Session, user: User) -> int:
    """Logout da tutti i dispositivi. Ritorna il numero di sessioni chiuse."""
    revoked = _revoke_rows(session, _live_sessions(session, user))
    if revoked:
        session.commit()
    return revoked


def revoke_all_except(session: Session, user: User, *, keep_refresh_token: str | None) -> int:
    """Come `revoke_all` ma preserva la sessione corrente (cambio password)."""
    keep_hash = hash_refresh_token(keep_refresh_token) if keep_refresh_token else None
    rows = [
        row
        for row in _live_sessions(session, user)
        if not (keep_hash and constant_time_equals(row.refresh_token_hash, keep_hash))
    ]
    revoked = _revoke_rows(session, rows)
    if revoked:
        session.commit()
    return revoked


# --- password -------------------------------------------------------------------------------


def change_password(session: Session, user: User, *, current_password: str, new_password: str) -> None:
    """Solleva `INVALID_CREDENTIALS` (401) se la password attuale non combacia."""
    if not verify_password(current_password, user.password_hash):
        raise invalid_credentials()
    user.password_hash = hash_password(new_password)
    session.add(user)
    session.commit()
    logger.info("Password aggiornata per l'utente %s", user.id)


def change_email(session: Session, user: User, *, email: str) -> User:
    """Cambio email con vincolo di unicità. Solleva `EMAIL_ALREADY_USED` (409)."""
    normalized = normalize_email(email)
    if normalized == user.email:
        return user
    existing = get_user_by_email(session, normalized)
    if existing is not None and existing.id != user.id:
        raise conflict("EMAIL_ALREADY_USED", "Esiste già un account con questa email.")
    user.email = normalized
    session.add(user)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise conflict("EMAIL_ALREADY_USED", "Esiste già un account con questa email.") from None
    return user


# --- GDPR -----------------------------------------------------------------------------------


def anonymize_user(session: Session, user: User) -> None:
    """Cancellazione dell'account per GDPR art. 17, **conservando gli ordini**.

    Gli ordini restano intatti (obbligo di conservazione fiscale decennale, DPR 633/72):
    l'email e l'indirizzo congelati sull'ordine sono documenti contabili, non profilo utente.
    Qui si svuota solo il profilo: identificativi personali sostituiti, password resa
    inutilizzabile, indirizzi in rubrica anonimizzati, tutte le sessioni revocate.
    """
    user.email = f"anonimo+{uuid.uuid4().hex}@{ANONYMIZED_EMAIL_DOMAIN}"
    user.full_name = ANONYMIZED_NAME
    user.phone = None
    # Password casuale mai comunicata: l'hash resta valido come formato ma non è più usabile.
    user.password_hash = hash_password(secrets.token_urlsafe(32))
    user.is_active = False
    user.anonymized_at = utcnow()
    user.last_login_at = None
    session.add(user)

    addresses = session.exec(select(Address).where(Address.user_id == user.id)).all()
    for address in addresses:
        address.first_name = ANONYMIZED_PLACEHOLDER
        address.last_name = ANONYMIZED_PLACEHOLDER
        address.company = None
        address.line1 = ANONYMIZED_PLACEHOLDER
        address.line2 = None
        address.city = ANONYMIZED_PLACEHOLDER
        address.province = "XX"
        address.postal_code = "00000"
        address.phone = None
        address.is_default_shipping = False
        address.is_default_billing = False
        session.add(address)

    _revoke_rows(session, _live_sessions(session, user))
    session.commit()
    logger.info(
        "Account anonimizzato (GDPR): utente %s, %d indirizzi ripuliti, ordini conservati",
        user.id,
        len(addresses),
    )
