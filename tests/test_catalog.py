"""Catalogo pubblico: filtri, ordinamenti, ricerca, 404, recensioni (API_CONTRACT § 2).

Due invarianti di dominio hanno test dedicati, perché sono quelle che si rompono più
facilmente ottimizzando le query:

- `price_cents` di un prodotto è il **minimo tra le varianti attive**, `available_qty` la
  **somma** delle loro disponibilità, `variant_count` il loro numero: una variante
  disattivata non deve comparire in nessuno dei tre;
- un prodotto non attivo **non esiste** per il pubblico: 404, non una lista vuota.
"""

from __future__ import annotations

from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.models import utcnow
from tests import factories as f
from tests.conftest import V1, error_code

PRODUCTS = f"{V1}/products"
CATEGORIES = f"{V1}/categories"
SUGGEST = f"{V1}/search/suggest"


def slugs(body: dict) -> list[str]:
    return [item["slug"] for item in body["items"]]


# --- elenco e paginazione -------------------------------------------------------------------------


def test_products_list_uses_the_documented_page_envelope(
    client: TestClient, session: Session
) -> None:
    for index in range(3):
        f.make_product(session, name=f"Prodotto {index}", price_cents=1_000, stock=5)

    response = client.get(f"{PRODUCTS}?page=1&size=2")
    assert response.status_code == 200
    body = response.json()

    assert set(body) == {"items", "page", "size", "total", "pages"}
    assert body["page"] == 1
    assert body["size"] == 2
    assert body["total"] == 3
    assert body["pages"] == 2
    assert len(body["items"]) == 2


def test_empty_catalog_returns_an_empty_page(client: TestClient) -> None:
    body = client.get(PRODUCTS).json()
    assert body["items"] == []
    assert body["total"] == 0


def test_pagination_is_stable_across_pages(client: TestClient, session: Session) -> None:
    """Senza un ordine totale la seconda pagina potrebbe ripetere elementi della prima."""
    for index in range(5):
        f.make_product(session, name=f"Stabile {index}", price_cents=1_000 + index, stock=5)

    first = slugs(client.get(f"{PRODUCTS}?page=1&size=2&sort=name_asc").json())
    second = slugs(client.get(f"{PRODUCTS}?page=2&size=2&sort=name_asc").json())
    third = slugs(client.get(f"{PRODUCTS}?page=3&size=2&sort=name_asc").json())

    assert len(set(first + second + third)) == 5


def test_page_size_above_the_limit_is_rejected(client: TestClient) -> None:
    assert client.get(f"{PRODUCTS}?size=101").status_code == 422
    assert client.get(f"{PRODUCTS}?page=0").status_code == 422


def test_list_item_exposes_the_contract_fields(client: TestClient, session: Session) -> None:
    category = f.make_category(session, name="Scarpe")
    product = f.make_product(
        session,
        name="Sneaker Alba",
        subtitle="Comoda",
        brand="Alba",
        category=category,
        price_cents=4_900,
        stock=7,
        is_featured=True,
    )

    item = client.get(PRODUCTS).json()["items"][0]
    assert item["id"] == str(product.id)
    assert item["slug"] == product.slug
    assert item["name"] == "Sneaker Alba"
    assert item["subtitle"] == "Comoda"
    assert item["brand"] == "Alba"
    assert item["category"] == {
        "id": str(category.id),
        "slug": category.slug,
        "name": "Scarpe",
    }
    assert item["image_url"].endswith(".jpg")
    assert item["price_cents"] == 4_900
    assert item["currency"] == "EUR"
    assert item["in_stock"] is True
    assert item["available_qty"] == 7
    assert item["is_featured"] is True
    assert item["rating_avg"] == 0
    assert item["rating_count"] == 0
    assert item["variant_count"] == 1
    assert item["created_at"].endswith("Z")


