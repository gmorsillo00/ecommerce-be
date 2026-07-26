"""Prezzi, coupon, spedizione, totali.

Modulo **autorevole** per il denaro: le formule sono quelle di `docs/API_CONTRACT.md § 9`
e non esistono altrove. Tutto è intero in centesimi, tutte le aliquote e le percentuali
sono in basis point (2200 = 22%).

Invarianti difese qui:

1. il prezzo si rilegge **sempre** dal catalogo (`variants.price_cents`): il client manda
   soltanto `variant_id` e `qty`;
2. `total_cents == subtotal_cents - discount_cents + shipping_cents`, **sempre**
   (verificata in `Totals.__post_init__`: se salta è un bug bloccante, non un warning);
3. l'IVA è **scorporata** dal prezzo al pubblico e arrotondata **una volta per riga**,
   quindi `tax_cents` è una somma di interi;
4. la soglia di spedizione gratuita si valuta sul subtotale **dopo** lo sconto.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import status
from sqlalchemy.orm import selectinload
from sqlmodel import Session, func, select

from app.core.config import settings
from app.core.errors import AppError, not_found, validation
from app.core.money import apply_bp, tax_from_gross
from app.models import (
    Coupon,
    CouponKind,
    Order,
    OrderStatus,
    ShippingMethod,
    StoreSetting,
    Variant,
    utcnow,
)

#: Quantità massima per singola riga (API_CONTRACT § 4: `qty` 1..99).
MAX_LINE_QTY = 99


# --- configurazione del negozio -------------------------------------------------------------


@dataclass(frozen=True)
class StoreConfig:
    """Parametri commerciali effettivi: DB (`store_settings`) con fallback su `settings`."""

    store_name: str
    currency: str
    shipping_flat_cents: int
    shipping_express_cents: int
    free_shipping_threshold_cents: int
    default_tax_rate_bp: int
    support_email: str

    def shipping_price_cents(self, method: ShippingMethod) -> int:
        """Prezzo di listino del metodo scelto, **prima** della soglia di gratuità."""
        if method == ShippingMethod.EXPRESS:
            return self.shipping_express_cents
        return self.shipping_flat_cents


def store_config(session: Session) -> StoreConfig:
    """Legge `store_settings` con fallback su `settings` (spedizione, soglia, aliquota)."""
    overrides: dict[str, object] = {
        row.key: row.value for row in session.exec(select(StoreSetting)).all()
    }

    def as_str(key: str, fallback: str) -> str:
        raw = overrides.get(key)
        return str(raw) if raw is not None else fallback

    def as_int(key: str, fallback: int) -> int:
        raw = overrides.get(key)
        if raw is None:
            return fallback
        try:
            return int(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return fallback

    return StoreConfig(
        store_name=as_str("store_name", settings.STORE_NAME),
        currency=as_str("currency", settings.CURRENCY),
        shipping_flat_cents=as_int("shipping_flat_cents", settings.SHIPPING_FLAT_CENTS),
        shipping_express_cents=as_int("shipping_express_cents", settings.SHIPPING_EXPRESS_CENTS),
        free_shipping_threshold_cents=as_int(
            "free_shipping_threshold_cents", settings.FREE_SHIPPING_THRESHOLD_CENTS
        ),
        default_tax_rate_bp=as_int("default_tax_rate_bp", settings.DEFAULT_TAX_RATE_BP),
        support_email=as_str("support_email", settings.SUPPORT_EMAIL),
    )


# --- righe prezzate -------------------------------------------------------------------------


@dataclass(frozen=True)
class PricedLine:
    """Riga valorizzata con i prezzi **riletti dal catalogo**."""

    variant_id: uuid.UUID
    variant: Variant  # caricata, con .product
    qty: int
    unit_price_cents: int
    line_total_cents: int  # unit_price * qty
    line_tax_cents: int  # IVA scorporata
    tax_rate_bp: int


@dataclass(frozen=True)
class Totals:
    """Totali del carrello/ordine. Vedi API_CONTRACT § 9."""

    subtotal_cents: int
    discount_cents: int
    shipping_cents: int
    tax_cents: int
    total_cents: int
    free_shipping_missing_cents: int
    currency: str = "EUR"

    def __post_init__(self) -> None:
        # L'errore di quadratura è un bug bloccante: meglio esplodere in test/CI che
        # incassare un importo diverso da quello mostrato al cliente.
        expected = self.subtotal_cents - self.discount_cents + self.shipping_cents
        if self.total_cents != expected:
            raise ValueError(
                "totale non quadrato: "
                f"{self.total_cents} != {self.subtotal_cents} - {self.discount_cents} "
                f"+ {self.shipping_cents} ({expected})"
            )
        if self.discount_cents < 0 or self.shipping_cents < 0 or self.total_cents < 0:
            raise ValueError("importi negativi nei totali")


def price_lines(session: Session, items: Sequence[tuple[uuid.UUID, int]]) -> list[PricedLine]:
    """Rilegge i prezzi dal catalogo. Solleva NOT_FOUND se una variante non è vendibile.

    L'ordine di `items` è preservato. Le quantità non vengono sommate: una riga in
    ingresso resta una riga in uscita (il carrello garantisce già l'unicità per variante).
    """
    if not items:
        return []

    for _, qty in items:
        if qty < 1:
            raise validation("Quantità non valida.", fields={"qty": "deve essere ≥ 1"})

    ids = {vid for vid, _ in items}
    rows = session.exec(
        select(Variant)
        .where(Variant.id.in_(ids))  # type: ignore[attr-defined]
        .options(selectinload(Variant.product))  # type: ignore[arg-type]
    ).all()
    by_id: dict[uuid.UUID, Variant] = {v.id: v for v in rows}

    lines: list[PricedLine] = []
    for variant_id, qty in items:
        variant = by_id.get(variant_id)
        if variant is None or not variant.is_active:
            raise not_found("Variante", variant_id=str(variant_id))
        product = variant.product
        if product is None or not product.is_active:
            raise not_found("Variante", variant_id=str(variant_id))

        unit = int(variant.price_cents)
        line_total = unit * qty
        rate_bp = int(product.tax_rate_bp)
        lines.append(
            PricedLine(
                variant_id=variant.id,
                variant=variant,
                qty=qty,
                unit_price_cents=unit,
                line_total_cents=line_total,
                # arrotondamento una sola volta, sul totale di riga
                line_tax_cents=tax_from_gross(line_total, rate_bp),
                tax_rate_bp=rate_bp,
            )
        )
    return lines


# --- coupon ---------------------------------------------------------------------------------


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def normalize_coupon_code(code: str) -> str:
    """I codici sono salvati sempre in MAIUSCOLO e senza spazi."""
    return code.strip().upper()


def _coupon_invalid(code: str, reason: str, message: str, **extra: object) -> AppError:
    """COUPON_INVALID (409) con il motivo in `details.reason`.

    Costruito a mano e non con `conflict()`: quella scorciatoia ha già un parametro
    posizionale chiamato `code` (il codice d'errore) e i dettagli finirebbero in collisione.
    """
    details: dict[str, object] = {"coupon_code": code, "reason": reason}
    details.update(extra)
    return AppError("COUPON_INVALID", message, status.HTTP_409_CONFLICT, details)


def find_coupon(session: Session, code: str) -> Coupon | None:
    normalized = normalize_coupon_code(code)
    if not normalized:
        return None
    return session.exec(select(Coupon).where(Coupon.code == normalized)).first()


def _customer_usage_count(session: Session, coupon: Coupon, user_id: uuid.UUID) -> int:
    """Quante volte questo cliente ha già *usato* il coupon.

    Gli ordini annullati non consumano il coupon; tutto il resto (compreso
    `pending_payment`) sì, altrimenti basterebbe aprire N checkout per aggirare il limite.
    """
    stmt = (
        select(func.count())
        .select_from(Order)
        .where(
            Order.user_id == user_id,
            Order.coupon_code == coupon.code,
            Order.status != OrderStatus.CANCELLED,
        )
    )
    return int(session.exec(stmt).one() or 0)


def validate_coupon(
    session: Session,
    code: str,
    *,
    subtotal_cents: int,
    user_id: uuid.UUID | None = None,
) -> Coupon:
    """Coupon applicabile o `COUPON_INVALID` (409) con il motivo nei `details`.

    Motivi possibili in `details.reason`: `not_found`, `inactive`, `not_yet_valid`,
    `expired`, `min_subtotal`, `usage_limit_reached`, `per_customer_limit_reached`.
    """
    normalized = normalize_coupon_code(code)
    coupon = find_coupon(session, normalized)
    if coupon is None:
        raise _coupon_invalid(normalized, "not_found", "Codice sconto non valido.")
    if not coupon.is_active:
        raise _coupon_invalid(coupon.code, "inactive", "Codice sconto non più attivo.")

    now = utcnow()
    if coupon.starts_at is not None and _as_utc(coupon.starts_at) > now:
        raise _coupon_invalid(
            coupon.code,
            "not_yet_valid",
            "Codice sconto non ancora valido.",
            starts_at=_as_utc(coupon.starts_at).isoformat().replace("+00:00", "Z"),
        )
    if coupon.ends_at is not None and _as_utc(coupon.ends_at) <= now:
        raise _coupon_invalid(
            coupon.code,
            "expired",
            "Codice sconto scaduto.",
            ends_at=_as_utc(coupon.ends_at).isoformat().replace("+00:00", "Z"),
        )
    if subtotal_cents < int(coupon.min_subtotal_cents or 0):
        raise _coupon_invalid(
            coupon.code,
            "min_subtotal",
            "Il codice richiede un importo minimo più alto.",
            min_subtotal_cents=int(coupon.min_subtotal_cents or 0),
            subtotal_cents=subtotal_cents,
        )
    if coupon.usage_limit is not None and int(coupon.used_count) >= int(coupon.usage_limit):
        raise _coupon_invalid(
            coupon.code, "usage_limit_reached", "Codice sconto esaurito.",
            usage_limit=int(coupon.usage_limit),
        )
    if coupon.per_customer_limit is not None and user_id is not None:
        used = _customer_usage_count(session, coupon, user_id)
        if used >= int(coupon.per_customer_limit):
            raise _coupon_invalid(
                coupon.code,
                "per_customer_limit_reached",
                "Codice sconto già utilizzato.",
                per_customer_limit=int(coupon.per_customer_limit),
                used=used,
            )
    return coupon


def coupon_discount_cents(coupon: Coupon, subtotal_cents: int) -> int:
    """Sconto in centesimi secondo API_CONTRACT § 9. Mai negativo, mai > subtotale."""
    if subtotal_cents <= 0:
        return 0
    if coupon.kind == CouponKind.PERCENT:
        discount = apply_bp(subtotal_cents, int(coupon.value))
        if coupon.max_discount_cents is not None:
            discount = min(discount, int(coupon.max_discount_cents))
    elif coupon.kind == CouponKind.FIXED:
        discount = int(coupon.value)
    else:  # FREE_SHIPPING: non toglie nulla dal subtotale, azzera la spedizione
        discount = 0
    return max(0, min(discount, subtotal_cents))


def coupon_label(coupon: Coupon) -> str:
    """Etichetta mostrata nel carrello; fallback generato se il coupon non ne ha una."""
    if coupon.label:
        return coupon.label
    if coupon.kind == CouponKind.PERCENT:
        pct = int(coupon.value) / 100
        text = f"{pct:.2f}".rstrip("0").rstrip(".").replace(".", ",")
        return f"Sconto {text}%"
    if coupon.kind == CouponKind.FIXED:
        from app.core.money import format_eur  # import locale: evita cicli inutili

        return f"Sconto {format_eur(int(coupon.value))}"
    return "Spedizione gratuita"


# --- totali ---------------------------------------------------------------------------------


def compute_totals(
    session: Session,
    lines: Sequence[PricedLine],
    *,
    coupon_code: str | None = None,
    shipping_method: ShippingMethod = ShippingMethod.STANDARD,
    user_id: uuid.UUID | None = None,
) -> tuple[Totals, Coupon | None]:
    """Applica coupon e spedizione secondo API_CONTRACT § 9.

    Se il coupon non è valido solleva COUPON_INVALID.
    """
    cfg = store_config(session)

    subtotal = sum(line.line_total_cents for line in lines)
    tax = sum(line.line_tax_cents for line in lines)

    coupon: Coupon | None = None
    discount = 0
    if coupon_code:
        coupon = validate_coupon(session, coupon_code, subtotal_cents=subtotal, user_id=user_id)
        discount = coupon_discount_cents(coupon, subtotal)

    net = subtotal - discount
    threshold = cfg.free_shipping_threshold_cents

    if not lines:
        # Carrello vuoto: nessuna spedizione da pagare (scelta deliberata, il contratto
        # non copre il caso; senza questa riga un carrello vuoto costerebbe 5,90 €).
        shipping = 0
    else:
        free_by_coupon = coupon is not None and coupon.kind == CouponKind.FREE_SHIPPING
        free_by_threshold = threshold > 0 and net >= threshold
        shipping = (
            0
            if (free_by_coupon or free_by_threshold)
            else cfg.shipping_price_cents(shipping_method)
        )

    # «0 se già gratuita»: quando la spedizione non si paga non manca nulla alla soglia.
    missing = 0 if shipping == 0 else max(0, threshold - net)

    totals = Totals(
        subtotal_cents=subtotal,
        discount_cents=discount,
        shipping_cents=shipping,
        tax_cents=tax,
        total_cents=subtotal - discount + shipping,
        free_shipping_missing_cents=missing,
        currency=cfg.currency,
    )
    return totals, coupon
