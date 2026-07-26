"""Back-office: KPI, elenco e transizioni ordini, export CSV, catalogo, clienti (§ 8).

I KPI si verificano su un **dataset costruito ad arte** e con valori attesi **calcolati a
mano**: il commento sopra la fixture mostra l'aritmetica, riga per riga. Se un numero non
torna, o è sbagliato il codice o è sbagliato il conto scritto qui — in entrambi i casi
qualcuno deve guardarci, che è esattamente il punto.

Convenzioni del contratto rispettate nei test: intervallo `[from, to)`, date in
`Europe/Rome`, `*_delta_pct` sul periodo precedente di pari durata e `null` quando quel
periodo è a zero.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import datetime, time, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.models import CartStatus, OrderStatus, PaymentStatus, Product, Variant
from app.services.analytics import STORE_TZ, today_store
from tests import factories as f
from tests.conftest import V1, error_code

ADMIN = f"{V1}/admin"
STATS = f"{ADMIN}/stats"


def utc_at(days_ago: int, hour: int = 12) -> datetime:
    """Istante `hour` (ora del negozio) di `days_ago` giorni fa.

    Mezzogiorno e non mezzanotte: così il giorno locale e quello UTC coincidono e il test
    non dipende dall'ora legale né dallo scarto di fuso.
    """
    day = today_store() - timedelta(days=days_ago)
    return datetime.combine(day, time(hour), tzinfo=STORE_TZ)


def day(days_ago: int) -> str:
    return (today_store() - timedelta(days=days_ago)).isoformat()


PERIOD_FROM = 6  # `from` = oggi − 6 → finestra di 7 giorni, oggi incluso
CARTS_IN_PERIOD = 6


@dataclass
class Dataset:
    admin: object
    user_a: object
    user_b: object
    product_10: Product
    product_30: Product
    low_stock_variant: Variant
    order_a: object
    order_b: object
    order_c: object
    order_cancelled: object
    order_pending: object
    order_previous: object


@pytest.fixture
def dataset(session: Session) -> Dataset:
    """Dataset dei KPI. Aritmetica attesa, calcolata a mano:

    Periodo corrente = `[oggi−6, domani)` (7 giorni)
      A  utente A   10.000 × 2 = 20.000   paid        oggi
      B  utente B   10.000 × 1 = 10.000   shipped     ieri
      C  ospite     10.000 × 3 = 30.000   delivered   2 giorni fa
      D  ospite      5.000 × 1 =  5.000   cancelled   3 giorni fa   (fuori dagli incassi)
      E  ospite      1.500 × 1 =  1.500   pending     4 giorni fa   (fuori dagli incassi)
      rimborso su A: 5.000

      gross   = 20.000 + 10.000 + 30.000 = 60.000
      orders  = 3
      items   = 2 + 1 + 3 = 6
      aov     = 60.000 / 3 = 20.000
      refunds = 5.000  →  net = 60.000 − 5.000 = 55.000

    Periodo precedente = `[oggi−13, oggi−6)`
      P  utente A   30.000 × 1 = 30.000   delivered   8 giorni fa
      gross 30.000 · orders 1 · items 1 · aov 30.000

      gross_delta  = (60.000 − 30.000) / 30.000 = +100,0 %
      orders_delta = (3 − 1) / 1             = +200,0 %
      aov_delta    = (20.000 − 30.000) / 30.000 = −33,333… → −33,3 %
      items_delta  = (6 − 1) / 1             = +500,0 %

    Clienti: A ha un ordine precedente ⇒ **ricorrente**; B e l'ospite sono **nuovi**.
      lifetime A = 20.000 + 30.000 = 50.000 · B = 10.000 · ospite = 30.000
      avg_ltv = 90.000 / 3 = 30.000

    Istantanee: `pending_orders` = 1 (E) · `to_ship_orders` = 1 (A, paid)
      `low_stock_count` = 1 (una sola variante con disponibilità ≤ soglia)
    Conversione: 3 ordini / 6 carrelli creati nel periodo = 50,00 %
    """
    admin = f.make_admin(session)
    user_a = f.make_user(session, email="ricorrente@alba.test", full_name="Anna Ricorrente")
    user_b = f.make_user(session, email="nuovo@alba.test", full_name="Bruno Nuovo")

    product_10 = f.make_product(session, name="Articolo da 100 euro", price_cents=10_000, stock=1_000)
    product_30 = f.make_product(session, name="Articolo da 300 euro", price_cents=30_000, stock=1_000)
    product_5 = f.make_product(session, name="Articolo da 50 euro", price_cents=5_000, stock=1_000)
    product_15 = f.make_product(session, name="Articolo da 15 euro", price_cents=1_500, stock=1_000)
    scarce = f.make_product(session, name="Scorta bassa", price_cents=900, stock=3, low_stock_threshold=5)

    v10 = f.first_variant(product_10)
    v30 = f.first_variant(product_30)

    order_a = f.make_order(
        session,
        variant=v10,
        qty=2,
        user=user_a,
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
        placed_at=utc_at(0),
    )
    order_b = f.make_order(
        session,
        variant=v10,
        qty=1,
        user=user_b,
        status=OrderStatus.SHIPPED,
        payment_status=PaymentStatus.SUCCEEDED,
        tracking_number="BRT1",
        carrier="BRT",
        placed_at=utc_at(1),
    )
    order_c = f.make_order(
        session,
        variant=v10,
        qty=3,
        email="ospite@alba.test",
        status=OrderStatus.DELIVERED,
        payment_status=PaymentStatus.SUCCEEDED,
        placed_at=utc_at(2),
    )
    order_cancelled = f.make_order(
        session,
        variant=f.first_variant(product_5),
        qty=1,
        email="annullato@alba.test",
        status=OrderStatus.CANCELLED,
        placed_at=utc_at(3),
    )
    order_pending = f.make_order(
        session,
        variant=f.first_variant(product_15),
        qty=1,
        email="attesa@alba.test",
        status=OrderStatus.PENDING_PAYMENT,
        payment_status=PaymentStatus.REQUIRES_PAYMENT,
        placed_at=utc_at(4),
    )
    order_previous = f.make_order(
        session,
        variant=v30,
        qty=1,
        user=user_a,
        status=OrderStatus.DELIVERED,
        payment_status=PaymentStatus.SUCCEEDED,
        placed_at=utc_at(8),
    )

    f.make_refund(session, order_a, amount_cents=5_000, reason="Reso parziale")

    # La conversione è «carrelli convertiti / carrelli creati»: metà di questi carrelli
    # diventa un ordine, quindi il valore atteso è 50%. Contare «ordini / carrelli» darebbe
    # numeri sopra il 100% appena esistono ordini senza carrello (storico importato, ordini
    # creati da back-office): vedi la nota in app/services/analytics.py.
    carts = [f.make_cart(session, created_at=utc_at(1)) for _ in range(CARTS_IN_PERIOD)]
    for cart in carts[: CARTS_IN_PERIOD // 2]:
        cart.status = CartStatus.CONVERTED
        cart.converted_order_id = order_a.id
        session.add(cart)
    # `commit`, non `flush`: le factory committano e la richiesta HTTP usa una sessione
    # separata, quindi un UPDATE solo flushato non sarebbe visibile all'endpoint.
    session.commit()

    return Dataset(
        admin=admin,
        user_a=user_a,
        user_b=user_b,
        product_10=product_10,
        product_30=product_30,
        low_stock_variant=f.first_variant(scarce),
        order_a=order_a,
        order_b=order_b,
        order_c=order_c,
        order_cancelled=order_cancelled,
        order_pending=order_pending,
        order_previous=order_previous,
    )


def window() -> str:
    return f"from={day(PERIOD_FROM)}&to={day(-1)}"


# --- overview -------------------------------------------------------------------------------------


def test_overview_matches_the_hand_computed_kpis(
    client: TestClient, dataset: Dataset, auth_headers
) -> None:
    response = client.get(f"{STATS}/overview?{window()}", headers=auth_headers(dataset.admin))
    assert response.status_code == 200
    body = response.json()

    assert body["period"] == {"from": day(PERIOD_FROM), "to": day(-1), "granularity": "day"}
    assert body["currency"] == "EUR"

    assert body["gross_revenue_cents"] == 60_000
    assert body["orders_count"] == 3
    assert body["items_sold"] == 6
    assert body["aov_cents"] == 20_000
    assert body["refunds_cents"] == 5_000
    assert body["net_revenue_cents"] == 55_000

    assert body["gross_revenue_delta_pct"] == 100.0
    assert body["orders_count_delta_pct"] == 200.0
    assert body["aov_delta_pct"] == -33.3
    assert body["items_sold_delta_pct"] == 500.0

    assert body["pending_orders"] == 1
    assert body["to_ship_orders"] == 1
    assert body["new_customers"] == 2
    assert body["returning_customers"] == 1
    assert body["low_stock_count"] == 1
    assert body["conversion_rate_pct"] == 50.0


def test_overview_deltas_are_null_when_the_previous_period_is_empty(
    client: TestClient, session: Session, auth_headers
) -> None:
    """Mai `+inf`, mai uno zero finto: se il confronto non esiste è `null`."""
    admin = f.make_admin(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    f.make_order(
        session,
        variant=f.first_variant(product),
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
        placed_at=utc_at(0),
    )

    body = client.get(f"{STATS}/overview?from={day(1)}&to={day(-1)}", headers=auth_headers(admin)).json()
    assert body["gross_revenue_cents"] == 1_000
    assert body["gross_revenue_delta_pct"] is None
    assert body["orders_count_delta_pct"] is None
    assert body["aov_delta_pct"] is None


def test_overview_on_an_empty_store_is_all_zeros(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    body = client.get(f"{STATS}/overview", headers=auth_headers(admin)).json()
    assert body["gross_revenue_cents"] == 0
    assert body["orders_count"] == 0
    assert body["aov_cents"] == 0
    assert body["conversion_rate_pct"] == 0.0


def test_overview_rejects_an_inverted_range(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    response = client.get(f"{STATS}/overview?from={day(-1)}&to={day(6)}", headers=auth_headers(admin))
    assert response.status_code == 422
    assert error_code(response) == "VALIDATION_ERROR"


def test_cancelled_and_pending_orders_are_excluded_from_revenue(
    client: TestClient, dataset: Dataset, auth_headers
) -> None:
    """5.000 di annullato e 1.500 in attesa non sono incassi: 60.000, non 66.500."""
    body = client.get(f"{STATS}/overview?{window()}", headers=auth_headers(dataset.admin)).json()
    assert body["gross_revenue_cents"] == 60_000


# --- serie temporale --------------------------------------------------------------------------------


def test_revenue_series_has_no_holes(client: TestClient, dataset: Dataset, auth_headers) -> None:
    response = client.get(
        f"{STATS}/revenue-series?{window()}&granularity=day", headers=auth_headers(dataset.admin)
    )
    assert response.status_code == 200
    body = response.json()

    assert body["granularity"] == "day"
    assert len(body["points"]) == 7  # 7 giorni, anche quelli senza ordini
    buckets = {p["bucket"]: (p["revenue_cents"], p["orders_count"]) for p in body["points"]}
    assert buckets[day(0)] == (20_000, 1)
    assert buckets[day(1)] == (10_000, 1)
    assert buckets[day(2)] == (30_000, 1)
    assert buckets[day(3)] == (0, 0)  # l'ordine annullato non compare
    assert buckets[day(4)] == (0, 0)  # né quello in attesa di pagamento
    assert buckets[day(5)] == (0, 0)
    assert buckets[day(6)] == (0, 0)
    assert sum(p["revenue_cents"] for p in body["points"]) == 60_000
    assert sum(p["orders_count"] for p in body["points"]) == 3


def test_revenue_series_buckets_are_sorted(client: TestClient, dataset: Dataset, auth_headers) -> None:
    body = client.get(f"{STATS}/revenue-series?{window()}", headers=auth_headers(dataset.admin)).json()
    labels = [p["bucket"] for p in body["points"]]
    assert labels == sorted(labels)


def test_revenue_series_granularity_is_automatic_when_omitted(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    hourly = client.get(f"{STATS}/revenue-series?from={day(1)}&to={day(-1)}", headers=auth_headers(admin))
    assert hourly.json()["granularity"] == "hour"  # ≤ 2 giorni

    monthly = client.get(
        f"{STATS}/revenue-series?from={day(200)}&to={day(-1)}", headers=auth_headers(admin)
    )
    assert monthly.json()["granularity"] == "month"  # ≥ 6 mesi


# --- top prodotti ------------------------------------------------------------------------------------


def test_top_products_by_revenue(client: TestClient, dataset: Dataset, auth_headers) -> None:
    body = client.get(
        f"{STATS}/top-products?{window()}&by=revenue", headers=auth_headers(dataset.admin)
    ).json()

    assert len(body["items"]) == 1  # solo il prodotto degli ordini incassati nel periodo
    item = body["items"][0]
    assert item["product_id"] == str(dataset.product_10.id)
    assert item["qty"] == 6  # 2 + 1 + 3
    assert item["revenue_cents"] == 60_000
    assert item["slug"] == dataset.product_10.slug


def test_top_products_by_quantity_orders_differently(
    client: TestClient, session: Session, auth_headers
) -> None:
    """Un prodotto costoso venduto poco vince per ricavo, uno economico per quantità."""
    admin = f.make_admin(session)
    cheap = f.make_product(session, name="Economico", price_cents=100, stock=100)
    pricey = f.make_product(session, name="Costoso", price_cents=50_000, stock=100)
    f.make_order(
        session,
        variant=f.first_variant(cheap),
        qty=50,
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
        placed_at=utc_at(0),
    )
    f.make_order(
        session,
        variant=f.first_variant(pricey),
        qty=1,
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
        placed_at=utc_at(0),
    )

    by_revenue = client.get(f"{STATS}/top-products?by=revenue", headers=auth_headers(admin)).json()
    assert by_revenue["items"][0]["name"] == "Costoso"
    assert by_revenue["items"][0]["revenue_cents"] == 50_000

    by_qty = client.get(f"{STATS}/top-products?by=qty", headers=auth_headers(admin)).json()
    assert by_qty["items"][0]["name"] == "Economico"
    assert by_qty["items"][0]["qty"] == 50


def test_top_products_respects_the_limit(client: TestClient, session: Session, auth_headers) -> None:
    admin = f.make_admin(session)
    for index in range(4):
        product = f.make_product(session, name=f"P{index}", price_cents=1_000 * (index + 1), stock=10)
        f.make_order(
            session,
            variant=f.first_variant(product),
            status=OrderStatus.PAID,
            payment_status=PaymentStatus.SUCCEEDED,
            placed_at=utc_at(0),
        )

    body = client.get(f"{STATS}/top-products?limit=2", headers=auth_headers(admin)).json()
    assert len(body["items"]) == 2


# --- distribuzione per stato ----------------------------------------------------------------------------


def test_order_status_breakdown_lists_every_status(
    client: TestClient, dataset: Dataset, auth_headers
) -> None:
    body = client.get(
        f"{STATS}/order-status?{window()}", headers=auth_headers(dataset.admin)
    ).json()

    buckets = {item["status"]: (item["count"], item["total_cents"]) for item in body["items"]}
    assert len(buckets) == 9  # tutti gli stati, anche quelli a zero
    assert buckets["pending_payment"] == (1, 1_500)
    assert buckets["paid"] == (1, 20_000)
    assert buckets["shipped"] == (1, 10_000)
    assert buckets["delivered"] == (1, 30_000)
    assert buckets["cancelled"] == (1, 5_000)
    assert buckets["payment_failed"] == (0, 0)
    assert buckets["processing"] == (0, 0)
    assert buckets["refunded"] == (0, 0)
    assert buckets["partially_refunded"] == (0, 0)


# --- clienti ----------------------------------------------------------------------------------------------


def test_customers_stats_split_new_from_returning(
    client: TestClient, dataset: Dataset, auth_headers
) -> None:
    body = client.get(f"{STATS}/customers?{window()}", headers=auth_headers(dataset.admin)).json()

    assert body["new_customers"] == 2
    assert body["returning_customers"] == 1
    assert body["avg_ltv_cents"] == 30_000  # (50.000 + 10.000 + 30.000) / 3

    spent = {row["email"]: row["total_spent_cents"] for row in body["top"]}
    assert spent == {
        "ospite@alba.test": 30_000,
        "ricorrente@alba.test": 20_000,
        "nuovo@alba.test": 10_000,
    }
    assert [row["total_spent_cents"] for row in body["top"]] == [30_000, 20_000, 10_000]
    guest = next(row for row in body["top"] if row["email"] == "ospite@alba.test")
    assert guest["user_id"] is None  # ordine da ospite: nessun account collegato


def test_admin_customers_list_aggregates_orders_and_spending(
    client: TestClient, dataset: Dataset, auth_headers
) -> None:
    body = client.get(f"{ADMIN}/customers", headers=auth_headers(dataset.admin)).json()
    rows = {row["email"]: row for row in body["items"]}

    assert rows["ricorrente@alba.test"]["orders_count"] == 2
    assert rows["ricorrente@alba.test"]["total_spent_cents"] == 50_000
    assert rows["nuovo@alba.test"]["orders_count"] == 1
    assert rows["nuovo@alba.test"]["total_spent_cents"] == 10_000
    assert rows["ricorrente@alba.test"]["last_order_at"] is not None
    assert "ospite@alba.test" not in rows  # gli ospiti non hanno una scheda cliente


def test_admin_customers_list_can_be_searched(
    client: TestClient, dataset: Dataset, auth_headers
) -> None:
    body = client.get(f"{ADMIN}/customers?q=bruno", headers=auth_headers(dataset.admin)).json()
    assert [row["email"] for row in body["items"]] == ["nuovo@alba.test"]


def test_admin_customer_detail_lists_addresses_and_recent_orders(
    client: TestClient, session: Session, dataset: Dataset, auth_headers
) -> None:
    f.make_address(session, dataset.user_a, line1="Via Verdi 7")
    body = client.get(
        f"{ADMIN}/customers/{dataset.user_a.id}", headers=auth_headers(dataset.admin)
    ).json()

    assert body["user"]["email"] == "ricorrente@alba.test"
    assert body["orders_count"] == 2
    assert body["total_spent_cents"] == 50_000
    assert [a["line1"] for a in body["addresses"]] == ["Via Verdi 7"]
    assert len(body["recent_orders"]) == 2


def test_admin_customer_detail_404_for_an_unknown_id(
    client: TestClient, dataset: Dataset, auth_headers
) -> None:
    import uuid

    response = client.get(
        f"{ADMIN}/customers/{uuid.uuid4()}", headers=auth_headers(dataset.admin)
    )
    assert response.status_code == 404


# --- elenco ordini -----------------------------------------------------------------------------------------


def test_admin_orders_list_exposes_the_operational_columns(
    client: TestClient, dataset: Dataset, auth_headers
) -> None:
    body = client.get(f"{ADMIN}/orders", headers=auth_headers(dataset.admin)).json()
    assert body["total"] == 6  # tutti gli stati: nessun filtro temporale per default

    row = next(r for r in body["items"] if r["number"] == dataset.order_a.number)
    assert row["status"] == "paid"
    assert row["customer_name"] == "Anna Ricorrente"
    assert row["customer_email"] == "ricorrente@alba.test"
    assert row["item_count"] == 2
    assert row["total_cents"] == 20_000
    assert row["payment_status"] == "partially_refunded"  # rimborso parziale registrato
    assert row["placed_at"].endswith("Z")


def test_admin_orders_list_uses_the_address_name_for_guests(
    client: TestClient, dataset: Dataset, auth_headers
) -> None:
    body = client.get(f"{ADMIN}/orders?q=ospite", headers=auth_headers(dataset.admin)).json()
    assert body["total"] == 1
    assert body["items"][0]["customer_name"] == "Mario Rossi"


def test_admin_orders_list_filters_by_status(
    client: TestClient, dataset: Dataset, auth_headers
) -> None:
    body = client.get(f"{ADMIN}/orders?status=cancelled", headers=auth_headers(dataset.admin)).json()
    assert [r["number"] for r in body["items"]] == [dataset.order_cancelled.number]


def test_admin_orders_list_filters_by_period(
    client: TestClient, dataset: Dataset, auth_headers
) -> None:
    body = client.get(
        f"{ADMIN}/orders?from={day(2)}&to={day(-1)}", headers=auth_headers(dataset.admin)
    ).json()
    numbers = {r["number"] for r in body["items"]}
    assert numbers == {dataset.order_a.number, dataset.order_b.number, dataset.order_c.number}


def test_admin_orders_list_searches_by_number_and_email(
    client: TestClient, dataset: Dataset, auth_headers
) -> None:
    by_number = client.get(
        f"{ADMIN}/orders?q={dataset.order_b.number}", headers=auth_headers(dataset.admin)
    ).json()
    assert [r["number"] for r in by_number["items"]] == [dataset.order_b.number]

    by_email = client.get(
        f"{ADMIN}/orders?q=nuovo@alba.test", headers=auth_headers(dataset.admin)
    ).json()
    assert [r["number"] for r in by_email["items"]] == [dataset.order_b.number]


@pytest.mark.parametrize(
    ("sort", "expected_first_total"),
    [("total_desc", 30_000), ("total_asc", 1_500)],
)
def test_admin_orders_list_sorting(
    client: TestClient, dataset: Dataset, auth_headers, sort: str, expected_first_total: int
) -> None:
    body = client.get(f"{ADMIN}/orders?sort={sort}", headers=auth_headers(dataset.admin)).json()
    assert body["items"][0]["total_cents"] == expected_first_total


def test_admin_order_detail_adds_internal_note_and_customer(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    user = f.make_user(session, full_name="Carla Cliente")
    product = f.make_product(session, price_cents=1_000, stock=5)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        user=user,
        internal_note="Cliente da richiamare",
        payment_status=PaymentStatus.REQUIRES_PAYMENT,
    )

    body = client.get(f"{ADMIN}/orders/{order.number}", headers=auth_headers(admin)).json()
    assert body["internal_note"] == "Cliente da richiamare"
    assert body["customer"]["full_name"] == "Carla Cliente"
    assert body["items"][0]["unit_price_cents"] == 1_000


def test_admin_order_detail_404_for_an_unknown_number(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    response = client.get(f"{ADMIN}/orders/ORD-2026-999999", headers=auth_headers(admin))
    assert response.status_code == 404


# --- transizioni via HTTP -------------------------------------------------------------------------------------


def test_admin_can_walk_an_order_through_the_happy_path(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
    )
    headers = auth_headers(admin)
    path = f"{ADMIN}/orders/{order.number}/transition"

    processing = client.post(path, headers=headers, json={"to_status": "processing"})
    assert processing.status_code == 200
    assert processing.json()["status"] == "processing"

    shipped = client.post(
        path,
        headers=headers,
        json={
            "to_status": "shipped",
            "tracking_number": "BRT-42",
            "carrier": "BRT",
            "message": "Spedito con BRT",
        },
    )
    assert shipped.status_code == 200
    assert shipped.json()["status"] == "shipped"
    assert shipped.json()["tracking_number"] == "BRT-42"
    assert shipped.json()["carrier"] == "BRT"
    assert shipped.json()["shipped_at"] is not None

    delivered = client.post(path, headers=headers, json={"to_status": "delivered"})
    assert delivered.status_code == 200
    assert delivered.json()["delivered_at"] is not None
    assert [e["to_status"] for e in delivered.json()["events"]] == [
        "processing",
        "shipped",
        "delivered",
    ]


def test_admin_shipping_without_tracking_is_422(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        status=OrderStatus.PROCESSING,
        payment_status=PaymentStatus.SUCCEEDED,
    )

    response = client.post(
        f"{ADMIN}/orders/{order.number}/transition",
        headers=auth_headers(admin),
        json={"to_status": "shipped"},
    )
    assert response.status_code == 422
    assert error_code(response) == "TRACKING_REQUIRED"


def test_admin_illegal_transition_is_409(client: TestClient, session: Session, auth_headers) -> None:
    admin = f.make_admin(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    order = f.make_order(session, variant=f.first_variant(product), reserve_stock=True)

    response = client.post(
        f"{ADMIN}/orders/{order.number}/transition",
        headers=auth_headers(admin),
        json={"to_status": "delivered"},
    )
    assert response.status_code == 409
    assert error_code(response) == "ILLEGAL_TRANSITION"


def test_admin_transition_requires_admin_role(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    order = f.make_order(session, variant=f.first_variant(product))

    response = client.post(
        f"{ADMIN}/orders/{order.number}/transition",
        headers=auth_headers(user),
        json={"to_status": "processing"},
    )
    assert response.status_code == 403


# --- rimborsi via HTTP -------------------------------------------------------------------------------------------


def test_admin_partial_then_full_refund(client: TestClient, session: Session, auth_headers) -> None:
    admin = f.make_admin(session)
    product = f.make_product(session, price_cents=10_000, stock=5)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
    )
    total = order.total_cents
    path = f"{ADMIN}/orders/{order.number}/refund"
    headers = auth_headers(admin)

    partial = client.post(path, headers=headers, json={"amount_cents": 4_000, "reason": "Reso"})
    assert partial.status_code == 200
    assert partial.json()["status"] == "partially_refunded"
    assert partial.json()["refunded_total_cents"] == 4_000

    rest = client.post(path, headers=headers, json={"reason": "Il resto"})
    assert rest.status_code == 200
    assert rest.json()["status"] == "refunded"
    assert rest.json()["refunded_total_cents"] == total


def test_admin_refund_beyond_the_captured_amount_is_409(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    product = f.make_product(session, price_cents=10_000, stock=5)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
    )

    response = client.post(
        f"{ADMIN}/orders/{order.number}/refund",
        headers=auth_headers(admin),
        json={"amount_cents": order.total_cents + 1, "reason": "Troppo"},
    )
    assert response.status_code == 409
    assert error_code(response) == "REFUND_EXCEEDS_CAPTURED"


def test_admin_refund_requires_a_reason(client: TestClient, session: Session, auth_headers) -> None:
    admin = f.make_admin(session)
    product = f.make_product(session, price_cents=10_000, stock=5)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
    )
    response = client.post(
        f"{ADMIN}/orders/{order.number}/refund", headers=auth_headers(admin), json={}
    )
    assert response.status_code == 422


# --- export CSV ------------------------------------------------------------------------------------------------------


def test_orders_csv_export_is_italian_excel_friendly(
    client: TestClient, dataset: Dataset, auth_headers
) -> None:
    """BOM UTF-8, separatore `;`, decimali con la virgola: doppio clic e si apre."""
    response = client.get(f"{ADMIN}/orders/export.csv", headers=auth_headers(dataset.admin))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    assert ".csv" in response.headers["content-disposition"]

    text = response.content.decode("utf-8")
    assert text.startswith("﻿")

    rows = list(csv.reader(io.StringIO(text.lstrip("﻿")), delimiter=";"))
    header, *body = rows
    assert header[:6] == ["numero", "data", "stato", "cliente", "email", "articoli"]
    assert "totale" in header
    assert len(body) == 6  # sei ordini nel dataset

    by_number = {row[0]: row for row in body}
    row = by_number[dataset.order_a.number]
    total_index = header.index("totale")
    assert row[total_index] == "200,00"  # 20.000 centesimi con la virgola
    assert row[header.index("stato")] == "paid"
    assert row[header.index("email")] == "ricorrente@alba.test"
    assert row[header.index("articoli")] == "2"
    assert row[header.index("rimborsato")] == "50,00"


def test_orders_csv_export_honours_the_same_filters_as_the_list(
    client: TestClient, dataset: Dataset, auth_headers
) -> None:
    response = client.get(
        f"{ADMIN}/orders/export.csv?status=cancelled", headers=auth_headers(dataset.admin)
    )
    rows = list(
        csv.reader(io.StringIO(response.content.decode("utf-8").lstrip("﻿")), delimiter=";")
    )
    assert len(rows) == 2  # intestazione + un solo ordine
    assert rows[1][0] == dataset.order_cancelled.number


def test_orders_csv_export_requires_admin(client: TestClient, session: Session, auth_headers) -> None:
    user = f.make_user(session)
    assert client.get(f"{ADMIN}/orders/export.csv", headers=auth_headers(user)).status_code == 403


# --- catalogo admin ---------------------------------------------------------------------------------------------------------


def test_admin_products_list_includes_inactive_ones(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    category = f.make_category(session, name="Scarpe")
    active = f.make_product(session, name="Attivo", category=category, price_cents=3_000, stock=4)
    f.make_variant(session, active, price_cents=1_500, stock_on_hand=6)
    f.make_product(session, name="Ritirato", price_cents=1_000, stock=2, is_active=False)

    body = client.get(f"{ADMIN}/products", headers=auth_headers(admin)).json()
    assert body["total"] == 2

    row = next(r for r in body["items"] if r["name"] == "Attivo")
    assert row["category_name"] == "Scarpe"
    assert row["price_cents"] == 1_500  # minimo tra le varianti attive
    assert row["variant_count"] == 2
    assert row["total_stock"] == 10  # giacenza fisica, riservazioni incluse
    assert row["is_active"] is True
    assert row["updated_at"].endswith("Z")


def test_admin_products_list_filters_by_active_flag_and_query(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    f.make_product(session, name="Sneaker Alba", price_cents=1_000, stock=5)
    f.make_product(session, name="Zaino", price_cents=1_000, stock=5, is_active=False)

    only_inactive = client.get(f"{ADMIN}/products?is_active=false", headers=auth_headers(admin)).json()
    assert [r["name"] for r in only_inactive["items"]] == ["Zaino"]

    searched = client.get(f"{ADMIN}/products?q=sneaker", headers=auth_headers(admin)).json()
    assert [r["name"] for r in searched["items"]] == ["Sneaker Alba"]


def test_admin_can_create_a_product_with_variants(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    category = f.make_category(session, name="Scarpe")

    response = client.post(
        f"{ADMIN}/products",
        headers=auth_headers(admin),
        json={
            "name": "Sneaker Alba 42",
            "category_id": str(category.id),
            "tax_rate_bp": 2_200,
            "images": [{"url": "https://cdn.test/a.jpg", "alt": "A", "is_primary": True}],
            "variants": [
                {"sku": "ALBA-42-N", "name": "42 / Nero", "price_cents": 4_900, "stock_on_hand": 5},
                {"sku": "ALBA-43-N", "name": "43 / Nero", "price_cents": 5_400, "stock_on_hand": 2},
            ],
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["slug"] == "sneaker-alba-42"
    assert body["price_cents"] == 4_900  # minimo tra le varianti
    assert body["available_qty"] == 7
    assert body["variant_count"] == 2
    assert len(body["images"]) == 1


def test_creating_a_product_with_a_duplicate_sku_is_409(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    existing = f.make_product(session, price_cents=1_000, stock=5)
    sku = f.first_variant(existing).sku

    response = client.post(
        f"{ADMIN}/products",
        headers=auth_headers(admin),
        json={"name": "Doppione", "variants": [{"sku": sku, "price_cents": 100}]},
    )
    assert response.status_code == 409
    assert error_code(response) == "SKU_TAKEN"


def test_admin_can_patch_a_product(client: TestClient, session: Session, auth_headers) -> None:
    admin = f.make_admin(session)
    product = f.make_product(session, name="Vecchio nome", price_cents=1_000, stock=5)

    response = client.patch(
        f"{ADMIN}/products/{product.id}",
        headers=auth_headers(admin),
        json={"name": "Nuovo nome", "is_featured": True},
    )
    assert response.status_code == 200
    assert response.json()["name"] == "Nuovo nome"
    assert response.json()["is_featured"] is True


def test_deleting_a_product_only_deactivates_it(
    client: TestClient, session: Session, auth_headers
) -> None:
    """Mai una DELETE fisica: le righe d'ordine puntano al prodotto."""
    admin = f.make_admin(session)
    product = f.make_product(session, price_cents=1_000, stock=5)

    assert client.delete(f"{ADMIN}/products/{product.id}", headers=auth_headers(admin)).status_code == 204

    session.expire_all()
    reread = session.get(Product, product.id)
    assert reread is not None
    assert reread.is_active is False
    assert client.get(f"{V1}/products/{product.slug}").status_code == 404