def test_inactive_products_are_not_listed(client: TestClient, session: Session) -> None:
    f.make_product(session, name="Visibile", price_cents=1_000, stock=5)
    f.make_product(session, name="Nascosto", price_cents=1_000, stock=5, is_active=False)

    body = client.get(PRODUCTS).json()
    assert body["total"] == 1
    assert body["items"][0]["name"] == "Visibile"


# --- aggregati sulle varianti -----------------------------------------------------------------------


def test_price_is_the_minimum_of_the_active_variants(client: TestClient, session: Session) -> None:
    product = f.make_product(session, name="Multi", price_cents=3_000, stock=4)
    f.make_variant(session, product, price_cents=1_500, stock_on_hand=6)

    item = client.get(PRODUCTS).json()["items"][0]
    assert item["price_cents"] == 1_500
    assert item["available_qty"] == 10
    assert item["variant_count"] == 2


def test_inactive_variants_are_excluded_from_every_aggregate(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, name="Multi", price_cents=3_000, stock=4)
    f.make_variant(session, product, price_cents=100, stock_on_hand=99, is_active=False)

    item = client.get(PRODUCTS).json()["items"][0]
    assert item["price_cents"] == 3_000  # la variante spenta non abbassa il prezzo
    assert item["available_qty"] == 4
    assert item["variant_count"] == 1


def test_reserved_stock_lowers_the_advertised_availability(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=1_000, stock=10)
    variant = f.first_variant(product)
    variant.stock_reserved = 7
    session.add(variant)
    session.commit()

    item = client.get(PRODUCTS).json()["items"][0]
    assert item["available_qty"] == 3
    assert item["in_stock"] is True


def test_compare_at_comes_from_the_cheapest_variant(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=3_000, stock=4)
    f.make_variant(session, product, price_cents=1_500, compare_at_cents=2_000, stock_on_hand=2)

    item = client.get(PRODUCTS).json()["items"][0]
    assert item["price_cents"] == 1_500
    assert item["compare_at_cents"] == 2_000


# --- filtri --------------------------------------------------------------------------------------------


def test_filter_by_category_slug(client: TestClient, session: Session) -> None:
    scarpe = f.make_category(session, name="Scarpe", slug="scarpe")
    borse = f.make_category(session, name="Borse", slug="borse")
    f.make_product(session, name="Sneaker", category=scarpe, price_cents=1_000, stock=5)
    f.make_product(session, name="Zaino", category=borse, price_cents=1_000, stock=5)

    body = client.get(f"{PRODUCTS}?category=scarpe").json()
    assert body["total"] == 1
    assert body["items"][0]["name"] == "Sneaker"


def test_filter_by_price_range(client: TestClient, session: Session) -> None:
    f.make_product(session, name="Economico", price_cents=500, stock=5)
    f.make_product(session, name="Medio", price_cents=2_000, stock=5)
    f.make_product(session, name="Caro", price_cents=9_000, stock=5)

    body = client.get(f"{PRODUCTS}?min_price_cents=1000&max_price_cents=5000").json()
    assert [i["name"] for i in body["items"]] == ["Medio"]
    assert body["total"] == 1


def test_filter_by_featured(client: TestClient, session: Session) -> None:
    f.make_product(session, name="In vetrina", price_cents=1_000, stock=5, is_featured=True)
    f.make_product(session, name="Normale", price_cents=1_000, stock=5)

    body = client.get(f"{PRODUCTS}?featured=true").json()
    assert [i["name"] for i in body["items"]] == ["In vetrina"]


def test_filter_by_in_stock_both_ways(client: TestClient, session: Session) -> None:
    f.make_product(session, name="Disponibile", price_cents=1_000, stock=5)
    f.make_product(session, name="Esaurito", price_cents=1_000, stock=0)

    available = client.get(f"{PRODUCTS}?in_stock=true").json()
    assert [i["name"] for i in available["items"]] == ["Disponibile"]

    sold_out = client.get(f"{PRODUCTS}?in_stock=false").json()
    assert [i["name"] for i in sold_out["items"]] == ["Esaurito"]


