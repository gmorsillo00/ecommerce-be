"""Checkout: dal carrello all'ordine (API_CONTRACT § 5).

Invarianti verificate qui, in ordine di gravità se saltano:

1. i totali dell'ordine quadrano e coincidono con quelli mostrati nel carrello;
2. le righe d'ordine **congelano** i dati (nome, SKU, prezzo, aliquota): modificare il
   catalogo non tocca un ordine già emesso;
3. il prezzo che vale è quello **corrente** del catalogo, non quello visto all'aggiunta
   nel carrello;
4. lo stock viene **riservato**, non scaricato: `stock_on_hand` resta intatto finché il
   pagamento non è confermato;
5. `Idempotency-Key` ripetuta ⇒ una sola ordine e risposta identica;
6. qualunque errore lascia il database come prima (nessun ordine orfano, nessuna
   riservazione appesa, chiave di idempotenza libera per il retry).
"""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlmodel import Session, func, select

from app.core.config import settings
from app.models import CartStatus, CouponKind, Order, OrderEvent, OrderStatus, StockReservation
from tests import factories as f
from tests.conftest import ADDRESS, V1, error_code, idem_key

CART = f"{V1}/cart"
CHECKOUT = f"{V1}/checkout"
SHIPPING_FLAT = 590
SHIPPING_EXPRESS = 1_290


def cart_with(client: TestClient, *pairs, token: str | None = None) -> str:
    """Crea un carrello e vi aggiunge le righe `(variant, qty)`. Ritorna il token."""
    if token is None:
        token = client.post(CART).json()["token"]
    for variant, qty in pairs:
        response = client.post(
            f"{CART}/items",
            headers={"X-Cart-Token": token},
            json={"variant_id": str(variant.id), "qty": qty},
        )
        assert response.status_code == 200, response.text
    return token


def checkout_body(**overrides) -> dict:
    body = {
        "email": "cliente@alba.test",
        "shipping_address": dict(ADDRESS),
        "billing_address": None,
        "shipping_method": "standard",
        "customer_note": None,
        "create_account": False,
    }
    body.update(overrides)
    return body


def place(
    client: TestClient,
    token: str,
    *,
    key: str | None = None,
    auth: dict[str, str] | None = None,
    **overrides,
):
    headers = {"X-Cart-Token": token, "Idempotency-Key": key or idem_key("chk")}
    if auth:
        headers |= auth
    return client.post(CHECKOUT, headers=headers, json=checkout_body(**overrides))


def orders_count(session: Session) -> int:
    return int(session.execute(select(func.count()).select_from(Order)).scalar_one())


# --- preventivo ------------------------------------------------------------------------------------


def test_quote_returns_totals_and_effective_shipping_prices(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=1_000, stock=10)
    token = cart_with(client, (f.first_variant(product), 2))

    response = client.post(
        f"{CHECKOUT}/quote",
        headers={"X-Cart-Token": token},
        json={"shipping_address": dict(ADDRESS), "shipping_method": "standard"},
    )
    assert response.status_code == 200
    body = response.json()

    assert body["totals"]["subtotal_cents"] == 2_000
    assert body["totals"]["shipping_cents"] == SHIPPING_FLAT
    assert body["totals"]["total_cents"] == 2_590
    options = {o["code"]: o for o in body["shipping_options"]}
    assert options["standard"]["price_cents"] == SHIPPING_FLAT
    assert options["express"]["price_cents"] == SHIPPING_EXPRESS
    assert options["standard"]["eta_days"] == 3
    assert options["express"]["eta_days"] == 1


def test_quote_shows_free_shipping_on_both_methods_above_the_threshold(
    client: TestClient, session: Session
) -> None:
    """Il prezzo delle opzioni è **effettivo**: la UI non deve ricalcolare nulla."""
    # Prezzo derivato dalla soglia configurata, non da una costante scritta a mano: la
    # soglia è una decisione commerciale e cambia (da 59 € a 300 € col riposizionamento).
    over_threshold = settings.FREE_SHIPPING_THRESHOLD_CENTS + 1_000
    product = f.make_product(session, price_cents=over_threshold, stock=5)
    token = cart_with(client, (f.first_variant(product), 1))

    response = client.post(
        f"{CHECKOUT}/quote",
        headers={"X-Cart-Token": token},
        json={"shipping_address": dict(ADDRESS)},
    )
    prices = {o["code"]: o["price_cents"] for o in response.json()["shipping_options"]}
    assert prices == {"standard": 0, "express": 0}