def test_admin_can_adjust_variant_stock(client: TestClient, session: Session, auth_headers) -> None:
    admin = f.make_admin(session)
    product = f.make_product(session, price_cents=1_000, stock=5)
    variant = f.first_variant(product)

    response = client.patch(
        f"{ADMIN}/variants/{variant.id}/stock",
        headers=auth_headers(admin),
        json={"stock_on_hand": 42},
    )
    assert response.status_code == 200
    assert response.json()["available_qty"] == 42

    session.expire_all()
    session.refresh(variant)
    assert variant.stock_on_hand == 42


def test_stock_cannot_go_below_what_is_already_reserved(
    client: TestClient, session: Session, auth_headers
) -> None:
    """Abbassare la giacenza sotto il riservato significherebbe vendere merce inesistente."""
    admin = f.make_admin(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    variant = f.first_variant(product)
    f.make_order(session, variant=variant, qty=6, reserve_stock=True)

    response = client.patch(
        f"{ADMIN}/variants/{variant.id}/stock",
        headers=auth_headers(admin),
        json={"stock_on_hand": 3},
    )
    assert response.status_code == 409
    assert error_code(response) == "STOCK_BELOW_RESERVED"

    session.expire_all()
    session.refresh(variant)
    assert variant.stock_on_hand == 10


def test_low_stock_report_lists_the_scarce_variants(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    scarce = f.make_product(session, name="Quasi finito", price_cents=1_000, stock=2, low_stock_threshold=5)
    f.make_product(session, name="Pieno", price_cents=1_000, stock=100, low_stock_threshold=5)

    body = client.get(f"{ADMIN}/inventory/low-stock", headers=auth_headers(admin)).json()
    assert [item["product_name"] for item in body["items"]] == ["Quasi finito"]
    item = body["items"][0]
    assert item["available_qty"] == 2
    assert item["low_stock_threshold"] == 5
    assert item["sku"] == f.first_variant(scarce).sku


def test_low_stock_report_counts_reservations(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    product = f.make_product(session, name="Impegnato", price_cents=1_000, stock=10, low_stock_threshold=5)
    variant = f.first_variant(product)
    f.make_order(session, variant=variant, qty=8, reserve_stock=True)

    body = client.get(f"{ADMIN}/inventory/low-stock", headers=auth_headers(admin)).json()
    assert [item["available_qty"] for item in body["items"]] == [2]


def test_variant_stock_endpoint_404_for_an_unknown_variant(
    client: TestClient, session: Session, auth_headers
) -> None:
    import uuid

    admin = f.make_admin(session)
    response = client.patch(
        f"{ADMIN}/variants/{uuid.uuid4()}/stock",
        headers=auth_headers(admin),
        json={"stock_on_hand": 1},
    )
    assert response.status_code == 404


def test_admin_variant_serialisation_reflects_reservations(
    client: TestClient, session: Session, auth_headers
) -> None:
    admin = f.make_admin(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    variant = session.exec(select(Variant).where(Variant.product_id == product.id)).one()
    f.make_order(session, variant=variant, qty=4, reserve_stock=True)

    response = client.patch(
        f"{ADMIN}/variants/{variant.id}/stock",
        headers=auth_headers(admin),
        json={"stock_on_hand": 10},
    )
    assert response.json()["available_qty"] == 6  # 10 − 4 riservati