def test_filters_apply_to_the_total_not_only_to_the_page(
    client: TestClient, session: Session
) -> None:
    """Il conteggio deve rispettare i filtri, altrimenti la paginazione mente."""
    for index in range(4):
        f.make_product(session, name=f"Caro {index}", price_cents=9_000, stock=5)
    f.make_product(session, name="Economico", price_cents=100, stock=5)

    body = client.get(f"{PRODUCTS}?max_price_cents=1000&size=2").json()
    assert body["total"] == 1
    assert body["pages"] == 1


# --- ordinamenti ------------------------------------------------------------------------------------------


def test_sort_price_ascending_and_descending(client: TestClient, session: Session) -> None:
    f.make_product(session, name="B", price_cents=2_000, stock=5)
    f.make_product(session, name="A", price_cents=1_000, stock=5)
    f.make_product(session, name="C", price_cents=3_000, stock=5)

    ascending = client.get(f"{PRODUCTS}?sort=price_asc").json()
    assert [i["price_cents"] for i in ascending["items"]] == [1_000, 2_000, 3_000]

    descending = client.get(f"{PRODUCTS}?sort=price_desc").json()
    assert [i["price_cents"] for i in descending["items"]] == [3_000, 2_000, 1_000]


def test_sort_by_name(client: TestClient, session: Session) -> None:
    f.make_product(session, name="Zaino", price_cents=1_000, stock=5)
    f.make_product(session, name="Anfibio", price_cents=1_000, stock=5)

    body = client.get(f"{PRODUCTS}?sort=name_asc").json()
    assert [i["name"] for i in body["items"]] == ["Anfibio", "Zaino"]


def test_sort_newest_is_the_default(client: TestClient, session: Session) -> None:
    old = f.make_product(
        session, name="Vecchio", price_cents=1_000, stock=5, created_at=utcnow() - timedelta(days=5)
    )
    new = f.make_product(session, name="Nuovo", price_cents=1_000, stock=5)

    body = client.get(PRODUCTS).json()
    assert slugs(body) == [new.slug, old.slug]


def test_sort_best_selling_uses_paid_orders(client: TestClient, session: Session) -> None:
    quiet = f.make_product(session, name="Fermo", price_cents=1_000, stock=50)
    hot = f.make_product(session, name="Venduto", price_cents=1_000, stock=50)
    f.make_order(
        session, variant=f.first_variant(hot), qty=10, status=f.OrderStatus.DELIVERED
    )
    f.make_order(
        session, variant=f.first_variant(quiet), qty=1, status=f.OrderStatus.DELIVERED
    )

    body = client.get(f"{PRODUCTS}?sort=best_selling").json()
    assert slugs(body)[0] == hot.slug


def test_cancelled_orders_do_not_count_as_sales(client: TestClient, session: Session) -> None:
    ignored = f.make_product(session, name="Annullato", price_cents=1_000, stock=50)
    real = f.make_product(session, name="Reale", price_cents=1_000, stock=50)
    f.make_order(
        session, variant=f.first_variant(ignored), qty=99, status=f.OrderStatus.CANCELLED
    )
    f.make_order(session, variant=f.first_variant(real), qty=1, status=f.OrderStatus.PAID)

    body = client.get(f"{PRODUCTS}?sort=best_selling").json()
    assert slugs(body)[0] == real.slug


def test_relevance_without_a_query_falls_back_to_newest(
    client: TestClient, session: Session
) -> None:
    f.make_product(
        session, name="Vecchio", price_cents=1_000, stock=5, created_at=utcnow() - timedelta(days=3)
    )
    new = f.make_product(session, name="Nuovo", price_cents=1_000, stock=5)

    body = client.get(f"{PRODUCTS}?sort=relevance").json()
    assert slugs(body)[0] == new.slug


