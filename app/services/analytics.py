"""Analytics e servizi del back-office (statistiche, ordini, catalogo, clienti).

Questo è il modulo di dominio della sezione admin: i router in `app/api/v1/admin_*.py`
non fanno query. Le firme dichiarate in `docs/INTERNAL_CONTRACT.md` (`overview`,
`revenue_series`, `top_products`, `order_status_breakdown`, `customers_stats`) sono
rispettate; il resto sono funzioni operative per le tabelle di lavoro.

## Definizioni dei KPI (queste, non altre)

| KPI | Formula |
|---|---|
| `gross_revenue_cents` | `Σ orders.total_cents` sugli ordini in `REVENUE_STATUSES` |
| `refunds_cents` | `Σ refunds.amount_cents` con `status = succeeded` creati nel periodo |
| `net_revenue_cents` | `gross_revenue_cents − refunds_cents` |
| `orders_count` | conteggio degli stessi ordini di `gross_revenue_cents` |
| `aov_cents` | `gross / orders`, half-up, `0` se `orders = 0` |
| `items_sold` | `Σ order_items.qty` sugli stessi ordini |
| `conversion_rate_pct` | `carrelli convertiti / carrelli creati nel periodo × 100` (0–100 per costruzione) |
| `new_customers` | clienti il cui **primo** ordine valido cade nel periodo |
| `returning_customers` | clienti con ordine valido nel periodo **e** almeno uno precedente |
| `avg_ltv_cents` | incasso *lifetime* dei clienti attivi nel periodo / numero di quei clienti |
| `*_delta_pct` | `(cur − prev) / prev × 100` sul periodo precedente di pari durata, `None` se `prev = 0` |

Scelte dichiarate (le ambiguità risolte una volta per tutte):

1. **Data dell'ordine** = `COALESCE(placed_at, created_at)`, la stessa che il contratto
   espone come `placed_at`. Non `paid_at`: il periodo è quello in cui l'ordine è stato
   piazzato, così la serie temporale e l'elenco ordini raccontano la stessa storia.
2. **Fuso**: ogni raggruppamento per giorno/ora/mese avviene `AT TIME ZONE 'Europe/Rome'`.
   Aggregare in UTC sposterebbe gli incassi serali sul giorno dopo.
3. **Range** `[from, to)`: inclusivo a sinistra, esclusivo a destra. Default: gli ultimi
   30 giorni **inclusi quelli di oggi** (`to = domani`), perché una dashboard che non
   mostra le vendite di oggi non serve a niente.
4. `pending_orders`, `to_ship_orders`, `low_stock_count` sono **istantanee di adesso**,
   non filtrate per periodo: sono liste di lavoro, e un ordine da spedire va spedito
   anche se è arrivato il mese scorso.
5. **Ricavo per prodotto** = `Σ order_items.line_total_cents`: nessuna ripartizione di
   sconti e spedizione sulle righe (sarebbe una convenzione arbitraria).
6. `total_stock` dell'elenco prodotti è la giacenza **fisica** (`Σ stock_on_hand`),
   riservazioni incluse; la disponibilità vendibile è `stock_on_hand − stock_reserved`.

Tutto è aggregato in SQL: nessuna metrica calcolata scorrendo gli ordini in Python.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import unicodedata
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import selectinload
from sqlmodel import Session, func, select

from app.core.config import settings
from app.core.errors import conflict, not_found, validation
from app.core.money import csv_amount, div_round_half_up
from app.db.session import session_scope
from app.models import (
    REVENUE_STATUSES,
    Address,
    Category,
    Order,
    OrderStatus,
    Product,
    ProductImage,
    User,
    UserRole,
    Variant,
    utcnow,
)
from app.schemas.admin import (
    AdminCustomerDetailOut,
    AdminCustomerListItemOut,
    AdminOrderListItemOut,
    AdminOrderSummaryOut,
    AdminProductCreate,
    AdminProductListItemOut,
    AdminProductUpdate,
    AdminVariantInput,
    CustomersStatsOut,
    LowStockItemOut,
    OverviewOut,
    PeriodOut,
    SeriesOut,
    SeriesPointOut,
    StatusBucketOut,
    TopCustomerOut,
    TopProductOut,
)
from app.schemas.auth import UserPublic, serialize_address
from app.schemas.catalog import ProductDetailOut, VariantOut
from app.services import catalog as catalog_service
from app.services import orders as orders_service

logger = logging.getLogger("app.analytics")

STORE_TZ = ZoneInfo(settings.TZ_STORE)

#: Finestra di default: ultimi 30 giorni, oggi incluso.
DEFAULT_WINDOW_DAYS = 30

#: Oltre questo numero di bucket la granularità richiesta viene ignorata (si torna
#: all'automatica): 20.000 punti non sono un grafico, sono un denial of service.
MAX_SERIES_POINTS = 2_000

#: Stati che contano come incasso, come stringhe per i parametri SQL.
REVENUE_STATUS_VALUES: list[str] = [str(s) for s in REVENUE_STATUSES]

#: Ordine logico (non alfabetico) con cui la UI mostra gli stati.
STATUS_ORDER: tuple[OrderStatus, ...] = (
    OrderStatus.PENDING_PAYMENT,
    OrderStatus.PAYMENT_FAILED,
    OrderStatus.PAID,
    OrderStatus.PROCESSING,
    OrderStatus.SHIPPED,
    OrderStatus.DELIVERED,
    OrderStatus.PARTIALLY_REFUNDED,
    OrderStatus.REFUNDED,
    OrderStatus.CANCELLED,
)

#: Stati «da evadere»: merce ancora in casa.
TO_SHIP_STATUSES: tuple[str, ...] = (str(OrderStatus.PAID), str(OrderStatus.PROCESSING))

#: Data dell'ordine usata da **tutte** le aggregazioni (vedi scelta 1).
_ORDER_TS = "COALESCE(o.placed_at, o.created_at)"

#: Chiave cliente: l'account se c'è, altrimenti l'email dell'ordine da ospite.
_CUSTOMER_KEY = "COALESCE(o.user_id::text, lower(o.email))"

_TRUNC_UNIT: dict[str, str] = {"hour": "hour", "day": "day", "month": "month"}
_STEP: dict[str, str] = {"hour": "1 hour", "day": "1 day", "month": "1 month"}
_BUCKET_FORMAT: dict[str, str] = {"hour": "%Y-%m-%dT%H:00", "day": "%Y-%m-%d", "month": "%Y-%m"}


# --- periodo --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Period:
    """Intervallo `[date_from, date_to)` in ora del negozio, con la sua granularità."""

    date_from: date
    date_to: date
    granularity: str

    @property
    def span(self) -> timedelta:
        return self.date_to - self.date_from

    @property
    def days(self) -> int:
        return self.span.days

    @property
    def start(self) -> datetime:
        """Istante UTC della mezzanotte locale di `date_from`."""
        return datetime.combine(self.date_from, time.min, tzinfo=STORE_TZ).astimezone(UTC)

    @property
    def end(self) -> datetime:
        """Istante UTC della mezzanotte locale di `date_to` (**escluso**)."""
        return datetime.combine(self.date_to, time.min, tzinfo=STORE_TZ).astimezone(UTC)

    def previous(self) -> Period:
        """Periodo immediatamente precedente di **pari durata**."""
        return Period(self.date_from - self.span, self.date_from, self.granularity)

    def as_dto(self) -> PeriodOut:
        return PeriodOut(date_from=self.date_from, date_to=self.date_to, granularity=self.granularity)

    def sql_params(self) -> dict[str, Any]:
        return {"start": self.start, "end": self.end, "statuses": REVENUE_STATUS_VALUES}


def today_store() -> date:
    """Oggi nel fuso del negozio (non in UTC: a mezzanotte e mezza sarebbe ieri)."""
    return datetime.now(STORE_TZ).date()


def auto_granularity(days: int) -> str:
    """`hour` se il range è ≤ 2 giorni, `month` se ≥ 6 mesi, altrimenti `day`."""
    if days <= 2:
        return "hour"
    if days >= 180:
        return "month"
    return "day"


def _estimated_points(days: int, granularity: str) -> int:
    if granularity == "hour":
        return days * 24
    if granularity == "month":
        return max(1, days // 28)
    return days


def resolve_period(
    date_from: date | None = None,
    date_to: date | None = None,
    granularity: str | None = None,
) -> Period:
    """Normalizza i parametri di periodo (default: ultimi 30 giorni, oggi incluso).

    Solleva `VALIDATION_ERROR` se `to` non è successivo a `from`.
    """
    if date_to is None:
        date_to = today_store() + timedelta(days=1)
    if date_from is None:
        date_from = date_to - timedelta(days=DEFAULT_WINDOW_DAYS)
    if date_to <= date_from:
        raise validation(
            "Il parametro «to» deve essere successivo a «from» (intervallo [from, to)).",
            fields={"from": str(date_from), "to": str(date_to)},
        )
    days = (date_to - date_from).days
    chosen = granularity if granularity in _TRUNC_UNIT else auto_granularity(days)
    if _estimated_points(days, chosen) > MAX_SERIES_POINTS:
        logger.info(
            "Granularità «%s» troppo fitta per %d giorni: uso quella automatica", chosen, days
        )
        chosen = auto_granularity(days)
    return Period(date_from, date_to, chosen)


# --- overview -------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Metrics:
    """Numeri di un singolo periodo, tutti da una sola query."""

    gross_revenue_cents: int
    orders_count: int
    items_sold: int
    refunds_cents: int

    @property
    def aov_cents(self) -> int:
        if self.orders_count <= 0:
            return 0
        return div_round_half_up(self.gross_revenue_cents, self.orders_count)


_METRICS_SQL = text(
    f"""
    SELECT
        COALESCE(SUM(o.total_cents), 0)::bigint AS gross_revenue_cents,
        COUNT(*)::bigint                        AS orders_count,
        COALESCE(SUM(
            (SELECT COALESCE(SUM(i.qty), 0) FROM order_items i WHERE i.order_id = o.id)
        ), 0)::bigint                           AS items_sold
    FROM orders o
    WHERE o.status = ANY(:statuses)
      AND {_ORDER_TS} >= :start
      AND {_ORDER_TS} <  :end
    """
)

_REFUNDS_SQL = text(
    """
    SELECT COALESCE(SUM(r.amount_cents), 0)::bigint AS refunds_cents
    FROM refunds r
    WHERE r.status = 'succeeded'
      AND r.created_at >= :start
      AND r.created_at <  :end
    """
)

_CUSTOMER_SPLIT_SQL = text(
    f"""
    WITH valid AS (
        SELECT {_CUSTOMER_KEY} AS ckey, {_ORDER_TS} AS ts, o.total_cents
        FROM orders o
        WHERE o.status = ANY(:statuses)
    ),
    active AS (
        SELECT DISTINCT ckey FROM valid WHERE ts >= :start AND ts < :end
    ),
    lifetime AS (
        SELECT ckey, MIN(ts) AS first_ts, SUM(total_cents) AS ltv_cents
        FROM valid GROUP BY ckey
    )
    SELECT
        COUNT(*) FILTER (WHERE l.first_ts >= :start)::bigint AS new_customers,
        COUNT(*) FILTER (WHERE l.first_ts <  :start)::bigint AS returning_customers,
        COUNT(*)::bigint                                     AS active_customers,
        COALESCE(SUM(l.ltv_cents), 0)::bigint                AS lifetime_cents
    FROM active a JOIN lifetime l ON l.ckey = a.ckey
    """
)

_CARTS_SQL = text(
    """
    -- Conversione carrello = carrelli convertiti / carrelli creati, entrambi nel periodo.
    -- NON «ordini / carrelli»: gli ordini dello storico dimostrativo non hanno un carrello
    -- associato, quindi quel rapporto superava il 100% (visto in dashboard: 138,9%).
    -- Con questa definizione il numeratore è un sottoinsieme del denominatore, quindi il
    -- valore è per costruzione fra 0 e 100 e misura ciò che dice di misurare.
    SELECT
        COUNT(*)::bigint AS carts,
        COUNT(*) FILTER (WHERE c.converted_order_id IS NOT NULL)::bigint AS converted
    FROM carts c
    WHERE c.created_at >= :start AND c.created_at < :end
    """
)

_SNAPSHOT_SQL = text(
    """
    SELECT
        (SELECT COUNT(*) FROM orders o WHERE o.status = 'pending_payment')::bigint AS pending_orders,
        (SELECT COUNT(*) FROM orders o WHERE o.status = ANY(:to_ship))::bigint     AS to_ship_orders,
        (SELECT COUNT(*)
           FROM variants v JOIN products p ON p.id = v.product_id
          WHERE v.is_active AND p.is_active
            AND (v.stock_on_hand - v.stock_reserved) <= v.low_stock_threshold)::bigint AS low_stock_count
    """
)


def _metrics(session: Session, period: Period) -> _Metrics:
    params = period.sql_params()
    row = session.execute(_METRICS_SQL, params).mappings().one()
    refunds = session.execute(_REFUNDS_SQL, {"start": params["start"], "end": params["end"]}).scalar_one()
    return _Metrics(
        gross_revenue_cents=int(row["gross_revenue_cents"]),
        orders_count=int(row["orders_count"]),
        items_sold=int(row["items_sold"]),
        refunds_cents=int(refunds or 0),
    )


def delta_pct(current: int | float, previous: int | float) -> float | None:
    """Variazione percentuale con **una** cifra decimale. `None` se il precedente è 0."""
    if not previous:
        return None
    return round((float(current) - float(previous)) / float(previous) * 100.0, 1)


def overview(session: Session, *, date_from: date | None = None, date_to: date | None = None) -> OverviewOut:
    """KPI di testa della dashboard, con confronto sul periodo precedente."""
    period = resolve_period(date_from, date_to)
    current = _metrics(session, period)
    previous = _metrics(session, period.previous())

    params = period.sql_params()
    split = session.execute(_CUSTOMER_SPLIT_SQL, params).mappings().one()
    carts_row = session.execute(
        _CARTS_SQL, {"start": params["start"], "end": params["end"]}
    ).mappings().one()
    carts = int(carts_row["carts"] or 0)
    carts_converted = int(carts_row["converted"] or 0)
    snapshot = session.execute(_SNAPSHOT_SQL, {"to_ship": list(TO_SHIP_STATUSES)}).mappings().one()

    return OverviewOut(
        period=period.as_dto(),
        currency=settings.CURRENCY,
        gross_revenue_cents=current.gross_revenue_cents,
        gross_revenue_delta_pct=delta_pct(current.gross_revenue_cents, previous.gross_revenue_cents),
        net_revenue_cents=current.gross_revenue_cents - current.refunds_cents,
        orders_count=current.orders_count,
        orders_count_delta_pct=delta_pct(current.orders_count, previous.orders_count),
        aov_cents=current.aov_cents,
        aov_delta_pct=delta_pct(current.aov_cents, previous.aov_cents),
        items_sold=current.items_sold,
        items_sold_delta_pct=delta_pct(current.items_sold, previous.items_sold),
        pending_orders=int(snapshot["pending_orders"]),
        to_ship_orders=int(snapshot["to_ship_orders"]),
        refunds_cents=current.refunds_cents,
        new_customers=int(split["new_customers"]),
        returning_customers=int(split["returning_customers"]),
        conversion_rate_pct=round(carts_converted / carts * 100.0, 2) if carts else 0.0,
        low_stock_count=int(snapshot["low_stock_count"]),
    )


# --- serie temporale ------------------------------------------------------------------------


_SERIES_SQL = text(
    f"""
    WITH bounds AS (
        SELECT date_trunc(:unit, (CAST(:start AS timestamptz) AT TIME ZONE :tz)) AS lo,
               date_trunc(:unit, (CAST(:end AS timestamptz) AT TIME ZONE :tz)
                                 - interval '1 microsecond') AS hi
    ),
    buckets AS (
        SELECT gs AS bucket
        FROM bounds, generate_series(bounds.lo, bounds.hi, CAST(:step AS interval)) AS gs
    ),
    agg AS (
        SELECT date_trunc(:unit, ({_ORDER_TS} AT TIME ZONE :tz)) AS bucket,
               SUM(o.total_cents)::bigint AS revenue_cents,
               COUNT(*)::bigint           AS orders_count
        FROM orders o
        WHERE o.status = ANY(:statuses)
          AND {_ORDER_TS} >= :start
          AND {_ORDER_TS} <  :end
        GROUP BY 1
    )
    SELECT b.bucket                             AS bucket,
           COALESCE(a.revenue_cents, 0)::bigint AS revenue_cents,
           COALESCE(a.orders_count, 0)::bigint  AS orders_count
    FROM buckets b LEFT JOIN agg a ON a.bucket = b.bucket
    ORDER BY b.bucket
    """
)


def revenue_series(
    session: Session,
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    granularity: str | None = None,
) -> SeriesOut:
    """Serie degli incassi **senza buchi**: `generate_series` in LEFT JOIN con gli aggregati.

    I bucket sono calcolati in ora locale (`AT TIME ZONE 'Europe/Rome'`), quindi
    «lunedì» è il lunedì del negozio, non quello di Greenwich.
    """
    period = resolve_period(date_from, date_to, granularity)
    params = period.sql_params()
    params.update(
        {
            "unit": _TRUNC_UNIT[period.granularity],
            "step": _STEP[period.granularity],
            "tz": settings.TZ_STORE,
        }
    )
    fmt = _BUCKET_FORMAT[period.granularity]
    rows = session.execute(_SERIES_SQL, params).mappings().all()
    return SeriesOut(
        granularity=period.granularity,
        points=[
            SeriesPointOut(
                bucket=row["bucket"].strftime(fmt),
                revenue_cents=int(row["revenue_cents"]),
                orders_count=int(row["orders_count"]),
            )
            for row in rows
        ],
        period=period.as_dto(),
        currency=settings.CURRENCY,
    )


# --- top prodotti ---------------------------------------------------------------------------


def _top_products_sql(by: str) -> Any:
    order_by = "qty DESC, revenue_cents DESC" if by == "qty" else "revenue_cents DESC, qty DESC"
    return text(
        f"""
        SELECT i.product_id                                  AS product_id,
               MAX(p.slug)                                   AS slug,
               MAX(i.product_name)                           AS name,
               COALESCE(
                   MAX(i.image_url),
                   (SELECT pi.url FROM product_images pi
                     WHERE pi.product_id = i.product_id
                     ORDER BY pi.is_primary DESC, pi.position
                     LIMIT 1)
               )                                             AS image_url,
               SUM(i.qty)::bigint                            AS qty,
               SUM(i.line_total_cents)::bigint               AS revenue_cents
        FROM order_items i
        JOIN orders o        ON o.id = i.order_id
        LEFT JOIN products p ON p.id = i.product_id
        WHERE o.status = ANY(:statuses)
          AND {_ORDER_TS} >= :start
          AND {_ORDER_TS} <  :end
        GROUP BY i.product_id
        ORDER BY {order_by}
        LIMIT :limit
        """
    )


def top_products(
    session: Session,
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    limit: int = 10,
    by: str = "revenue",
) -> tuple[list[TopProductOut], Period]:
    """Prodotti più venduti per ricavo o per quantità (righe d'ordine congelate)."""
    period = resolve_period(date_from, date_to)
    params = period.sql_params() | {"limit": max(1, min(int(limit), 100))}
    rows = session.execute(_top_products_sql("qty" if by == "qty" else "revenue"), params).mappings().all()
    items = [
        TopProductOut(
            product_id=row["product_id"],
            slug=row["slug"],
            name=row["name"] or "—",
            image_url=row["image_url"],
            qty=int(row["qty"]),
            revenue_cents=int(row["revenue_cents"]),
        )
        for row in rows
    ]
    return items, period


# --- distribuzione per stato ----------------------------------------------------------------


_STATUS_SQL = text(
    f"""
    SELECT o.status                             AS status,
           COUNT(*)::bigint                     AS count,
           COALESCE(SUM(o.total_cents), 0)::bigint AS total_cents
    FROM orders o
    WHERE {_ORDER_TS} >= :start AND {_ORDER_TS} < :end
    GROUP BY o.status
    """
)


def order_status_breakdown(
    session: Session, *, date_from: date | None = None, date_to: date | None = None
) -> tuple[list[StatusBucketOut], Period]:
    """Distribuzione degli ordini per stato: **tutti** gli stati, anche quelli a zero.

    Qui il filtro su `REVENUE_STATUSES` non si applica: serve la fotografia completa,
    `pending_payment` e `cancelled` inclusi.
    """
    period = resolve_period(date_from, date_to)
    rows = {
        str(row["status"]): row
        for row in session.execute(
            _STATUS_SQL, {"start": period.start, "end": period.end}
        ).mappings()
    }
    items = [
        StatusBucketOut(
            status=status,
            count=int(rows[str(status)]["count"]) if str(status) in rows else 0,
            total_cents=int(rows[str(status)]["total_cents"]) if str(status) in rows else 0,
        )
        for status in STATUS_ORDER
    ]
    return items, period


# --- clienti (statistiche) ------------------------------------------------------------------


_TOP_CUSTOMERS_SQL = text(
    f"""
    SELECT {_CUSTOMER_KEY}                          AS ckey,
           MAX(o.user_id::text)                     AS user_id,
           COALESCE(
               MAX(u.full_name),
               NULLIF(TRIM(MAX(COALESCE(o.shipping_address->>'first_name', '') || ' ' ||
                               COALESCE(o.shipping_address->>'last_name', ''))), '')
           )                                        AS full_name,
           MIN(lower(o.email))                      AS email,
           COUNT(*)::bigint                         AS orders_count,
           SUM(o.total_cents)::bigint               AS total_spent_cents
    FROM orders o
    LEFT JOIN users u ON u.id = o.user_id
    WHERE o.status = ANY(:statuses)
      AND {_ORDER_TS} >= :start
      AND {_ORDER_TS} <  :end
    GROUP BY 1
    ORDER BY total_spent_cents DESC, orders_count DESC
    LIMIT :limit
    """
)


def customers_stats(
    session: Session,
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    limit: int = 10,
) -> CustomersStatsOut:
    """Nuovi vs ricorrenti, LTV medio e migliori clienti del periodo.

    `avg_ltv_cents` è l'incasso **lifetime** dei clienti attivi nel periodo diviso il
    loro numero: è il valore del cliente, non quello del mese.
    """
    period = resolve_period(date_from, date_to)
    params = period.sql_params()
    split = session.execute(_CUSTOMER_SPLIT_SQL, params).mappings().one()
    rows = session.execute(_TOP_CUSTOMERS_SQL, params | {"limit": max(1, min(int(limit), 50))}).mappings().all()

    active = int(split["active_customers"])
    lifetime = int(split["lifetime_cents"])
    return CustomersStatsOut(
        new_customers=int(split["new_customers"]),
        returning_customers=int(split["returning_customers"]),
        avg_ltv_cents=div_round_half_up(lifetime, active) if active else 0,
        top=[
            TopCustomerOut(
                user_id=uuid.UUID(row["user_id"]) if row["user_id"] else None,
                full_name=row["full_name"] or row["email"],
                email=row["email"],
                orders_count=int(row["orders_count"]),
                total_spent_cents=int(row["total_spent_cents"]),
            )
            for row in rows
        ],
        period=period.as_dto(),
        currency=settings.CURRENCY,
    )


# --- elenco ordini (tabella operativa) ------------------------------------------------------


@dataclass(frozen=True)
class OrderFilters:
    """Filtri condivisi da elenco ed export: una sola sorgente di verità per il WHERE."""

    status: str | None = None
    q: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    sort: str = "newest"

    @property
    def period(self) -> Period | None:
        """`None` se non è stato chiesto nessun intervallo: l'elenco non ha un default
        temporale (le statistiche sì)."""
        if self.date_from is None and self.date_to is None:
            return None
        return resolve_period(self.date_from, self.date_to)


_ORDER_SORTS: dict[str, str] = {
    "newest": f"{_ORDER_TS} DESC, o.number DESC",
    "oldest": f"{_ORDER_TS} ASC, o.number ASC",
    "total_desc": f"o.total_cents DESC, {_ORDER_TS} DESC",
    "total_asc": f"o.total_cents ASC, {_ORDER_TS} DESC",
}

_ORDER_ROW_COLUMNS = f"""
    o.number, o.status, o.email, o.currency,
    o.subtotal_cents, o.discount_cents, o.shipping_cents, o.tax_cents,
    o.total_cents, o.refunded_total_cents,
    o.coupon_code, o.shipping_method, o.carrier, o.tracking_number,
    {_ORDER_TS} AS placed_at,
    COALESCE(
        u.full_name,
        NULLIF(TRIM(COALESCE(o.shipping_address->>'first_name', '') || ' ' ||
                    COALESCE(o.shipping_address->>'last_name', '')), ''),
        o.email
    ) AS customer_name,
    (SELECT COALESCE(SUM(i.qty), 0) FROM order_items i WHERE i.order_id = o.id) AS item_count,
    (SELECT p.status FROM payments p WHERE p.order_id = o.id
      ORDER BY p.created_at DESC LIMIT 1) AS payment_status
"""

_ORDER_FROM = "FROM orders o LEFT JOIN users u ON u.id = o.user_id"


def _order_where(filters: OrderFilters) -> tuple[str, dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if filters.status:
        clauses.append("o.status = :status")
        params["status"] = str(OrderStatus(filters.status))
    period = filters.period
    if period is not None:
        clauses.append(f"{_ORDER_TS} >= :start AND {_ORDER_TS} < :end")
        params["start"] = period.start
        params["end"] = period.end
    term = (filters.q or "").strip()
    if term:
        clauses.append(
            "(o.number ILIKE :term OR o.email ILIKE :term OR u.full_name ILIKE :term"
            " OR (COALESCE(o.shipping_address->>'first_name', '') || ' ' ||"
            "     COALESCE(o.shipping_address->>'last_name', '')) ILIKE :term)"
        )
        params["term"] = f"%{term}%"
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, params


def list_orders(
    session: Session, *, filters: OrderFilters, page: int = 1, size: int = 20
) -> tuple[list[AdminOrderListItemOut], int]:
    """Pagina di ordini con nome cliente, numero articoli e stato del pagamento.

    Conteggio articoli e stato pagamento sono sottoquery scalari: una sola andata al DB
    per pagina, nessun N+1.
    """
    where, params = _order_where(filters)
    total = int(
        session.execute(text(f"SELECT COUNT(*) {_ORDER_FROM} {where}"), params).scalar_one() or 0
    )
    order_by = _ORDER_SORTS.get(filters.sort, _ORDER_SORTS["newest"])
    rows = (
        session.execute(
            text(
                f"SELECT {_ORDER_ROW_COLUMNS} {_ORDER_FROM} {where}"
                f" ORDER BY {order_by} LIMIT :limit OFFSET :offset"
            ),
            params | {"limit": size, "offset": max(0, (page - 1) * size)},
        )
        .mappings()
        .all()
    )
    items = [
        AdminOrderListItemOut(
            number=row["number"],
            status=row["status"],
            customer_name=row["customer_name"],
            customer_email=row["email"],
            item_count=int(row["item_count"] or 0),
            total_cents=int(row["total_cents"]),
            currency=row["currency"],
            payment_status=row["payment_status"],
            placed_at=row["placed_at"],
        )
        for row in rows
    ]
    return items, total


# --- export CSV -----------------------------------------------------------------------------

#: Intestazione del CSV (italiano: la usa chi apre il file, non il codice).
CSV_HEADER: tuple[str, ...] = (
    "numero",
    "data",
    "stato",
    "cliente",
    "email",
    "articoli",
    "subtotale",
    "sconto",
    "spedizione",
    "iva",
    "totale",
    "rimborsato",
    "valuta",
    "coupon",
    "pagamento",
    "metodo_spedizione",
    "corriere",
    "tracking",
)


def csv_filename(filters: OrderFilters) -> str:
    """Nome file datato: `ordini_2026-06-25_2026-07-26.csv` (o la data di oggi se il
    periodo non è stato specificato)."""
    period = filters.period
    if period is None:
        return f"ordini_{today_store().isoformat()}.csv"
    return f"ordini_{period.date_from.isoformat()}_{period.date_to.isoformat()}.csv"


def stream_orders_csv(filters: OrderFilters) -> Iterator[str]:
    """Export in **streaming**: BOM UTF-8, separatore `;`, decimali con virgola.

    Apre una sessione propria: da FastAPI ≥ 0.106 le dipendenze con `yield` vengono
    chiuse **prima** che il corpo della risposta venga inviato, quindi la sessione della
    richiesta non è utilizzabile dentro un generatore di `StreamingResponse`.
    Le righe arrivano dal server a blocchi (`yield_per`): niente `fetchall()` in memoria.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")

    def flush() -> str:
        chunk = buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)
        return chunk

    yield "\ufeff"  # BOM: senza, Excel italiano sbaglia la codifica degli accenti
    writer.writerow(CSV_HEADER)
    yield flush()

    where, params = _order_where(filters)
    order_by = _ORDER_SORTS.get(filters.sort, _ORDER_SORTS["newest"])
    statement = text(
        f"SELECT {_ORDER_ROW_COLUMNS} {_ORDER_FROM} {where} ORDER BY {order_by}"
    ).execution_options(stream_results=True, yield_per=500)

    with session_scope() as session:
        for row in session.execute(statement, params).mappings():
            placed: datetime = row["placed_at"]
            local = placed.astimezone(STORE_TZ) if placed is not None else None
            writer.writerow(
                (
                    row["number"],
                    local.strftime("%d/%m/%Y %H:%M") if local else "",
                    str(row["status"]),
                    row["customer_name"] or "",
                    row["email"],
                    int(row["item_count"] or 0),
                    csv_amount(int(row["subtotal_cents"])),
                    csv_amount(int(row["discount_cents"])),
                    csv_amount(int(row["shipping_cents"])),
                    csv_amount(int(row["tax_cents"])),
                    csv_amount(int(row["total_cents"])),
                    csv_amount(int(row["refunded_total_cents"])),
                    row["currency"],
                    row["coupon_code"] or "",
                    str(row["payment_status"]) if row["payment_status"] else "",
                    str(row["shipping_method"]),
                    row["carrier"] or "",
                    row["tracking_number"] or "",
                )
            )
            yield flush()


# --- dettaglio ordine admin -----------------------------------------------------------------


def order_detail_admin(session: Session, order: Order) -> dict[str, Any]:
    """`OrderDetail` + `internal_note` + `customer` (API_CONTRACT § 8).

    Riusa `orders.order_detail_payload`: la forma del dettaglio esiste in un solo posto.
    """
    payload = orders_service.order_detail_payload(session, order)
    customer = session.get(User, order.user_id) if order.user_id else None
    payload["internal_note"] = order.internal_note
    payload["customer"] = UserPublic.from_user(customer) if customer is not None else None
    return payload


# --- catalogo admin -------------------------------------------------------------------------


def _slugify(value: str) -> str:
    """Slug ASCII minuscolo: `Sneaker Alba 42` → `sneaker-alba-42`."""
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-")
    return slug[:180] or "prodotto"


def _unique_slug(session: Session, base: str, *, exclude_id: uuid.UUID | None = None) -> str:
    """Slug libero: `nome`, `nome-2`, `nome-3`… (lo slug è UNIQUE in tabella)."""
    candidate = base
    suffix = 1
    while True:
        statement = select(Product.id).where(Product.slug == candidate)
        if exclude_id is not None:
            statement = statement.where(Product.id != exclude_id)
        if session.exec(statement).first() is None:
            return candidate
        suffix += 1
        candidate = f"{base[: 180 - len(str(suffix)) - 1]}-{suffix}"


def list_admin_products(
    session: Session,
    *,
    page: int = 1,
    size: int = 20,
    q: str | None = None,
    category: str | None = None,
    is_active: bool | None = None,
) -> tuple[list[AdminProductListItemOut], int]:
    """Elenco prodotti per il back-office: **anche** quelli disattivati.

    Prezzo, numero varianti e giacenza arrivano da sottoquery aggregate (non si
    scorrono le varianti in Python).
    """
    price_sq = (
        select(func.min(Variant.price_cents))
        .where(Variant.product_id == Product.id, Variant.is_active == True)  # noqa: E712
        .correlate(Product)
        .scalar_subquery()
    )
    stock_sq = (
        select(func.coalesce(func.sum(Variant.stock_on_hand), 0))
        .where(Variant.product_id == Product.id)
        .correlate(Product)
        .scalar_subquery()
    )
    count_sq = (
        select(func.count())
        .select_from(Variant)
        .where(Variant.product_id == Product.id)
        .correlate(Product)
        .scalar_subquery()
    )

    statement = select(Product, price_sq, stock_sq, count_sq).options(
        selectinload(Product.category),  # type: ignore[arg-type]
        selectinload(Product.images),  # type: ignore[arg-type]
    )
    count_statement = select(func.count()).select_from(Product)

    term = (q or "").strip()
    if term:
        like = f"%{term}%"
        predicate = (
            Product.name.ilike(like)  # type: ignore[attr-defined]
            | Product.slug.ilike(like)  # type: ignore[attr-defined]
            | func.coalesce(Product.brand, "").ilike(like)
        )
        statement = statement.where(predicate)
        count_statement = count_statement.where(predicate)
    if category:
        sub = select(Category.id).where(Category.slug == category.strip().lower()).scalar_subquery()
        statement = statement.where(Product.category_id == sub)
        count_statement = count_statement.where(Product.category_id == sub)
    if is_active is not None:
        statement = statement.where(Product.is_active == is_active)
        count_statement = count_statement.where(Product.is_active == is_active)

    total = int(session.exec(count_statement).one())
    rows = session.exec(
        statement.order_by(Product.updated_at.desc())  # type: ignore[attr-defined]
        .limit(size)
        .offset(max(0, (page - 1) * size))
    ).all()

    items = [
        AdminProductListItemOut(
            id=product.id,
            slug=product.slug,
            name=product.name,
            category_name=product.category.name if product.category is not None else None,
            image_url=product.primary_image_url,
            price_cents=int(price or 0),
            variant_count=int(variant_count or 0),
            total_stock=int(stock or 0),
            is_active=product.is_active,
            updated_at=product.updated_at,
        )
        for product, price, stock, variant_count in rows
    ]
    return items, total


def get_product_admin(session: Session, product_id: uuid.UUID) -> Product:
    """Prodotto per id, **anche disattivato** (il catalogo pubblico invece lo nasconde)."""
    product = session.get(Product, product_id)
    if product is None:
        raise not_found("Prodotto", product_id=str(product_id))
    return product


def _assert_category(session: Session, category_id: uuid.UUID | None) -> None:
    if category_id is None:
        return
    if session.get(Category, category_id) is None:
        raise not_found("Categoria", category_id=str(category_id))


def _assert_sku_free(session: Session, skus: Sequence[str], *, exclude_id: uuid.UUID | None = None) -> None:
    seen: set[str] = set()
    for sku in skus:
        cleaned = sku.strip()
        if cleaned in seen:
            raise conflict("SKU_TAKEN", f"Lo SKU «{cleaned}» è ripetuto nella richiesta.", sku=cleaned)
        seen.add(cleaned)
        statement = select(Variant.id).where(Variant.sku == cleaned)
        if exclude_id is not None:
            statement = statement.where(Variant.id != exclude_id)
        if session.exec(statement).first() is not None:
            raise conflict("SKU_TAKEN", f"Lo SKU «{cleaned}» è già usato da un'altra variante.", sku=cleaned)


def _build_variant(product_id: uuid.UUID, data: AdminVariantInput, *, position: int) -> Variant:
    return Variant(
        product_id=product_id,
        sku=data.sku.strip(),
        name=data.name,
        price_cents=data.price_cents,
        compare_at_cents=data.compare_at_cents,
        cost_cents=data.cost_cents,
        barcode=data.barcode,
        weight_grams=data.weight_grams,
        stock_on_hand=data.stock_on_hand,
        stock_reserved=0,
        low_stock_threshold=data.low_stock_threshold,
        image_url=data.image_url,
        is_active=data.is_active,
        position=data.position or position,
    )


def create_product(session: Session, payload: AdminProductCreate) -> ProductDetailOut:
    """Crea prodotto, immagini e varianti in **una** transazione.

    Lo slug è derivato dal nome se assente e reso unico; gli SKU duplicati danno 409.
    """
    _assert_category(session, payload.category_id)
    _assert_sku_free(session, [v.sku for v in payload.variants])

    product = Product(
        slug=_unique_slug(session, payload.slug or _slugify(payload.name)),
        name=payload.name,
        subtitle=payload.subtitle,
        description=payload.description,
        brand=payload.brand,
        category_id=payload.category_id,
        tax_rate_bp=payload.tax_rate_bp,
        attributes=dict(payload.attributes),
        is_active=payload.is_active,
        is_featured=payload.is_featured,
        published_at=utcnow() if payload.is_active else None,
    )
    session.add(product)
    session.flush()

    for index, image in enumerate(payload.images):
        session.add(
            ProductImage(
                product_id=product.id,
                url=image.url,
                alt=image.alt,
                position=image.position or index,
                is_primary=image.is_primary or index == 0,
            )
        )
    for index, variant in enumerate(payload.variants):
        session.add(_build_variant(product.id, variant, position=index))

    session.commit()
    session.refresh(product)
    logger.info("Prodotto creato: %s (%s)", product.slug, product.id)
    return catalog_service.serialize_product_detail(session, product)


def update_product(session: Session, product_id: uuid.UUID, payload: AdminProductUpdate) -> ProductDetailOut:
    """PATCH parziale. Non tocca le varianti (hanno endpoint propri)."""
    product = get_product_admin(session, product_id)
    data = payload.model_dump(exclude_unset=True)
    if "category_id" in data:
        _assert_category(session, data["category_id"])
    if data.get("slug"):
        data["slug"] = _unique_slug(session, _slugify(data["slug"]), exclude_id=product.id)
    if data.get("is_active") and product.published_at is None:
        product.published_at = utcnow()
    for field, value in data.items():
        setattr(product, field, value)
    product.updated_at = utcnow()
    session.add(product)
    session.commit()
    session.refresh(product)
    return catalog_service.serialize_product_detail(session, product)


def deactivate_product(session: Session, product_id: uuid.UUID) -> None:
    """`DELETE` logico: `is_active = False`.

    Mai una `DELETE` fisica: le righe d'ordine puntano al prodotto e la cronologia
    commerciale non si cancella per un click.
    """
    product = get_product_admin(session, product_id)
    if product.is_active:
        product.is_active = False
        product.updated_at = utcnow()
        session.add(product)
        session.commit()
    logger.info("Prodotto disattivato: %s (%s)", product.slug, product.id)


def set_variant_stock(session: Session, variant_id: uuid.UUID, stock_on_hand: int) -> VariantOut:
    """Rettifica di giacenza con lock sulla variante.

    Non si può scendere sotto lo stock già riservato: sarebbe vendere merce che non c'è
    (e violerebbe `ck_variants_reserved_le_stock`) → 409 `STOCK_BELOW_RESERVED`.
    """
    variant = session.exec(
        select(Variant).where(Variant.id == variant_id).with_for_update(of=Variant)
    ).first()
    if variant is None:
        raise not_found("Variante", variant_id=str(variant_id))
    if stock_on_hand < variant.stock_reserved:
        raise conflict(
            "STOCK_BELOW_RESERVED",
            "La giacenza non può scendere sotto la quantità già riservata.",
            stock_reserved=variant.stock_reserved,
            requested=stock_on_hand,
        )
    variant.stock_on_hand = int(stock_on_hand)
    variant.updated_at = utcnow()
    session.add(variant)
    session.commit()
    session.refresh(variant)
    return catalog_service.serialize_variant(variant)


def low_stock(session: Session, *, limit: int = 100) -> list[LowStockItemOut]:
    """Varianti con `available_qty <= low_stock_threshold` (zero incluso: è la peggiore)."""
    available = Variant.stock_on_hand - Variant.stock_reserved
    rows = session.exec(
        select(Variant, Product.name)
        .join(Product, Product.id == Variant.product_id)  # type: ignore[arg-type]
        .where(
            Variant.is_active == True,  # noqa: E712
            Product.is_active == True,  # noqa: E712
            available <= Variant.low_stock_threshold,
        )
        .order_by(available.asc(), Product.name)  # type: ignore[attr-defined]
        .limit(limit)
    ).all()
    return [
        LowStockItemOut(
            variant_id=variant.id,
            sku=variant.sku,
            product_name=product_name,
            variant_name=variant.name,
            available_qty=variant.available_qty,
            low_stock_threshold=variant.low_stock_threshold,
        )
        for variant, product_name in rows
    ]


# --- clienti (tabella operativa) ------------------------------------------------------------


def _customer_aggregates() -> tuple[Any, Any, Any]:
    """Sottoquery correlate su `users`: ordini, speso e ultimo ordine (solo stati validi)."""
    valid = Order.status.in_(REVENUE_STATUS_VALUES)  # type: ignore[attr-defined]
    placed = func.coalesce(Order.placed_at, Order.created_at)
    orders_count = (
        select(func.count())
        .select_from(Order)
        .where(Order.user_id == User.id, valid)
        .correlate(User)
        .scalar_subquery()
    )
    total_spent = (
        select(func.coalesce(func.sum(Order.total_cents), 0))
        .where(Order.user_id == User.id, valid)
        .correlate(User)
        .scalar_subquery()
    )
    last_order = (
        select(func.max(placed)).where(Order.user_id == User.id, valid).correlate(User).scalar_subquery()
    )
    return orders_count, total_spent, last_order


def list_customers(
    session: Session, *, page: int = 1, size: int = 20, q: str | None = None
) -> tuple[list[AdminCustomerListItemOut], int]:
    """Clienti registrati con ordini, speso e data dell'ultimo ordine.

    Gli ordini da ospite non compaiono qui (non c'è un cliente da aprire): finiscono
    nelle statistiche e nell'elenco ordini.
    """
    orders_count, total_spent, last_order = _customer_aggregates()
    predicate = User.role == UserRole.CUSTOMER
    statement = select(User, orders_count, total_spent, last_order).where(predicate)
    count_statement = select(func.count()).select_from(User).where(predicate)

    term = (q or "").strip()
    if term:
        like = f"%{term.lower()}%"
        search = func.lower(User.full_name).like(like) | func.lower(User.email).like(like)
        statement = statement.where(search)
        count_statement = count_statement.where(search)

    total = int(session.exec(count_statement).one())
    rows = session.exec(
        statement.order_by(total_spent.desc(), User.created_at.desc())  # type: ignore[attr-defined]
        .limit(size)
        .offset(max(0, (page - 1) * size))
    ).all()
    items = [
        AdminCustomerListItemOut(
            id=user.id,
            full_name=user.full_name,
            email=user.email,
            orders_count=int(count or 0),
            total_spent_cents=int(spent or 0),
            created_at=user.created_at,
            last_order_at=last,
        )
        for user, count, spent, last in rows
    ]
    return items, total


def customer_detail(session: Session, user_id: uuid.UUID, *, recent: int = 10) -> AdminCustomerDetailOut:
    """Scheda cliente: anagrafica, totali, indirizzi e ultimi ordini."""
    user = session.get(User, user_id)
    if user is None:
        raise not_found("Cliente", user_id=str(user_id))

    placed = func.coalesce(Order.placed_at, Order.created_at)
    aggregates = session.exec(
        select(func.count(), func.coalesce(func.sum(Order.total_cents), 0)).where(
            Order.user_id == user.id,
            Order.status.in_(REVENUE_STATUS_VALUES),  # type: ignore[attr-defined]
        )
    ).one()
    orders = session.exec(
        select(Order)
        .where(Order.user_id == user.id)
        .order_by(placed.desc())  # type: ignore[attr-defined]
        .limit(recent)
    ).all()
    addresses = session.exec(
        select(Address).where(Address.user_id == user.id).order_by(Address.created_at)  # type: ignore[arg-type]
    ).all()

    return AdminCustomerDetailOut(
        user=UserPublic.from_user(user),
        orders_count=int(aggregates[0] or 0),
        total_spent_cents=int(aggregates[1] or 0),
        addresses=[serialize_address(address) for address in addresses],
        recent_orders=[serialize_order_summary(order) for order in orders],
    )


def serialize_order_summary(order: Order) -> AdminOrderSummaryOut:
    """`OrderListItem` (API_CONTRACT § 6) a partire dall'ordine caricato."""
    first = order.items[0] if order.items else None
    return AdminOrderSummaryOut(
        number=order.number,
        status=order.status,
        total_cents=order.total_cents,
        currency=order.currency,
        item_count=order.item_count,
        placed_at=order.placed_at or order.created_at,
        first_item_image_url=first.image_url if first is not None else None,
        first_item_name=first.product_name if first is not None else "",
    )


__all__ = [
    "CSV_HEADER",
    "DEFAULT_WINDOW_DAYS",
    "REVENUE_STATUS_VALUES",
    "STATUS_ORDER",
    "OrderFilters",
    "Period",
    "auto_granularity",
    "create_product",
    "csv_filename",
    "customer_detail",
    "customers_stats",
    "deactivate_product",
    "delta_pct",
    "get_product_admin",
    "list_admin_products",
    "list_customers",
    "list_orders",
    "low_stock",
    "order_detail_admin",
    "order_status_breakdown",
    "overview",
    "resolve_period",
    "revenue_series",
    "serialize_order_summary",
    "set_variant_stock",
    "stream_orders_csv",
    "today_store",
    "top_products",
    "update_product",
]