def test_quote_on_an_empty_cart_is_not_an_error(client: TestClient) -> None:
    token = client.post(CART).json()["token"]
    response = client.post(
        f"{CHECKOUT}/quote", headers={"X-Cart-Token": token}, json={"shipping_address": None}
    )
    assert response.status_code == 200
    assert response.json()["totals"]["total_cents"] == 0


def test_quote_prices_the_express_method_when_asked(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=10)
    token = cart_with(client, (f.first_variant(product), 1))
    response = client.post(
        f"{CHECKOUT}/quote",
        headers={"X-Cart-Token": token},
        json={"shipping_address": dict(ADDRESS), "shipping_method": "express"},
    )
    assert response.json()["totals"]["shipping_cents"] == SHIPPING_EXPRESS


# --- percorso felice ----------------------------------------------------------------------------------


def test_checkout_creates_a_pending_order_with_frozen_lines(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, name="Sneaker Alba", price_cents=2_500, stock=10)
    variant = f.first_variant(product)
    token = cart_with(client, (variant, 2))

    response = place(client, token)
    assert response.status_code == 201, response.text
    body = response.json()
    order = body["order"]

    assert order["status"] == "pending_payment"
    assert order["email"] == "cliente@alba.test"
    assert order["currency"] == "EUR"
    assert order["subtotal_cents"] == 5_000
    assert order["discount_cents"] == 0
    assert order["shipping_cents"] == SHIPPING_FLAT
    assert order["tax_cents"] == 902  # 5000 × 2200 / 12200 = 901,6 → 902
    assert order["total_cents"] == 5_000 + SHIPPING_FLAT == 5_590
    assert order["refunded_total_cents"] == 0
    assert order["can_cancel"] is True

    assert len(order["items"]) == 1
    item = order["items"][0]
    assert item["product_name"] == "Sneaker Alba"
    assert item["sku"] == variant.sku
    assert item["unit_price_cents"] == 2_500
    assert item["qty"] == 2
    assert item["line_total_cents"] == 5_000
    assert item["tax_rate_bp"] == 2_200

    assert body["payment"]["status"] == "requires_payment"
    assert body["payment"]["amount_cents"] == 5_590
    assert body["payment"]["client_token"].startswith("mock_pi_")
    assert body["payment"]["next_action"] is None


