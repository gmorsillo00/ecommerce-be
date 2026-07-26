"""Macchina a stati dell'ordine: transizioni legali, illegali, attori, audit.

Sorgente di verità: `docs/ORDER_STATE_MACHINE.md`. La tabella delle transizioni è
ricopiata **a mano** in questo file (`DOCUMENTED_TRANSITIONS`) e confrontata con quella
del codice: se qualcuno cambia il codice senza aggiornare il documento, o viceversa, il
test lo dice subito.

Ogni transizione riuscita deve lasciare **una** riga in `order_events`; ogni transizione
non prevista deve dare 409 `ILLEGAL_TRANSITION` e **nessun** evento.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, func, select

from app.core.errors import AppError
from app.models import (
    ActorType,
    OrderEvent,
    OrderStatus,
    PaymentStatus,
    RefundStatus,
    Variant,
)
from app.services import orders
from tests import factories as f
from tests.conftest import V1, error_code

S = OrderStatus

#: Ricopiata a mano da docs/ORDER_STATE_MACHINE.md § «Transizioni legali».
DOCUMENTED_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    S.PENDING_PAYMENT: {S.PAID, S.PAYMENT_FAILED, S.CANCELLED},
    S.PAYMENT_FAILED: {S.PENDING_PAYMENT, S.PAID, S.CANCELLED},
    S.PAID: {S.PROCESSING, S.CANCELLED, S.REFUNDED, S.PARTIALLY_REFUNDED},
    S.PROCESSING: {S.SHIPPED, S.CANCELLED, S.REFUNDED, S.PARTIALLY_REFUNDED},
    S.SHIPPED: {S.DELIVERED, S.REFUNDED, S.PARTIALLY_REFUNDED},
    S.DELIVERED: {S.REFUNDED, S.PARTIALLY_REFUNDED},
    S.PARTIALLY_REFUNDED: {S.REFUNDED},
    S.CANCELLED: set(),
    S.REFUNDED: set(),
}

LEGAL_PAIRS = sorted(
    ((source, target) for source, targets in DOCUMENTED_TRANSITIONS.items() for target in targets),
    key=lambda pair: (str(pair[0]), str(pair[1])),
)
ILLEGAL_PAIRS = sorted(
    (
        (source, target)
        for source in S
        for target in S
        if target not in DOCUMENTED_TRANSITIONS[source]
    ),
    key=lambda pair: (str(pair[0]), str(pair[1])),
)

#: Prezzo e quantità scelti perché il totale (2000) sia divisibile a metà senza resti.
UNIT_PRICE = 1_000
QTY = 2
TOTAL = UNIT_PRICE * QTY

#: Stato del pagamento coerente con ciascuno stato dell'ordine.
PAYMENT_FOR_STATUS: dict[OrderStatus, PaymentStatus] = {
    S.PENDING_PAYMENT: PaymentStatus.REQUIRES_PAYMENT,
    S.PAYMENT_FAILED: PaymentStatus.FAILED,
    S.PAID: PaymentStatus.SUCCEEDED,
    S.PROCESSING: PaymentStatus.SUCCEEDED,
    S.SHIPPED: PaymentStatus.SUCCEEDED,
    S.DELIVERED: PaymentStatus.SUCCEEDED,
    S.CANCELLED: PaymentStatus.CANCELED,
    S.PARTIALLY_REFUNDED: PaymentStatus.SUCCEEDED,
    S.REFUNDED: PaymentStatus.SUCCEEDED,
}

#: Stati in cui la merce è già stata scaricata dal magazzino.
STOCK_CONSUMED_IN = {S.PAID, S.PROCESSING, S.SHIPPED, S.DELIVERED, S.PARTIALLY_REFUNDED, S.REFUNDED}


def build_order(session: Session, status: OrderStatus, *, stock: int = 10):
    """Ordine in `status` con tutte le precondizioni coerenti.

    - stati prima dell'incasso: stock **riservato**, `stock_on_hand` intatto;
    - stati dopo l'incasso: riservazione consumata, `stock_on_hand` già decrementato;
    - `partially_refunded` / `refunded`: riga in `refunds` e `refunded_total_cents`
      coerenti (la macchina a stati li verifica prima di accettare la transizione).
    """
    product = f.make_product(session, price_cents=UNIT_PRICE, stock=stock)
    variant = f.first_variant(product)
    consumed = status in STOCK_CONSUMED_IN

    order = f.make_order(
        session,
        variant=variant,
        qty=QTY,
        status=status,
        reserve_stock=not consumed,
        payment_status=PAYMENT_FOR_STATUS[status],
        tracking_number="BRT123" if status in {S.SHIPPED, S.DELIVERED} else None,
        carrier="BRT" if status in {S.SHIPPED, S.DELIVERED} else None,
        with_initial_event=False,
    )
    if consumed:
        variant.stock_on_hand = stock - QTY
        session.add(variant)
        session.commit()

    if status == S.PARTIALLY_REFUNDED:
        f.make_refund(session, order, amount_cents=TOTAL // 2)
    elif status == S.REFUNDED:
        f.make_refund(session, order, amount_cents=TOTAL)

    session.refresh(order)
    return order, variant


def events_of(session: Session, order) -> list[OrderEvent]:
    return orders.order_events(session, order)


def event_count(session: Session, order) -> int:
    return int(
        session.execute(
            select(func.count()).select_from(OrderEvent).where(OrderEvent.order_id == order.id)
        ).scalar_one()
    )


# --- la tabella --------------------------------------------------------------------------------


def test_code_transition_table_matches_the_documented_one() -> None:
    """`LEGAL_TRANSITIONS` è la tabella del documento, carattere per carattere."""
    from_code = {source: set(targets) for source, targets in orders.LEGAL_TRANSITIONS.items()}
    assert from_code == DOCUMENTED_TRANSITIONS


def test_terminal_states_have_no_outgoing_transitions() -> None:
    assert orders.LEGAL_TRANSITIONS[S.CANCELLED] == frozenset()
    assert orders.LEGAL_TRANSITIONS[S.REFUNDED] == frozenset()


def test_can_transition_agrees_with_the_table() -> None:
    for source in S:
        for target in S:
            assert orders.can_transition(source, target) is (
                target in DOCUMENTED_TRANSITIONS[source]
            )


# --- transizioni legali -------------------------------------------------------------------------


@pytest.mark.parametrize(("source", "target"), LEGAL_PAIRS, ids=lambda v: str(v))
def test_every_legal_transition_succeeds_and_writes_exactly_one_event(
    session: Session, source: OrderStatus, target: OrderStatus
) -> None:
    order, _ = build_order(session, source)
    if target == S.PARTIALLY_REFUNDED and source != S.PARTIALLY_REFUNDED:
        # Precondizione della macchina a stati: i rimborsi esistono già (li registra
        # l'endpoint di rimborso), la transizione li certifica.
        f.make_refund(session, order, amount_cents=TOTAL // 2)
        session.refresh(order)

    before = event_count(session, order)
    meta = {"tracking_number": "BRT999", "carrier": "BRT"} if target == S.SHIPPED else {}

    orders.transition(
        session, order, target, actor_type=ActorType.ADMIN, message="test", meta=dict(meta)
    )
    session.commit()
    session.refresh(order)

    assert OrderStatus(order.status) == target
    assert event_count(session, order) == before + 1

    last = events_of(session, order)[-1]
    assert OrderStatus(last.from_status) == source
    assert OrderStatus(last.to_status) == target
    assert ActorType(last.actor_type) == ActorType.ADMIN
    assert last.message == "test"


@pytest.mark.parametrize(("source", "target"), ILLEGAL_PAIRS, ids=lambda v: str(v))
def test_every_illegal_transition_is_a_conflict_and_changes_nothing(
    session: Session, source: OrderStatus, target: OrderStatus
) -> None:
    order, _ = build_order(session, source)
    before = event_count(session, order)

    with pytest.raises(AppError) as exc:
        orders.transition(session, order, target, actor_type=ActorType.ADMIN)
    session.rollback()
    session.refresh(order)

    assert exc.value.code == "ILLEGAL_TRANSITION"
    assert exc.value.status_code == 409
    assert exc.value.details == {"from_status": str(source), "to_status": str(target)}
    assert OrderStatus(order.status) == source
    assert event_count(session, order) == before


# --- effetti collaterali --------------------------------------------------------------------------


def test_paid_consumes_the_reservation_and_stamps_paid_at(session: Session) -> None:
    order, variant = build_order(session, S.PENDING_PAYMENT, stock=10)
    assert variant.stock_reserved == QTY

    orders.transition(session, order, S.PAID, actor_type=ActorType.WEBHOOK)
    session.commit()
    session.refresh(order)
    session.refresh(variant)

    assert order.paid_at is not None
    assert variant.stock_on_hand == 10 - QTY
    assert variant.stock_reserved == 0


def test_processing_has_no_side_effects(session: Session) -> None:
    order, variant = build_order(session, S.PAID, stock=10)
    on_hand = variant.stock_on_hand

    orders.transition(session, order, S.PROCESSING, actor_type=ActorType.ADMIN)
    session.commit()
    session.refresh(order)
    session.refresh(variant)

    assert order.shipped_at is None
    assert variant.stock_on_hand == on_hand


def test_shipped_requires_tracking_and_carrier(session: Session) -> None:
    order, _ = build_order(session, S.PROCESSING)
    with pytest.raises(AppError) as exc:
        orders.transition(session, order, S.SHIPPED, actor_type=ActorType.ADMIN)
    assert exc.value.code == "TRACKING_REQUIRED"
    assert exc.value.status_code == 422
    session.rollback()
    session.refresh(order)
    assert OrderStatus(order.status) == S.PROCESSING


def test_shipped_stores_tracking_and_records_it_in_the_event_meta(session: Session) -> None:
    order, _ = build_order(session, S.PROCESSING)
    orders.transition(
        session,
        order,
        S.SHIPPED,
        actor_type=ActorType.ADMIN,
        message="Spedito con BRT",
        meta={"tracking_number": "BRT0001", "carrier": "BRT"},
    )
    session.commit()
    session.refresh(order)

    assert order.tracking_number == "BRT0001"
    assert order.carrier == "BRT"
    assert order.shipped_at is not None
    last = events_of(session, order)[-1]
    assert last.meta["tracking_number"] == "BRT0001"
    assert last.meta["carrier"] == "BRT"


def test_delivered_stamps_delivered_at(session: Session) -> None:
    order, _ = build_order(session, S.SHIPPED)
    orders.transition(session, order, S.DELIVERED, actor_type=ActorType.ADMIN)
    session.commit()
    session.refresh(order)
    assert order.delivered_at is not None


def test_cancelling_before_payment_releases_the_reservation_without_restocking(
    session: Session,
) -> None:
    """La merce non era stata scaricata: si libera la riservazione e basta."""
    order, variant = build_order(session, S.PENDING_PAYMENT, stock=10)

    orders.transition(session, order, S.CANCELLED, actor_type=ActorType.ADMIN)
    session.commit()
    session.refresh(order)
    session.refresh(variant)

    assert order.cancelled_at is not None
    assert variant.stock_reserved == 0
    assert variant.stock_on_hand == 10  # nessun ripristino: non era mai uscita
    assert events_of(session, order)[-1].meta["reservations_released"] == 1


def test_cancelling_after_payment_restocks_and_refunds(session: Session) -> None:
    order, variant = build_order(session, S.PAID, stock=10)
    assert variant.stock_on_hand == 8

    orders.transition(session, order, S.CANCELLED, actor_type=ActorType.ADMIN)
    session.commit()
    session.refresh(order)
    session.refresh(variant)

    assert variant.stock_on_hand == 10  # merce mai partita: rientra
    assert order.refunded_total_cents == TOTAL
    meta = events_of(session, order)[-1].meta
    assert meta["restocked"] is True
    assert meta["refunded_cents"] == TOTAL


def test_refunded_from_paid_restocks_the_goods(session: Session) -> None:
    order, variant = build_order(session, S.PAID, stock=10)
    orders.transition(session, order, S.REFUNDED, actor_type=ActorType.WEBHOOK)
    session.commit()
    session.refresh(order)
    session.refresh(variant)

    assert order.refunded_total_cents == TOTAL
    assert variant.stock_on_hand == 10


def test_refunded_from_shipped_does_not_restock(session: Session) -> None:
    """La merce è partita: non si può rimetterla sullo scaffale con una transizione."""
    order, variant = build_order(session, S.SHIPPED, stock=10)
    assert variant.stock_on_hand == 8

    orders.transition(session, order, S.REFUNDED, actor_type=ActorType.WEBHOOK)
    session.commit()
    session.refresh(variant)
    assert variant.stock_on_hand == 8


def test_partially_refunded_requires_a_partial_refund_to_exist(session: Session) -> None:
    order, _ = build_order(session, S.PAID)
    with pytest.raises(AppError) as exc:
        orders.transition(session, order, S.PARTIALLY_REFUNDED, actor_type=ActorType.ADMIN)
    assert exc.value.code == "REFUND_AMOUNT_MISMATCH"
    assert exc.value.status_code == 409


def test_refunded_requires_the_refunds_to_add_up_to_the_total(session: Session) -> None:
    """Nessun incasso da restituire ⇒ non si può dichiarare rimborsato un ordine.

    Un ordine `paid` il cui pagamento non è mai stato catturato (incoerenza che può
    nascere da una riconciliazione manuale) non deve poter diventare `refunded`: il denaro
    deve muoversi davvero, altrimenti il totale rimborsato mentirebbe.
    """
    product = f.make_product(session, price_cents=UNIT_PRICE, stock=10)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        qty=QTY,
        status=S.PAID,
        payment_status=PaymentStatus.REQUIRES_PAYMENT,
    )

    with pytest.raises(AppError) as exc:
        orders.transition(session, order, S.REFUNDED, actor_type=ActorType.ADMIN)
    session.rollback()
    session.refresh(order)

    assert exc.value.code == "REFUND_AMOUNT_MISMATCH"
    assert exc.value.status_code == 409
    assert OrderStatus(order.status) == S.PAID
    assert order.refunded_total_cents == 0


# --- attori ---------------------------------------------------------------------------------------


def test_customer_can_only_cancel(session: Session) -> None:
    order, _ = build_order(session, S.PAID)
    with pytest.raises(AppError) as exc:
        orders.transition(session, order, S.PROCESSING, actor_type=ActorType.CUSTOMER)
    assert exc.value.code == "FORBIDDEN"
    assert exc.value.status_code == 403


@pytest.mark.parametrize("source", sorted(orders.CUSTOMER_CANCELLABLE_FROM, key=str))
def test_customer_can_cancel_before_the_goods_move(session: Session, source: OrderStatus) -> None:
    order, _ = build_order(session, source)
    orders.transition(session, order, S.CANCELLED, actor_type=ActorType.CUSTOMER)
    session.commit()
    session.refresh(order)
    assert OrderStatus(order.status) == S.CANCELLED


def test_customer_cannot_cancel_once_in_preparation(session: Session) -> None:
    order, _ = build_order(session, S.PROCESSING)
    with pytest.raises(AppError) as exc:
        orders.transition(session, order, S.CANCELLED, actor_type=ActorType.CUSTOMER)
    assert exc.value.code == "ILLEGAL_TRANSITION"


def test_webhook_cannot_ship_an_order(session: Session) -> None:
    order, _ = build_order(session, S.PROCESSING)
    with pytest.raises(AppError) as exc:
        orders.transition(
            session,
            order,
            S.SHIPPED,
            actor_type=ActorType.WEBHOOK,
            meta={"tracking_number": "X", "carrier": "BRT"},
        )
    assert exc.value.code == "FORBIDDEN"


@pytest.mark.parametrize(
    "target", [S.PAID, S.PAYMENT_FAILED, S.REFUNDED, S.PARTIALLY_REFUNDED], ids=str
)
def test_webhook_actor_is_allowed_on_payment_related_targets(target: OrderStatus) -> None:
    assert target in orders.ACTOR_TRANSITIONS[ActorType.WEBHOOK]


def test_admin_actor_is_allowed_on_every_status() -> None:
    assert orders.ACTOR_TRANSITIONS[ActorType.ADMIN] == frozenset(S)


# --- audit append-only ------------------------------------------------------------------------------


def test_events_accumulate_in_chronological_order(session: Session) -> None:
    order, _ = build_order(session, S.PENDING_PAYMENT)

    orders.transition(session, order, S.PAID, actor_type=ActorType.WEBHOOK)
    session.commit()
    orders.transition(session, order, S.PROCESSING, actor_type=ActorType.ADMIN)
    session.commit()
    orders.transition(
        session,
        order,
        S.SHIPPED,
        actor_type=ActorType.ADMIN,
        meta={"tracking_number": "BRT1", "carrier": "BRT"},
    )
    session.commit()
    orders.transition(session, order, S.DELIVERED, actor_type=ActorType.ADMIN)
    session.commit()

    chain = [(str(e.from_status), str(e.to_status)) for e in events_of(session, order)]
    assert chain == [
        ("pending_payment", "paid"),
        ("paid", "processing"),
        ("processing", "shipped"),
        ("shipped", "delivered"),
    ]


def test_append_event_can_record_something_that_is_not_a_transition(session: Session) -> None:
    """Secondo rimborso parziale su un ordine già `partially_refunded`: audit sì, stato no."""
    order, _ = build_order(session, S.PARTIALLY_REFUNDED)
    orders.append_event(
        session,
        order,
        from_status=S.PARTIALLY_REFUNDED,
        to_status=S.PARTIALLY_REFUNDED,
        actor_type=ActorType.ADMIN,
        message="Secondo rimborso parziale",
    )
    session.commit()
    session.refresh(order)
    assert OrderStatus(order.status) == S.PARTIALLY_REFUNDED
    assert event_count(session, order) == 1


# --- can_cancel -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (S.PENDING_PAYMENT, True),
        (S.PAYMENT_FAILED, True),
        (S.PAID, True),
        (S.PROCESSING, False),
        (S.SHIPPED, False),
        (S.DELIVERED, False),
        (S.CANCELLED, False),
        (S.REFUNDED, False),
        (S.PARTIALLY_REFUNDED, False),
    ],
    ids=lambda v: str(v),
)
def test_can_cancel_matches_the_contract(
    session: Session, status: OrderStatus, expected: bool
) -> None:
    order, _ = build_order(session, status)
    assert order.can_cancel is expected


# --- percorso HTTP ------------------------------------------------------------------------------------


def test_customer_cancel_endpoint_releases_the_reservation(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    variant = f.first_variant(product)
    order = f.make_order(
        session,
        variant=variant,
        qty=2,
        user=user,
        reserve_stock=True,
        payment_status=PaymentStatus.REQUIRES_PAYMENT,
    )

    response = client.post(f"{V1}/orders/{order.number}/cancel", headers=auth_headers(user))
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert response.json()["cancelled_at"] is not None
    assert response.json()["can_cancel"] is False

    session.expire_all()
    session.refresh(variant)
    assert variant.stock_reserved == 0


def test_customer_cancel_of_a_shipped_order_is_a_conflict(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        user=user,
        status=S.SHIPPED,
        payment_status=PaymentStatus.SUCCEEDED,
        tracking_number="BRT1",
        carrier="BRT",
    )

    response = client.post(f"{V1}/orders/{order.number}/cancel", headers=auth_headers(user))
    assert response.status_code == 409
    assert error_code(response) == "ILLEGAL_TRANSITION"


def test_customer_cannot_cancel_another_customers_order(
    client: TestClient, session: Session, auth_headers
) -> None:
    owner = f.make_user(session)
    intruder = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    order = f.make_order(session, variant=f.first_variant(product), user=owner)

    response = client.post(f"{V1}/orders/{order.number}/cancel", headers=auth_headers(intruder))
    assert response.status_code == 404


def test_double_cancel_is_a_conflict_and_does_not_double_release(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    variant = f.first_variant(product)
    order = f.make_order(session, variant=variant, qty=2, user=user, reserve_stock=True)

    assert client.post(f"{V1}/orders/{order.number}/cancel", headers=auth_headers(user)).status_code == 200
    second = client.post(f"{V1}/orders/{order.number}/cancel", headers=auth_headers(user))
    assert second.status_code == 409

    session.expire_all()
    session.refresh(variant)
    assert variant.stock_reserved == 0
    assert variant.stock_on_hand == 10


def test_order_detail_exposes_the_event_chain(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    order = f.make_order(session, variant=f.first_variant(product), user=user, reserve_stock=True)
    client.post(f"{V1}/orders/{order.number}/cancel", headers=auth_headers(user))

    body = client.get(f"{V1}/orders/{order.number}", headers=auth_headers(user)).json()
    assert body["events"][-1]["to_status"] == "cancelled"
    assert body["events"][-1]["actor_type"] == "customer"
    assert body["events"][-1]["created_at"].endswith("Z")


def test_variant_reference_survives_a_deleted_product(session: Session) -> None:
    """La riga d'ordine congela i dati: l'ordine resta leggibile anche senza catalogo."""
    product = f.make_product(session, name="Effimero", price_cents=1_000, stock=5)
    variant = f.first_variant(product)
    order = f.make_order(session, variant=variant)
    item_name, item_sku = order.items[0].product_name, order.items[0].sku

    session.delete(product)
    session.commit()
    session.expire_all()
    session.refresh(order)

    assert order.items[0].product_name == item_name
    assert order.items[0].sku == item_sku
    assert order.items[0].variant_id is None  # ON DELETE SET NULL
    assert session.get(Variant, variant.id) is None


def test_refund_rows_are_the_source_of_truth_for_refunded_total(session: Session) -> None:
    order, _ = build_order(session, S.PAID)
    f.make_refund(session, order, amount_cents=500, status=RefundStatus.SUCCEEDED)
    f.make_refund(session, order, amount_cents=300, status=RefundStatus.FAILED)
    session.refresh(order)

    from app.services import payments

    # I rimborsi falliti non contano.
    assert payments.refunded_total_cents(session, order) == 500
    assert order.refunded_total_cents == 500
