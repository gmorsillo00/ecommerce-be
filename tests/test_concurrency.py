"""Concorrenza reale: due connessioni, due thread, un solo pezzo in magazzino.

Questi test non usano mock né monkeypatch: aprono **connessioni Postgres separate** e si
sincronizzano con una `Barrier`, così i due checkout arrivano insieme sul `SELECT ...
FOR UPDATE`. È l'unico modo di verificare che il lock pessimistico funzioni: con SQLite,
o con una sessione condivisa, questi test passerebbero anche su codice rotto.

Ogni sessione imposta uno `statement_timeout`: se il lock non venisse mai rilasciato il
test fallirebbe in pochi secondi invece di appendere la suite.
"""

from __future__ import annotations

import threading
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session, func, select

from app.core.errors import AppError
from app.db.session import SessionFactory
from app.main import app
from app.models import Cart, Coupon, CouponKind, Order, ShippingMethod
from app.services import analytics, checkout, orders
from app.services import auth as auth_service
from tests import factories as f
from tests.conftest import ADDRESS, V1, idem_key

pytestmark = pytest.mark.concurrency

#: Le operazioni bloccate su un lock devono cedere, non appendere la suite.
STATEMENT_TIMEOUT = "15s"
JOIN_TIMEOUT = 30.0


def _worker_session() -> Session:
    db = SessionFactory()
    db.execute(text(f"SET statement_timeout = '{STATEMENT_TIMEOUT}'"))
    return db


def _run(targets: list, *, timeout: float = JOIN_TIMEOUT) -> None:
    threads = [threading.Thread(target=t, name=f"worker-{i}") for i, t in enumerate(targets)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=timeout)
        assert not thread.is_alive(), "thread bloccato: probabile deadlock o lock non rilasciato"


def _place_order_worker(
    cart_id: uuid.UUID, barrier: threading.Barrier, results: dict, slot: int
) -> None:
    """Un checkout completo su una connessione propria, con commit vero."""
    db = _worker_session()
    try:
        cart = db.get(Cart, cart_id)
        assert cart is not None
        barrier.wait(timeout=JOIN_TIMEOUT)
        checkout.place_order(
            db,
            cart=cart,
            email=f"cliente{slot}@alba.test",
            shipping_address=dict(ADDRESS),
            billing_address=None,
            shipping_method=ShippingMethod.STANDARD,
            customer_note=None,
            user=None,
        )
        db.commit()
        results[slot] = "OK"
    except AppError as exc:
        db.rollback()
        results[slot] = exc.code
    except Exception as exc:  # pragma: no cover - diagnostica se il lock si rompe
        db.rollback()
        results[slot] = f"{type(exc).__name__}: {exc}"
    finally:
        db.close()


# --- oversell -----------------------------------------------------------------------------------


def test_two_customers_buying_the_last_unit_only_one_wins(session: Session) -> None:
    """L'ultimo pezzo si vende una volta sola: l'altro cliente riceve `OUT_OF_STOCK`.

    È il test che giustifica `SELECT ... FOR UPDATE` in `inventory.lock_variants`: senza
    il lock, entrambe le transazioni leggerebbero `available = 1` e venderebbero.
    """
    product = f.make_product(session, price_cents=4_900, stock=1)
    variant = f.first_variant(product)
    first_cart = f.make_cart(session, items=((variant, 1),))
    second_cart = f.make_cart(session, items=((variant, 1),))

    barrier = threading.Barrier(2)
    results: dict[int, str] = {}
    _run(
        [
            lambda: _place_order_worker(first_cart.id, barrier, results, 0),
            lambda: _place_order_worker(second_cart.id, barrier, results, 1),
        ]
    )

    assert sorted(results.values()) == ["OK", "OUT_OF_STOCK"], results

    session.expire_all()
    assert int(session.execute(select(func.count()).select_from(Order)).scalar_one()) == 1
    session.refresh(variant)
    assert variant.stock_on_hand == 1  # riservato, non ancora scaricato
    assert variant.stock_reserved == 1
    assert variant.available_qty == 0