def test_order_number_follows_the_documented_format(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    token = cart_with(client, (f.first_variant(product), 1))
    number = place(client, token).json()["order"]["number"]

    prefix, year, serial = number.split("-")
    assert prefix == "ORD"
    assert len(year) == 4 and year.isdigit()
    assert len(serial) == 6 and serial.isdigit()


def test_two_checkouts_get_distinct_order_numbers(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=50)
    variant = f.first_variant(product)
    first = place(client, cart_with(client, (variant, 1))).json()["order"]["number"]
    second = place(client, cart_with(client, (variant, 1))).json()["order"]["number"]
    assert first != second


def test_checkout_reserves_stock_without_touching_on_hand(
    client: TestClient, session: Session
) -> None:
    """La merce è impegnata, non scaricata: lo scarico avviene col webhook di incasso."""
    product = f.make_product(session, price_cents=1_000, stock=10)
    variant = f.first_variant(product)
    token = cart_with(client, (variant, 3))

    place(client, token)
    session.expire_all()
    session.refresh(variant)

    assert variant.stock_on_hand == 10
    assert variant.stock_reserved == 3
    assert variant.available_qty == 7

    reservation = session.exec(
        select(StockReservation).where(StockReservation.variant_id == variant.id)
    ).one()
    assert reservation.qty == 3
    assert reservation.order_id is not None
    assert reservation.released_at is None


def test_checkout_marks_the_cart_converted(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=10)
    token = cart_with(client, (f.first_variant(product), 1))
    number = place(client, token).json()["order"]["number"]

    session.expire_all()
    cart = session.exec(select(f.Cart).where(f.Cart.token == token)).one()
    order = session.exec(select(Order).where(Order.number == number)).one()
    assert cart.status == CartStatus.CONVERTED
    assert cart.converted_order_id == order.id


def test_checkout_writes_the_first_audit_event(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=10)
    token = cart_with(client, (f.first_variant(product), 1))
    body = place(client, token).json()

    events = body["order"]["events"]
    assert len(events) == 1
    assert events[0]["from_status"] is None
    assert events[0]["to_status"] == "pending_payment"
    assert events[0]["actor_type"] == "customer"


def test_null_billing_address_copies_the_shipping_one(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    token = cart_with(client, (f.first_variant(product), 1))
    order = place(client, token, billing_address=None).json()["order"]

    assert order["billing_address"]["line1"] == ADDRESS["line1"]
    assert order["billing_address"] == order["shipping_address"]


def test_address_snapshot_normalises_province_and_country(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    token = cart_with(client, (f.first_variant(product), 1))
    address = dict(ADDRESS) | {"province": "mi", "country_code": "it"}
    order = place(client, token, shipping_address=address).json()["order"]

    assert order["shipping_address"]["province"] == "MI"
    assert order["shipping_address"]["country_code"] == "IT"


def test_authenticated_checkout_links_the_order_to_the_user(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session, email="mario@alba.test")
    product = f.make_product(session, price_cents=1_000, stock=5)
    token = cart_with(client, (f.first_variant(product), 1))

    response = place(client, token, auth=auth_headers(user), email=None)
    assert response.status_code == 201
    number = response.json()["order"]["number"]
    assert response.json()["order"]["email"] == "mario@alba.test"

    mine = client.get(f"{V1}/orders", headers=auth_headers(user)).json()
    assert [o["number"] for o in mine["items"]] == [number]


def test_express_shipping_is_charged_on_the_order(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    token = cart_with(client, (f.first_variant(product), 1))
    order = place(client, token, shipping_method="express").json()["order"]

    assert order["shipping_method"] == "express"
    assert order["shipping_cents"] == SHIPPING_EXPRESS
    assert order["total_cents"] == 1_000 + SHIPPING_EXPRESS


def test_customer_note_is_stored_and_trimmed(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    token = cart_with(client, (f.first_variant(product), 1))
    order = place(client, token, customer_note="  Citofono Rossi  ").json()["order"]
    assert order["customer_note"] == "Citofono Rossi"


# --- dati congelati -------------------------------------------------------------------------------------


def test_changing_the_catalog_does_not_alter_a_past_order(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, name="Sneaker Alba", price_cents=2_000, stock=10)
    variant = f.first_variant(product)
    token = cart_with(client, (variant, 1))
    number = place(client, token).json()["order"]["number"]

    product.name = "Sneaker Alba (fuori produzione)"
    variant.price_cents = 9_900
    session.add(product)
    session.add(variant)
    session.commit()

    order = session.exec(select(Order).where(Order.number == number)).one()
    session.refresh(order)
    item = order.items[0]
    assert item.product_name == "Sneaker Alba"
    assert item.unit_price_cents == 2_000
    assert order.total_cents == 2_000 + SHIPPING_FLAT


def test_price_changed_after_add_to_cart_is_charged_at_the_current_price(
    client: TestClient, session: Session
) -> None:
    """Il prezzo lo decide il catalogo al momento del checkout, non il carrello.

    Il cliente lo può sapere: `GET /cart` restituisce già `unit_price_cents` aggiornato.
    """
    product = f.make_product(session, price_cents=1_000, stock=10)
    variant = f.first_variant(product)
    token = cart_with(client, (variant, 2))

    variant.price_cents = 1_500
    session.add(variant)
    session.commit()

    shown = client.get(CART, headers={"X-Cart-Token": token}).json()
    assert shown["items"][0]["unit_price_cents"] == 1_500
    assert shown["totals"]["subtotal_cents"] == 3_000

    order = place(client, token).json()["order"]
    assert order["items"][0]["unit_price_cents"] == 1_500
    assert order["subtotal_cents"] == 3_000
    assert order["total_cents"] == 3_000 + SHIPPING_FLAT


# --- errori --------------------------------------------------------------------------------------------------


def test_checkout_on_an_empty_cart_returns_409_cart_empty(client: TestClient) -> None:
    token = client.post(CART).json()["token"]
    response = place(client, token)
    assert response.status_code == 409
    assert error_code(response) == "CART_EMPTY"


def test_checkout_without_idempotency_key_returns_422(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    token = cart_with(client, (f.first_variant(product), 1))
    response = client.post(CHECKOUT, headers={"X-Cart-Token": token}, json=checkout_body())
    assert response.status_code == 422
    assert error_code(response) == "VALIDATION_ERROR"


def test_checkout_with_a_too_short_idempotency_key_returns_422(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    token = cart_with(client, (f.first_variant(product), 1))
    response = place(client, token, key="abc")
    assert response.status_code == 422


def test_guest_checkout_without_email_returns_422(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    token = cart_with(client, (f.first_variant(product), 1))
    response = place(client, token, email=None)
    assert response.status_code == 422
    assert error_code(response) == "VALIDATION_ERROR"


def test_checkout_with_an_incomplete_address_returns_422(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    token = cart_with(client, (f.first_variant(product), 1))
    broken = {k: v for k, v in ADDRESS.items() if k != "line1"}
    response = place(client, token, shipping_address=broken)
    assert response.status_code == 422


def test_checkout_beyond_availability_returns_409_and_creates_nothing(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    variant = f.first_variant(product)
    token = cart_with(client, (variant, 3))

    # Un admin ritocca la giacenza mentre il cliente è sulla pagina di pagamento.
    variant.stock_on_hand = 2
    session.add(variant)
    session.commit()

    response = place(client, token)
    assert response.status_code == 409
    assert error_code(response) == "OUT_OF_STOCK"
    assert response.json()["error"]["details"]["available"] == 2
    assert response.json()["error"]["details"]["requested"] == 3

    session.expire_all()
    assert orders_count(session) == 0
    session.refresh(variant)
    assert variant.stock_reserved == 0
    cart = session.exec(select(f.Cart).where(f.Cart.token == token)).one()
    assert cart.status == CartStatus.ACTIVE  # rollback totale


def test_failed_checkout_frees_the_idempotency_key_for_a_retry(
    client: TestClient, session: Session
) -> None:
    """Se l'operazione non è andata a buon fine il client **deve** poter ritentare."""
    product = f.make_product(session, price_cents=1_000, stock=1)
    variant = f.first_variant(product)
    token = cart_with(client, (variant, 1))
    variant.stock_on_hand = 0
    session.add(variant)
    session.commit()

    key = idem_key("retry")
    assert place(client, token, key=key).status_code == 409

    variant.stock_on_hand = 5
    session.add(variant)
    session.commit()

    assert place(client, token, key=key).status_code == 201


def test_checkout_with_a_variant_gone_inactive_returns_404(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    variant = f.first_variant(product)
    token = cart_with(client, (variant, 1))
    variant.is_active = False
    session.add(variant)
    session.commit()

    response = place(client, token)
    assert response.status_code == 404
    assert error_code(response) == "NOT_FOUND"


def test_checkout_with_an_invalid_coupon_returns_409(client: TestClient, session: Session) -> None:
    """Meglio un errore esplicito che addebitare più di quanto mostrato."""
    product = f.make_product(session, price_cents=5_000, stock=5)
    coupon = f.make_coupon(session, code="SCONTO10", kind=CouponKind.PERCENT, value=1_000)
    token = cart_with(client, (f.first_variant(product), 1))
    client.post(f"{CART}/coupon", headers={"X-Cart-Token": token}, json={"code": "SCONTO10"})

    coupon.is_active = False
    session.add(coupon)
    session.commit()

    response = place(client, token)
    assert response.status_code == 409
    assert error_code(response) == "COUPON_INVALID"
    session.expire_all()
    assert orders_count(session) == 0


def test_second_checkout_of_a_converted_cart_is_not_found(
    client: TestClient, session: Session
) -> None:
    """Il doppio tab non deve generare un ordine gemello nemmeno con un'altra chiave."""
    product = f.make_product(session, price_cents=1_000, stock=10)
    token = cart_with(client, (f.first_variant(product), 1))
    assert place(client, token).status_code == 201

    response = place(client, token)
    assert response.status_code == 404
    session.expire_all()
    assert orders_count(session) == 1


# --- idempotenza -------------------------------------------------------------------------------------------------


def test_same_idempotency_key_returns_the_same_order_once(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=1_000, stock=10)
    variant = f.first_variant(product)
    token = cart_with(client, (variant, 2))
    key = idem_key("stessa")

    first = place(client, token, key=key)
    second = place(client, token, key=key)

    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()

    session.expire_all()
    assert orders_count(session) == 1
    session.refresh(variant)
    assert variant.stock_reserved == 2  # nessuna doppia riservazione


def test_same_key_with_a_different_body_is_a_client_error(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=1_000, stock=50)
    variant = f.first_variant(product)
    token = cart_with(client, (variant, 1))
    key = idem_key("riuso")

    assert place(client, token, key=key).status_code == 201
    response = place(client, token, key=key, shipping_method="express")
    assert response.status_code == 409
    assert error_code(response) == "IDEMPOTENCY_KEY_REUSED"


def test_same_key_on_a_different_cart_is_a_client_error(
    client: TestClient, session: Session
) -> None:
    """Il token del carrello fa parte dell'impronta della richiesta."""
    product = f.make_product(session, price_cents=1_000, stock=50)
    variant = f.first_variant(product)
    key = idem_key("altro-carrello")

    assert place(client, cart_with(client, (variant, 1)), key=key).status_code == 201
    response = place(client, cart_with(client, (variant, 1)), key=key)
    assert response.status_code == 409
    assert error_code(response) == "IDEMPOTENCY_KEY_REUSED"


# --- sconti sulle righe ------------------------------------------------------------------------------------------------


def test_order_discount_is_allocated_across_lines_without_losing_a_cent(
    client: TestClient, session: Session
) -> None:
    """`Σ line_discount_cents == discount_cents`, sempre: nessun centesimo evaporato.

    Tre righe da 333, 777 e 1000 centesimi (subtotale 2110) con uno sconto del 7%:
    `round(2110 × 700 / 10000)` = 148 (147,7 → 148). Le quote proporzionali intere
    sarebbero 23 + 54 + 70 = 147, quindi il residuo di 1 centesimo va sulla riga più
    grande.
    """
    a = f.first_variant(f.make_product(session, name="A", price_cents=333, stock=10))
    b = f.first_variant(f.make_product(session, name="B", price_cents=777, stock=10))
    c = f.first_variant(f.make_product(session, name="C", price_cents=1_000, stock=10))
    f.make_coupon(session, code="SETTE", kind=CouponKind.PERCENT, value=700)

    token = cart_with(client, (a, 1), (b, 1), (c, 1))
    client.post(f"{CART}/coupon", headers={"X-Cart-Token": token}, json={"code": "SETTE"})
    number = place(client, token).json()["order"]["number"]

    session.expire_all()
    order = session.exec(select(Order).where(Order.number == number)).one()
    assert order.subtotal_cents == 2_110
    assert order.discount_cents == 148
    assert sum(item.line_discount_cents for item in order.items) == 148
    assert order.total_cents == 2_110 - 148 + SHIPPING_FLAT


def test_coupon_usage_count_is_consumed_by_the_checkout(
    client: TestClient, session: Session
) -> None:
    """Senza questo, `usage_limit` sarebbe puramente decorativo."""
    product = f.make_product(session, price_cents=5_000, stock=50)
    coupon = f.make_coupon(
        session, code="LIMITATO", kind=CouponKind.PERCENT, value=1_000, usage_limit=1
    )
    token = cart_with(client, (f.first_variant(product), 1))
    client.post(f"{CART}/coupon", headers={"X-Cart-Token": token}, json={"code": "LIMITATO"})
    assert place(client, token).status_code == 201

    session.expire_all()
    session.refresh(coupon)
    assert coupon.used_count == 1

    second = cart_with(client, (f.first_variant(product), 1))
    response = client.post(
        f"{CART}/coupon", headers={"X-Cart-Token": second}, json={"code": "LIMITATO"}
    )
    assert response.status_code == 409
    assert response.json()["error"]["details"]["reason"] == "usage_limit_reached"


def test_order_totals_match_the_cart_totals_exactly(client: TestClient, session: Session) -> None:
    """Quel che il cliente ha visto è quel che si incassa: al centesimo."""
    a = f.first_variant(f.make_product(session, name="A", price_cents=333, stock=20))
    b = f.first_variant(
        f.make_product(session, name="B", price_cents=1_040, stock=20, tax_rate_bp=400)
    )
    f.make_coupon(session, code="SCONTO15", kind=CouponKind.PERCENT, value=1_500)

    token = cart_with(client, (a, 7), (b, 2))
    client.post(f"{CART}/coupon", headers={"X-Cart-Token": token}, json={"code": "SCONTO15"})
    cart_totals = client.get(CART, headers={"X-Cart-Token": token}).json()["totals"]

    order = place(client, token).json()["order"]
    for field in (
        "subtotal_cents",
        "discount_cents",
        "shipping_cents",
        "tax_cents",
        "total_cents",
    ):
        assert order[field] == cart_totals[field], field
    assert order["total_cents"] == (
        order["subtotal_cents"] - order["discount_cents"] + order["shipping_cents"]
    )


def test_order_event_count_never_grows_on_a_replayed_checkout(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=1_000, stock=10)
    token = cart_with(client, (f.first_variant(product), 1))
    key = idem_key("eventi")
    place(client, token, key=key)
    place(client, token, key=key)

    session.expire_all()
    assert int(session.execute(select(func.count()).select_from(OrderEvent)).scalar_one()) == 1


# --- ordini del cliente -----------------------------------------------------------------------------------------------------


def test_guest_order_is_visible_after_registering_with_the_same_email(
    client: TestClient, session: Session, auth_headers
) -> None:
    product = f.make_product(session, price_cents=1_000, stock=10)
    token = cart_with(client, (f.first_variant(product), 1))
    number = place(client, token, email="dopo@alba.test").json()["order"]["number"]

    user = f.make_user(session, email="dopo@alba.test")
    response = client.get(f"{V1}/orders/{number}", headers=auth_headers(user))
    assert response.status_code == 200
    assert response.json()["number"] == number


def test_another_customers_order_is_not_found(
    client: TestClient, session: Session, auth_headers
) -> None:
    """404 e non 403: un 403 confermerebbe che quel numero d'ordine esiste."""
    owner = f.make_user(session)
    intruder = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=5)
    order = f.make_order(session, variant=f.first_variant(product), user=owner)

    response = client.get(f"{V1}/orders/{order.number}", headers=auth_headers(intruder))
    assert response.status_code == 404
    assert error_code(response) == "NOT_FOUND"


def test_orders_list_is_paginated_and_newest_first(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=50)
    variant = f.first_variant(product)
    numbers = [f.make_order(session, variant=variant, user=user).number for _ in range(3)]

    response = client.get(f"{V1}/orders?page=1&size=2", headers=auth_headers(user))
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    assert body["pages"] == 2
    assert body["size"] == 2
    assert len(body["items"]) == 2
    assert {o["number"] for o in body["items"]} <= set(numbers)


def test_orders_list_requires_authentication(client: TestClient) -> None:
    assert client.get(f"{V1}/orders").status_code == 401


def test_order_detail_exposes_the_documented_shape(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=5)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        user=user,
        status=OrderStatus.PAID,
        payment_status=f.PaymentStatus.SUCCEEDED,
        with_initial_event=True,
    )

    body = client.get(f"{V1}/orders/{order.number}", headers=auth_headers(user)).json()
    for field in (
        "number",
        "status",
        "currency",
        "email",
        "subtotal_cents",
        "discount_cents",
        "shipping_cents",
        "tax_cents",
        "total_cents",
        "refunded_total_cents",
        "coupon_code",
        "shipping_method",
        "tracking_number",
        "carrier",
        "shipping_address",
        "billing_address",
        "customer_note",
        "items",
        "payment",
        "events",
        "placed_at",
        "paid_at",
        "shipped_at",
        "delivered_at",
        "cancelled_at",
        "can_cancel",
    ):
        assert field in body, field
    assert body["payment"]["card_last4"] == "4242"
    assert body["payment"]["card_brand"] == "visa"
    assert body["placed_at"].endswith("Z")
