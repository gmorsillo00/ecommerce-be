"""Gli 8 endpoint del carrello (API_CONTRACT § 4).

Il carrello è server-side: il client conserva **solo** il token opaco in `X-Cart-Token`.
Qui si verifica il contratto al carattere (nomi dei campi, status code) e le regole di
dominio: somma delle quantità, `qty: 0` che rimuove la riga, disponibilità, merge al login.
"""

from __future__ import annotations

import uuid

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.models import CartStatus, CouponKind
from tests import factories as f
from tests.conftest import V1, error_code

CART = f"{V1}/cart"
SHIPPING_FLAT = 590


def new_cart(client: TestClient) -> dict:
    response = client.post(CART)
    assert response.status_code == 201, response.text
    return response.json()


def headers(token: str) -> dict[str, str]:
    return {"X-Cart-Token": token}


def add(client: TestClient, token: str, variant_id, qty: int = 1):
    return client.post(
        f"{CART}/items", headers=headers(token), json={"variant_id": str(variant_id), "qty": qty}
    )


# --- creazione e lettura ------------------------------------------------------------------------


def test_create_cart_returns_201_with_token_and_empty_totals(client: TestClient) -> None:
    response = client.post(CART)
    assert response.status_code == 201
    body = response.json()

    assert body["token"]
    assert response.headers["X-Cart-Token"] == body["token"]
    assert body["currency"] == "EUR"
    assert body["items"] == []
    assert body["coupon"] is None
    assert body["item_count"] == 0
    assert body["totals"] == {
        "currency": "EUR",
        "subtotal_cents": 0,
        "discount_cents": 0,
        "shipping_cents": 0,
        "tax_cents": 0,
        "total_cents": 0,
        "free_shipping_missing_cents": 0,
    }


def test_get_cart_returns_the_same_cart(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=10)
    cart = new_cart(client)
    add(client, cart["token"], f.first_variant(product).id, 2)

    response = client.get(CART, headers=headers(cart["token"]))
    assert response.status_code == 200
    assert response.json()["token"] == cart["token"]
    assert response.json()["item_count"] == 2


def test_get_cart_with_unknown_token_returns_404(client: TestClient) -> None:
    response = client.get(CART, headers=headers("token-inventato"))
    assert response.status_code == 404
    assert error_code(response) == "NOT_FOUND"


def test_get_cart_without_the_header_returns_422(client: TestClient) -> None:
    response = client.get(CART)
    assert response.status_code == 422
    assert error_code(response) == "VALIDATION_ERROR"


def test_expired_cart_is_not_found(client: TestClient, session: Session) -> None:
    cart = f.make_cart(session, expires_in_days=-1)
    response = client.get(CART, headers=headers(cart.token))
    assert response.status_code == 404


def test_converted_cart_is_not_found(client: TestClient, session: Session) -> None:
    """Dopo il checkout il carrello esce di scena: il token non serve più."""
    cart = f.make_cart(session, status=CartStatus.CONVERTED)
    response = client.get(CART, headers=headers(cart.token))
    assert response.status_code == 404