def test_three_customers_on_two_units_sell_exactly_two(session: Session) -> None:
    """Con 2 pezzi e 3 acquirenti si vendono 2 pezzi: né 1 né 3."""
    product = f.make_product(session, price_cents=1_000, stock=2)
    variant = f.first_variant(product)
    carts = [f.make_cart(session, items=((variant, 1),)) for _ in range(3)]

    barrier = threading.Barrier(3)
    results: dict[int, str] = {}
    _run(
        [
            (lambda cid=cart.id, slot=i: _place_order_worker(cid, barrier, results, slot))
            for i, cart in enumerate(carts)
        ]
    )

    assert sorted(results.values()) == ["OK", "OK", "OUT_OF_STOCK"], results
    session.expire_all()
    session.refresh(variant)
    assert variant.stock_reserved == 2
    assert int(session.execute(select(func.count()).select_from(Order)).scalar_one()) == 2


def test_concurrent_checkouts_on_different_products_both_succeed(session: Session) -> None:
    """Il lock non deve serializzare inutilmente chi non si contende nulla."""
    first = f.first_variant(f.make_product(session, name="Uno", price_cents=1_000, stock=5))
    second = f.first_variant(f.make_product(session, name="Due", price_cents=1_000, stock=5))
    cart_a = f.make_cart(session, items=((first, 1),))
    cart_b = f.make_cart(session, items=((second, 1),))

    barrier = threading.Barrier(2)
    results: dict[int, str] = {}
    _run(
        [
            lambda: _place_order_worker(cart_a.id, barrier, results, 0),
            lambda: _place_order_worker(cart_b.id, barrier, results, 1),
        ]
    )
    assert sorted(results.values()) == ["OK", "OK"], results


def test_crossed_multi_variant_checkouts_do_not_deadlock(session: Session) -> None:
    """Due carrelli con le stesse due varianti in ordine opposto.

    `lock_variants` ordina gli id: i due checkout prendono i lock nella stessa sequenza e
    si mettono in coda invece di andare in deadlock incrociato.
    """
    product = f.make_product(session, price_cents=1_000, stock=5, variants=2)
    a, b = sorted(product.variants, key=lambda v: v.position)
    cart_a = f.make_cart(session, items=((a, 1), (b, 1)))
    cart_b = f.make_cart(session, items=((b, 1), (a, 1)))

    barrier = threading.Barrier(2)
    results: dict[int, str] = {}
    _run(
        [
            lambda: _place_order_worker(cart_a.id, barrier, results, 0),
            lambda: _place_order_worker(cart_b.id, barrier, results, 1),
        ]
    )
    assert sorted(results.values()) == ["OK", "OK"], results


# --- numeri d'ordine -----------------------------------------------------------------------------


def test_order_numbers_stay_unique_under_concurrency(session: Session) -> None:
    """La sequenza Postgres è l'unica sorgente: `MAX(number)+1` produrrebbe duplicati."""
    numbers: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker() -> None:
        db = _worker_session()
        try:
            barrier.wait(timeout=JOIN_TIMEOUT)
            number = orders.generate_order_number(db)
            db.commit()
            with lock:
                numbers.append(number)
        finally:
            db.close()

    _run([worker for _ in range(8)])

    assert len(numbers) == 8
    assert len(set(numbers)) == 8


# --- coupon --------------------------------------------------------------------------------------


def test_coupon_usage_limit_holds_under_concurrency(session: Session) -> None:
    """Classico lost update: senza `FOR UPDATE` sul coupon il limite globale salterebbe."""
    product = f.make_product(session, price_cents=5_000, stock=50)
    variant = f.first_variant(product)
    f.make_coupon(
        session, code="UNICO", kind=CouponKind.PERCENT, value=1_000, usage_limit=1, used_count=0
    )
    cart_a = f.make_cart(session, items=((variant, 1),), coupon_code="UNICO")
    cart_b = f.make_cart(session, items=((variant, 1),), coupon_code="UNICO")

    barrier = threading.Barrier(2)
    results: dict[int, str] = {}
    _run(
        [
            lambda: _place_order_worker(cart_a.id, barrier, results, 0),
            lambda: _place_order_worker(cart_b.id, barrier, results, 1),
        ]
    )

    assert sorted(results.values()) == ["COUPON_INVALID", "OK"], results
    session.expire_all()
    coupon = session.exec(select(Coupon).where(Coupon.code == "UNICO")).one()
    assert coupon.used_count == 1