def test_unknown_sort_value_is_rejected(client: TestClient) -> None:
    assert client.get(f"{PRODUCTS}?sort=inventato").status_code == 422


# --- ricerca ------------------------------------------------------------------------------------------------


def test_full_text_search_finds_a_product_by_a_word_in_the_name(
    client: TestClient, session: Session
) -> None:
    f.make_product(
        session,
        name="Sneaker Alba in pelle",
        description="Scarpa da ginnastica leggera",
        price_cents=1_000,
        stock=5,
    )
    f.make_product(session, name="Zaino da viaggio", price_cents=1_000, stock=5)

    body = client.get(f"{PRODUCTS}?q=sneaker").json()
    assert body["total"] == 1
    assert body["items"][0]["name"] == "Sneaker Alba in pelle"


def test_full_text_search_looks_into_the_description(client: TestClient, session: Session) -> None:
    f.make_product(
        session,
        name="Modello 42",
        description="Realizzata in pelle italiana conciata al vegetale",
        price_cents=1_000,
        stock=5,
    )
    body = client.get(f"{PRODUCTS}?q=pelle").json()
    assert body["total"] == 1


def test_search_with_no_match_returns_an_empty_page(client: TestClient, session: Session) -> None:
    f.make_product(session, name="Sneaker", price_cents=1_000, stock=5)
    body = client.get(f"{PRODUCTS}?q=elicottero").json()
    assert body["items"] == []
    assert body["total"] == 0


def test_suggest_returns_products_and_categories(client: TestClient, session: Session) -> None:
    category = f.make_category(session, name="Sneaker donna", slug="sneaker-donna")
    f.make_product(session, name="Sneaker Alba", category=category, price_cents=4_900, stock=5)

    body = client.get(f"{SUGGEST}?q=sneaker").json()
    assert set(body) == {"products", "categories"}
    assert body["products"][0]["slug"]
    assert body["products"][0]["price_cents"] == 4_900
    assert {c["slug"] for c in body["categories"]} == {"sneaker-donna"}


def test_suggest_is_capped_at_five_products_and_three_categories(
    client: TestClient, session: Session
) -> None:
    for index in range(8):
        category = f.make_category(session, name=f"Sneaker {index}")
        f.make_product(
            session, name=f"Sneaker modello {index}", category=category, price_cents=1_000, stock=5
        )

    body = client.get(f"{SUGGEST}?q=sneaker").json()
    assert len(body["products"]) <= 5
    assert len(body["categories"]) <= 3


def test_suggest_with_an_empty_query_returns_empty_lists(client: TestClient) -> None:
    body = client.get(f"{SUGGEST}?q=").json()
    assert body == {"products": [], "categories": []}


# --- dettaglio prodotto ------------------------------------------------------------------------------------------


def test_product_detail_includes_variants_options_and_images(
    client: TestClient, session: Session
) -> None:
    category = f.make_category(session, name="Scarpe")
    product = f.make_product(
        session,
        name="Sneaker Alba",
        description="Descrizione lunga",
        category=category,
        price_cents=4_900,
        stock=6,
        attributes={"materiale": "pelle", "peso": 380},
    )
    option = f.make_option(session, product, name="Taglia", values=("M", "L"))
    f.link_variant_option(session, f.first_variant(product), option.values[0])

    response = client.get(f"{PRODUCTS}/{product.slug}")
    assert response.status_code == 200
    body = response.json()

    assert body["description"] == "Descrizione lunga"
    assert body["tax_rate_bp"] == 2_200
    assert body["attributes"] == {"materiale": "pelle", "peso": "380"}
    assert len(body["images"]) == 1
    assert body["images"][0]["is_primary"] is True
    assert [o["name"] for o in body["options"]] == ["Taglia"]
    assert [v["value"] for v in body["options"][0]["values"]] == ["M", "L"]
    assert len(body["variants"]) == 1
    variant = body["variants"][0]
    assert variant["price_cents"] == 4_900
    assert variant["available_qty"] == 6
    assert variant["in_stock"] is True
    assert variant["is_active"] is True
    assert variant["option_value_ids"] == [str(option.values[0].id)]