def test_authenticated_create_cart_reuses_the_existing_cart(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    first = client.post(CART, headers=auth_headers(user)).json()
    second = client.post(CART, headers=auth_headers(user)).json()
    assert first["token"] == second["token"]


# --- aggiunta di righe --------------------------------------------------------------------------


def test_add_item_returns_the_cart_with_prices_from_the_catalog(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, name="Sneaker Alba", price_cents=1_234, stock=10)
    variant = f.first_variant(product)
    cart = new_cart(client)

    response = add(client, cart["token"], variant.id, 3)
    assert response.status_code == 200
    body = response.json()

    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["variant_id"] == str(variant.id)
    assert item["product_id"] == str(product.id)
    assert item["product_slug"] == product.slug
    assert item["product_name"] == "Sneaker Alba"
    assert item["sku"] == variant.sku
    assert item["unit_price_cents"] == 1_234
    assert item["qty"] == 3
    assert item["line_total_cents"] == 3_702
    assert item["available_qty"] == 10
    assert item["tax_rate_bp"] == 2_200
    assert body["item_count"] == 3
    assert body["totals"]["subtotal_cents"] == 3_702
    assert body["totals"]["total_cents"] == 3_702 + SHIPPING_FLAT


def test_adding_the_same_variant_sums_the_quantities_on_one_row(
    client: TestClient, session: Session
) -> None:
    """Il contratto lo dice esplicitamente: la variante già presente **somma**."""
    product = f.make_product(session, price_cents=500, stock=20)
    variant = f.first_variant(product)
    cart = new_cart(client)

    add(client, cart["token"], variant.id, 2)
    body = add(client, cart["token"], variant.id, 3).json()

    assert len(body["items"]) == 1
    assert body["items"][0]["qty"] == 5
    assert body["item_count"] == 5
    assert body["totals"]["subtotal_cents"] == 2_500


def test_item_count_is_the_sum_of_quantities_not_the_number_of_rows(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=100, stock=50, variants=2)
    first, second = sorted(product.variants, key=lambda v: v.position)
    cart = new_cart(client)

    add(client, cart["token"], first.id, 4)
    body = add(client, cart["token"], second.id, 3).json()

    assert len(body["items"]) == 2
    assert body["item_count"] == 7


def test_add_more_than_available_returns_409_out_of_stock(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=1_000, stock=2)
    variant = f.first_variant(product)
    cart = new_cart(client)

    response = add(client, cart["token"], variant.id, 3)
    assert response.status_code == 409
    assert error_code(response) == "OUT_OF_STOCK"
    details = response.json()["error"]["details"]
    assert details == {"variant_id": str(variant.id), "available": 2, "requested": 3}


def test_summing_beyond_availability_is_rejected(client: TestClient, session: Session) -> None:
    """2 + 2 su una disponibilità di 3: la verifica è sulla quantità **risultante**."""
    product = f.make_product(session, price_cents=1_000, stock=3)
    variant = f.first_variant(product)
    cart = new_cart(client)

    add(client, cart["token"], variant.id, 2)
    response = add(client, cart["token"], variant.id, 2)
    assert response.status_code == 409
    assert error_code(response) == "OUT_OF_STOCK"

    # La riga precedente non è stata toccata.
    assert client.get(CART, headers=headers(cart["token"])).json()["item_count"] == 2


def test_reserved_stock_reduces_what_can_be_added(client: TestClient, session: Session) -> None:
    """Si vende su `available = on_hand − reserved`, non su `on_hand`."""
    product = f.make_product(session, price_cents=1_000, stock=5)
    variant = f.first_variant(product)
    variant.stock_reserved = 4
    session.add(variant)
    session.commit()

    cart = new_cart(client)
    assert add(client, cart["token"], variant.id, 2).status_code == 409
    assert add(client, cart["token"], variant.id, 1).status_code == 200


def test_add_quantity_above_the_contract_maximum_is_rejected(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=100, stock=500)
    cart = new_cart(client)
    response = add(client, cart["token"], f.first_variant(product).id, 100)
    assert response.status_code == 422
    assert error_code(response) == "VALIDATION_ERROR"


def test_summed_quantity_is_capped_at_the_contract_maximum(
    client: TestClient, session: Session
) -> None:
    """60 + 60 non fa 120: il tetto per riga è 99 (`MAX_QTY`)."""
    product = f.make_product(session, price_cents=100, stock=500)
    variant = f.first_variant(product)
    cart = new_cart(client)

    add(client, cart["token"], variant.id, 60)
    body = add(client, cart["token"], variant.id, 60).json()
    assert body["items"][0]["qty"] == 99


def test_add_unknown_variant_returns_404(client: TestClient) -> None:
    cart = new_cart(client)
    response = add(client, cart["token"], uuid.uuid4(), 1)
    assert response.status_code == 404
    assert error_code(response) == "NOT_FOUND"


def test_add_variant_of_inactive_product_returns_404(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5, is_active=False)
    cart = new_cart(client)
    response = add(client, cart["token"], f.first_variant(product).id, 1)
    assert response.status_code == 404


def test_add_item_with_unknown_cart_token_returns_404(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    response = add(client, "token-inesistente", f.first_variant(product).id, 1)
    assert response.status_code == 404


# --- aggiornamento e rimozione ------------------------------------------------------------------


def test_patch_item_changes_the_quantity(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=10)
    cart = new_cart(client)
    item_id = add(client, cart["token"], f.first_variant(product).id, 2).json()["items"][0]["id"]

    response = client.patch(
        f"{CART}/items/{item_id}", headers=headers(cart["token"]), json={"qty": 5}
    )
    assert response.status_code == 200
    assert response.json()["items"][0]["qty"] == 5
    assert response.json()["totals"]["subtotal_cents"] == 5_000


def test_patch_item_with_qty_zero_removes_the_row(client: TestClient, session: Session) -> None:
    """`qty: 0` rimuove la riga (API_CONTRACT § 4), non è un errore di validazione."""
    product = f.make_product(session, price_cents=1_000, stock=10)
    cart = new_cart(client)
    item_id = add(client, cart["token"], f.first_variant(product).id, 2).json()["items"][0]["id"]

    response = client.patch(
        f"{CART}/items/{item_id}", headers=headers(cart["token"]), json={"qty": 0}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["items"] == []
    assert body["item_count"] == 0
    assert body["totals"]["total_cents"] == 0


def test_patch_item_above_availability_returns_409(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=3)
    cart = new_cart(client)
    item_id = add(client, cart["token"], f.first_variant(product).id, 1).json()["items"][0]["id"]

    response = client.patch(
        f"{CART}/items/{item_id}", headers=headers(cart["token"]), json={"qty": 4}
    )
    assert response.status_code == 409
    assert error_code(response) == "OUT_OF_STOCK"


def test_patch_unknown_item_returns_404(client: TestClient) -> None:
    cart = new_cart(client)
    response = client.patch(
        f"{CART}/items/{uuid.uuid4()}", headers=headers(cart["token"]), json={"qty": 1}
    )
    assert response.status_code == 404


def test_patch_negative_quantity_is_rejected_by_validation(client: TestClient) -> None:
    cart = new_cart(client)
    response = client.patch(
        f"{CART}/items/{uuid.uuid4()}", headers=headers(cart["token"]), json={"qty": -1}
    )
    assert response.status_code == 422


def test_delete_item_removes_the_row(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=10)
    cart = new_cart(client)
    item_id = add(client, cart["token"], f.first_variant(product).id, 2).json()["items"][0]["id"]

    response = client.delete(f"{CART}/items/{item_id}", headers=headers(cart["token"]))
    assert response.status_code == 200
    assert response.json()["items"] == []


def test_delete_unknown_item_returns_404(client: TestClient) -> None:
    cart = new_cart(client)
    response = client.delete(f"{CART}/items/{uuid.uuid4()}", headers=headers(cart["token"]))
    assert response.status_code == 404


def test_item_row_cannot_be_touched_with_another_cart_token(
    client: TestClient, session: Session
) -> None:
    """Il token è l'autorizzazione: una riga di un altro carrello non esiste per me."""
    product = f.make_product(session, price_cents=1_000, stock=10)
    mine = new_cart(client)
    theirs = new_cart(client)
    item_id = add(client, theirs["token"], f.first_variant(product).id, 1).json()["items"][0]["id"]

    response = client.delete(f"{CART}/items/{item_id}", headers=headers(mine["token"]))
    assert response.status_code == 404


# --- coupon --------------------------------------------------------------------------------------


def test_apply_coupon_discounts_the_cart(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=5_000, stock=5)
    f.make_coupon(
        session, code="SCONTO10", kind=CouponKind.PERCENT, value=1_000, label="Sconto 10%"
    )
    cart = new_cart(client)
    add(client, cart["token"], f.first_variant(product).id, 1)

    response = client.post(
        f"{CART}/coupon", headers=headers(cart["token"]), json={"code": "sconto10"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["coupon"] == {"code": "SCONTO10", "kind": "percent", "label": "Sconto 10%"}
    assert body["totals"]["discount_cents"] == 500
    assert body["totals"]["total_cents"] == 5_000 - 500 + SHIPPING_FLAT


def test_apply_unknown_coupon_returns_409(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=5_000, stock=5)
    cart = new_cart(client)
    add(client, cart["token"], f.first_variant(product).id, 1)

    response = client.post(
        f"{CART}/coupon", headers=headers(cart["token"]), json={"code": "NONESISTE"}
    )
    assert response.status_code == 409
    assert error_code(response) == "COUPON_INVALID"
    assert response.json()["error"]["details"]["reason"] == "not_found"


def test_apply_coupon_below_minimum_subtotal_returns_409(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    f.make_coupon(session, code="GRANDI", min_subtotal_cents=10_000)
    cart = new_cart(client)
    add(client, cart["token"], f.first_variant(product).id, 1)

    response = client.post(f"{CART}/coupon", headers=headers(cart["token"]), json={"code": "GRANDI"})
    assert response.status_code == 409
    assert response.json()["error"]["details"]["reason"] == "min_subtotal"


def test_remove_coupon_clears_the_discount(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=5_000, stock=5)
    f.make_coupon(session, code="SCONTO10", kind=CouponKind.PERCENT, value=1_000)
    cart = new_cart(client)
    add(client, cart["token"], f.first_variant(product).id, 1)
    client.post(f"{CART}/coupon", headers=headers(cart["token"]), json={"code": "SCONTO10"})

    response = client.delete(f"{CART}/coupon", headers=headers(cart["token"]))
    assert response.status_code == 200
    assert response.json()["coupon"] is None
    assert response.json()["totals"]["discount_cents"] == 0


def test_removing_a_coupon_that_is_not_there_is_not_an_error(client: TestClient) -> None:
    cart = new_cart(client)
    assert client.delete(f"{CART}/coupon", headers=headers(cart["token"])).status_code == 200


def test_coupon_gone_invalid_is_dropped_instead_of_breaking_the_cart(
    client: TestClient, session: Session
) -> None:
    """Un `GET /cart` che risponde 409 bloccherebbe l'intero sito: si mostra senza sconto."""
    product = f.make_product(session, price_cents=5_000, stock=5)
    coupon = f.make_coupon(session, code="SCADUTO", kind=CouponKind.PERCENT, value=1_000)
    cart = new_cart(client)
    add(client, cart["token"], f.first_variant(product).id, 1)
    client.post(f"{CART}/coupon", headers=headers(cart["token"]), json={"code": "SCADUTO"})

    coupon.is_active = False
    session.add(coupon)
    session.commit()

    response = client.get(CART, headers=headers(cart["token"]))
    assert response.status_code == 200
    assert response.json()["coupon"] is None
    assert response.json()["totals"]["discount_cents"] == 0


# --- merge al login -------------------------------------------------------------------------------


def test_merge_sums_quantities_without_duplicating_rows(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=50, variants=2)
    shared, only_anon = sorted(product.variants, key=lambda v: v.position)

    user_cart = f.make_cart(session, user=user, items=((shared, 2),))
    anon = new_cart(client)
    add(client, anon["token"], shared.id, 3)
    add(client, anon["token"], only_anon.id, 1)

    response = client.post(f"{CART}/merge", headers=headers(anon["token"]) | auth_headers(user))
    assert response.status_code == 200
    body = response.json()

    assert body["token"] == user_cart.token
    assert response.headers["X-Cart-Token"] == user_cart.token
    by_variant = {item["variant_id"]: item["qty"] for item in body["items"]}
    assert by_variant == {str(shared.id): 5, str(only_anon.id): 1}
    assert body["item_count"] == 6


def test_merge_abandons_the_anonymous_cart(
    client: TestClient, session: Session, auth_headers, refresh
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    f.make_cart(session, user=user)
    anon_token = new_cart(client)["token"]
    add(client, anon_token, f.first_variant(product).id, 1)

    client.post(f"{CART}/merge", headers=headers(anon_token) | auth_headers(user))

    assert client.get(CART, headers=headers(anon_token)).status_code == 404


def test_merge_requires_authentication(client: TestClient) -> None:
    cart = new_cart(client)
    response = client.post(f"{CART}/merge", headers=headers(cart["token"]))
    assert response.status_code == 401
    assert error_code(response) == "UNAUTHENTICATED"


def test_merge_creates_the_user_cart_when_missing(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    anon = new_cart(client)
    add(client, anon["token"], f.first_variant(product).id, 2)

    response = client.post(f"{CART}/merge", headers=headers(anon["token"]) | auth_headers(user))
    assert response.status_code == 200
    assert response.json()["item_count"] == 2


def test_merge_of_another_users_cart_is_not_found(
    client: TestClient, session: Session, auth_headers
) -> None:
    """Un token altrui non si fonde e non rivela nulla: 404."""
    owner = f.make_user(session)
    intruder = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    owner_cart = f.make_cart(session, user=owner, items=((f.first_variant(product), 1),))

    response = client.post(
        f"{CART}/merge", headers=headers(owner_cart.token) | auth_headers(intruder)
    )
    assert response.status_code == 404


def test_merge_carries_the_coupon_when_the_user_cart_has_none(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=5_000, stock=10)
    f.make_coupon(session, code="SCONTO10", kind=CouponKind.PERCENT, value=1_000)
    f.make_cart(session, user=user)

    anon = new_cart(client)
    add(client, anon["token"], f.first_variant(product).id, 1)
    client.post(f"{CART}/coupon", headers=headers(anon["token"]), json={"code": "SCONTO10"})

    response = client.post(f"{CART}/merge", headers=headers(anon["token"]) | auth_headers(user))
    assert response.json()["coupon"]["code"] == "SCONTO10"