# --- rotazione dei refresh token ------------------------------------------------------------------


def test_concurrent_refresh_rotation_lets_exactly_one_through(session: Session) -> None:
    """Due richieste con lo **stesso** refresh: una ruota, l'altra è trattata come furto.

    Senza `SELECT ... FOR UPDATE` in `_find_session` entrambe vedrebbero
    `revoked_at IS NULL`, ruoterebbero, e il rilevamento del riuso non scatterebbe.
    """
    user = f.make_user(session)
    _, _, refresh_token = auth_service.issue_tokens(session, user)

    barrier = threading.Barrier(2)
    results: dict[int, str] = {}
    lock = threading.Lock()

    def worker(slot: int) -> None:
        db = _worker_session()
        try:
            barrier.wait(timeout=JOIN_TIMEOUT)
            auth_service.rotate_refresh(db, refresh_token)
            with lock:
                results[slot] = "OK"
        except AppError as exc:
            db.rollback()
            with lock:
                results[slot] = exc.code
        finally:
            db.close()

    _run([lambda: worker(0), lambda: worker(1)])

    assert sorted(results.values()) == ["OK", "UNAUTHENTICATED"], results


# --- idempotenza sotto concorrenza -----------------------------------------------------------------


def test_double_click_on_checkout_creates_one_order(session: Session) -> None:
    """Stessa `Idempotency-Key` da due thread: un solo ordine, mai due.

    La seconda richiesta può legittimamente ricevere la risposta memorizzata (201) o un
    409 `REQUEST_IN_PROGRESS` se arriva mentre la prima è ancora in volo: quel che non è
    negoziabile è il numero di ordini creati.
    """
    product = f.make_product(session, price_cents=1_000, stock=10)
    variant = f.first_variant(product)
    cart_token = f.make_cart(session, items=((variant, 1),)).token
    key = idem_key("doppio-click")

    body = {
        "email": "cliente@alba.test",
        "shipping_address": dict(ADDRESS),
        "billing_address": None,
        "shipping_method": "standard",
        "customer_note": None,
        "create_account": False,
    }
    headers = {"X-Cart-Token": cart_token, "Idempotency-Key": key}

    statuses: list[int] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def worker() -> None:
        with TestClient(app) as local:
            barrier.wait(timeout=JOIN_TIMEOUT)
            response = local.post(f"{V1}/checkout", headers=headers, json=body)
            with lock:
                statuses.append(response.status_code)

    _run([worker, worker])

    session.expire_all()
    assert int(session.execute(select(func.count()).select_from(Order)).scalar_one()) == 1
    assert 201 in statuses
    assert all(code in (201, 409) for code in statuses), statuses
    session.refresh(variant)
    assert variant.stock_reserved == 1


def test_concurrent_stock_adjustment_and_checkout_never_oversells(session: Session) -> None:
    """Un admin abbassa la giacenza mentre parte un checkout: nessuna vendita in rosso."""
    product = f.make_product(session, price_cents=1_000, stock=3)
    variant = f.first_variant(product)
    cart = f.make_cart(session, items=((variant, 3),))

    barrier = threading.Barrier(2)
    results: dict[int, str] = {}

    def adjust() -> None:
        db = _worker_session()
        try:
            barrier.wait(timeout=JOIN_TIMEOUT)
            analytics.set_variant_stock(db, variant.id, 1)
            results[1] = "ADJUSTED"
        except AppError as exc:
            db.rollback()
            results[1] = exc.code
        finally:
            db.close()

    _run([lambda: _place_order_worker(cart.id, barrier, results, 0), adjust])

    session.expire_all()
    session.refresh(variant)
    # Qualunque ordine sia stato interlacciato, l'invariante del magazzino tiene.
    assert variant.stock_reserved <= variant.stock_on_hand
    assert variant.available_qty >= 0
    assert results[0] in {"OK", "OUT_OF_STOCK"}, results