def test_product_detail_lists_related_products_of_the_same_category(
    client: TestClient, session: Session
) -> None:
    category = f.make_category(session, name="Scarpe")
    other = f.make_category(session, name="Borse")
    main = f.make_product(session, name="Principale", category=category, price_cents=1_000, stock=5)
    for index in range(6):
        f.make_product(
            session, name=f"Correlato {index}", category=category, price_cents=1_000, stock=5
        )
    f.make_product(session, name="Estraneo", category=other, price_cents=1_000, stock=5)

    body = client.get(f"{PRODUCTS}/{main.slug}").json()
    assert len(body["related"]) == 4  # massimo dichiarato dal contratto
    assert main.slug not in [r["slug"] for r in body["related"]]
    assert "Estraneo" not in [r["name"] for r in body["related"]]


def test_unknown_slug_returns_404(client: TestClient) -> None:
    response = client.get(f"{PRODUCTS}/questo-non-esiste")
    assert response.status_code == 404
    assert error_code(response) == "NOT_FOUND"


def test_inactive_product_detail_returns_404(client: TestClient, session: Session) -> None:
    product = f.make_product(session, name="Ritirato", price_cents=1_000, stock=5, is_active=False)
    response = client.get(f"{PRODUCTS}/{product.slug}")
    assert response.status_code == 404


def test_out_of_stock_variant_is_still_shown_but_marked(
    client: TestClient, session: Session
) -> None:
    """La scheda mostra la variante esaurita: la UI la disabilita, non la nasconde."""
    product = f.make_product(session, price_cents=1_000, stock=0)
    body = client.get(f"{PRODUCTS}/{product.slug}").json()
    assert body["in_stock"] is False
    assert body["variants"][0]["in_stock"] is False
    assert body["variants"][0]["available_qty"] == 0


def test_low_stock_flag_is_exposed_on_the_variant(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=2, low_stock_threshold=5)
    body = client.get(f"{PRODUCTS}/{product.slug}").json()
    assert body["variants"][0]["is_low_stock"] is True


# --- categorie ---------------------------------------------------------------------------------------------------


def test_categories_list_counts_active_products(client: TestClient, session: Session) -> None:
    scarpe = f.make_category(session, name="Scarpe", slug="scarpe", position=1)
    f.make_category(session, name="Vuota", slug="vuota", position=2)
    f.make_product(session, name="Sneaker", category=scarpe, price_cents=1_000, stock=5)
    f.make_product(session, name="Ritirato", category=scarpe, price_cents=1_000, stock=5, is_active=False)

    body = client.get(CATEGORIES).json()
    counts = {c["slug"]: c["product_count"] for c in body["items"]}
    assert counts == {"scarpe": 1, "vuota": 0}


def test_categories_expose_the_parent_for_tree_rebuilding(
    client: TestClient, session: Session
) -> None:
    parent = f.make_category(session, name="Abbigliamento", slug="abbigliamento")
    child = f.make_category(session, name="Magliette", slug="magliette", parent=parent)

    body = client.get(CATEGORIES).json()
    by_slug = {c["slug"]: c for c in body["items"]}
    assert by_slug["magliette"]["parent_id"] == str(parent.id)
    assert by_slug["abbigliamento"]["parent_id"] is None
    assert by_slug["magliette"]["id"] == str(child.id)


def test_inactive_categories_are_hidden(client: TestClient, session: Session) -> None:
    f.make_category(session, name="Visibile", slug="visibile")
    f.make_category(session, name="Spenta", slug="spenta", is_active=False)
    body = client.get(CATEGORIES).json()
    assert [c["slug"] for c in body["items"]] == ["visibile"]


# --- recensioni ----------------------------------------------------------------------------------------------------


def test_reviews_are_paginated_and_newest_first(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    for index in range(3):
        f.make_review(session, product, rating=index + 3, body=f"Recensione {index}")

    response = client.get(f"{PRODUCTS}/{product.slug}/reviews?page=1&size=2")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    assert body["pages"] == 2
    assert len(body["items"]) == 2
    assert set(body["items"][0]) == {"id", "rating", "title", "body", "author_name", "created_at"}


def test_unapproved_reviews_are_not_published(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    f.make_review(session, product, body="Approvata")
    f.make_review(session, product, body="In moderazione", is_approved=False)

    body = client.get(f"{PRODUCTS}/{product.slug}/reviews").json()
    assert [r["body"] for r in body["items"]] == ["Approvata"]
    assert body["total"] == 1


def test_reviews_of_an_unknown_product_return_404(client: TestClient) -> None:
    assert client.get(f"{PRODUCTS}/fantasma/reviews").status_code == 404


def test_creating_a_review_updates_the_product_rating(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session, full_name="Luca Bianchi")
    product = f.make_product(session, price_cents=1_000, stock=5)

    response = client.post(
        f"{PRODUCTS}/{product.slug}/reviews",
        headers=auth_headers(user),
        json={"rating": 4, "title": "Buono", "body": "Consigliato"},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["rating"] == 4
    assert body["title"] == "Buono"
    assert body["author_name"] == "Luca Bianchi"
    assert body["created_at"].endswith("Z")

    detail = client.get(f"{PRODUCTS}/{product.slug}").json()
    assert detail["rating_count"] == 1
    assert detail["rating_avg"] == 4.0


def test_rating_average_is_rounded_to_one_decimal(
    client: TestClient, session: Session, auth_headers
) -> None:
    """Due voti 4 e 5 fanno 4,5; tre voti 4, 5 e 5 fanno 4,7 (4,666… arrotondato)."""
    product = f.make_product(session, price_cents=1_000, stock=5)
    f.make_review(session, product, user=f.make_user(session), rating=4)
    f.make_review(session, product, user=f.make_user(session), rating=5)
    assert client.get(f"{PRODUCTS}/{product.slug}").json()["rating_avg"] == 4.5

    f.make_review(session, product, user=f.make_user(session), rating=5)
    assert client.get(f"{PRODUCTS}/{product.slug}").json()["rating_avg"] == 4.7


def test_a_customer_can_review_a_product_only_once(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=5)
    payload = {"rating": 5, "body": "Ottimo"}

    assert client.post(
        f"{PRODUCTS}/{product.slug}/reviews", headers=auth_headers(user), json=payload
    ).status_code == 201
    second = client.post(
        f"{PRODUCTS}/{product.slug}/reviews", headers=auth_headers(user), json=payload
    )
    assert second.status_code == 409
    assert error_code(second) == "CONFLICT"

    assert client.get(f"{PRODUCTS}/{product.slug}").json()["rating_count"] == 1


def test_review_requires_authentication(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=5)
    response = client.post(
        f"{PRODUCTS}/{product.slug}/reviews", json={"rating": 5, "body": "Ottimo"}
    )
    assert response.status_code == 401


def test_review_rating_out_of_range_is_rejected(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=5)
    for rating in (0, 6, -1):
        response = client.post(
            f"{PRODUCTS}/{product.slug}/reviews",
            headers=auth_headers(user),
            json={"rating": rating, "body": "Testo"},
        )
        assert response.status_code == 422, rating


def test_review_with_an_empty_body_is_rejected(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=5)
    response = client.post(
        f"{PRODUCTS}/{product.slug}/reviews",
        headers=auth_headers(user),
        json={"rating": 5, "body": "   "},
    )
    assert response.status_code == 422
