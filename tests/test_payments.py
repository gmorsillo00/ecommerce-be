"""Pagamenti: carte di test, conferma, webhook, idempotenza, rimborsi.

Principio non negoziabile verificato qui: **la verità sull'incasso è il webhook firmato**,
non la risposta sincrona al browser. `POST /payments/{id}/confirm` può rispondere
`succeeded` mentre l'ordine è ancora `pending_payment`; è l'evento verificato a portarlo
a `paid`.

Gli eventi emessi dal provider mock non partono verso la rete: la fixture `events` li
cattura e il test li consegna al vero endpoint `POST /api/v1/webhooks/payments`, firma
inclusa. Così il percorso del webhook sotto test è quello di produzione.
"""

from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, func, select

from app.core.errors import AppError
from app.core.security import sign_webhook, verify_webhook_signature
from app.models import (
    Order,
    OrderEvent,
    OrderStatus,
    Payment,
    PaymentStatus,
    Refund,
    RefundStatus,
    WebhookEvent,
    utcnow,
)
from app.services import payments
from app.services.payments.base import (
    EVENT_FAILED,
    EVENT_REFUND_FAILED,
    EVENT_REFUND_SUCCEEDED,
    EVENT_SUCCEEDED,
)
from tests import factories as f
from tests.conftest import ADDRESS, V1, WEBHOOK_PATH, error_code, idem_key

CARD_OK = "4242424242424242"
CARD_DECLINED = "4000000000000002"
CARD_NO_FUNDS = "4000000000009995"
CARD_3DS = "4000000000003220"
CARD_BAD_LUHN = "4111111111111112"

SHIPPING_FLAT = 590


def card(number: str = CARD_OK, **overrides) -> dict:
    body = {
        "card_number": number,
        "exp_month": 12,
        "exp_year": 2030,
        "cvc": "123",
        "holder_name": "Mario Rossi",
    }
    body.update(overrides)
    return body


def start_checkout(client: TestClient, session: Session, *, price_cents: int = 2_000, qty: int = 1):
    """Ordine reale creato dal checkout. Ritorna `(numero ordine, payment_id, totale)`."""
    product = f.make_product(session, price_cents=price_cents, stock=10)
    token = client.post(f"{V1}/cart").json()["token"]
    client.post(
        f"{V1}/cart/items",
        headers={"X-Cart-Token": token},
        json={"variant_id": str(f.first_variant(product).id), "qty": qty},
    )
    response = client.post(
        f"{V1}/checkout",
        headers={"X-Cart-Token": token, "Idempotency-Key": idem_key("pay")},
        json={
            "email": "cliente@alba.test",
            "shipping_address": dict(ADDRESS),
            "billing_address": None,
            "shipping_method": "standard",
            "customer_note": None,
            "create_account": False,
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    return body["order"]["number"], body["payment"]["payment_id"], body["order"]["total_cents"]


def confirm(client: TestClient, payment_id: str, body: dict | None = None, *, key: str | None = None):
    return client.post(
        f"{V1}/payments/{payment_id}/confirm",
        headers={"Idempotency-Key": key or idem_key("cnf")},
        json=body if body is not None else card(),
    )


def order_of(session: Session, number: str) -> Order:
    session.expire_all()
    return session.exec(select(Order).where(Order.number == number)).one()


def payment_of(session: Session, order: Order) -> Payment:
    session.expire_all()
    return session.exec(select(Payment).where(Payment.order_id == order.id)).one()


def build_event(
    payment: Payment,
    *,
    event_type: str = EVENT_SUCCEEDED,
    status: PaymentStatus | None = PaymentStatus.SUCCEEDED,
    amount_cents: int | None = None,
    event_id: str | None = None,
    refund_id: uuid.UUID | None = None,
    payment_id: str | None = None,
) -> dict:
    """Evento del provider nella forma prodotta da `MockProvider._payment_event`."""
    return {
        "id": event_id or f"evt_{uuid.uuid4().hex}",
        "type": event_type,
        "provider": "mock",
        "created": int(utcnow().timestamp()),
        "data": {
            "object": {
                "object": "payment_intent",
                "id": payment.provider_ref,
                "payment_id": payment_id if payment_id is not None else str(payment.id),
                "order_id": str(payment.order_id),
                "amount_cents": amount_cents if amount_cents is not None else payment.amount_cents,
                "currency": payment.currency,
                "status": str(status) if status is not None else "unknown",
                "refund_id": str(refund_id) if refund_id else None,
                "card_brand": "visa",
                "card_last4": "4242",
                "failure_code": None,
                "failure_message": None,
            }
        },
    }


def post_event(client: TestClient, payload: dict, **kwargs):
    body, signature = payments.serialize_event(payload)
    if kwargs.get("bad_signature"):
        signature = f"t={int(utcnow().timestamp())},v1={'0' * 64}"
    if "timestamp" in kwargs:
        signature = sign_webhook(body, timestamp=kwargs["timestamp"])
    headers = {"Content-Type": "application/json"}
    if not kwargs.get("no_signature"):
        headers["X-Payment-Signature"] = signature
    return client.post(WEBHOOK_PATH, content=body, headers=headers)


# --- conferma: carte di test -------------------------------------------------------------------


def test_successful_card_confirms_the_payment_but_not_the_order(
    client: TestClient, session: Session, events
) -> None:
    """Regola 1: `confirm` aggiorna il pagamento, **non** lo stato dell'ordine."""
    number, payment_id, total = start_checkout(client, session)

    response = confirm(client, payment_id)
    assert response.status_code == 200
    body = response.json()

    assert body["payment_id"] == payment_id
    assert body["status"] == "succeeded"
    assert body["order_number"] == number
    assert body["order_status"] == "pending_payment"  # l'ordine avanza solo col webhook
    assert body["next_action"] is None
    assert body["failure_code"] is None

    order = order_of(session, number)
    assert OrderStatus(order.status) == OrderStatus.PENDING_PAYMENT
    payment = payment_of(session, order)
    assert PaymentStatus(payment.status) == PaymentStatus.SUCCEEDED
    assert payment.amount_cents == total
    assert payment.captured_at is not None
    assert len(events) == 1  # l'evento è pronto per essere consegnato


def test_webhook_event_is_what_moves_the_order_to_paid(
    client: TestClient, session: Session, events
) -> None:
    number, payment_id, _ = start_checkout(client, session)
    confirm(client, payment_id)

    assert events.deliver(client) == [{"received": True}]

    order = order_of(session, number)
    assert OrderStatus(order.status) == OrderStatus.PAID
    assert order.paid_at is not None
    last = order.events[-1]
    assert str(last.to_status) == "paid"
    assert str(last.actor_type) == "webhook"


def test_paid_webhook_consumes_the_stock_reservation(
    client: TestClient, session: Session, events
) -> None:
    product = f.make_product(session, price_cents=1_000, stock=10)
    variant = f.first_variant(product)
    token = client.post(f"{V1}/cart").json()["token"]
    client.post(
        f"{V1}/cart/items",
        headers={"X-Cart-Token": token},
        json={"variant_id": str(variant.id), "qty": 3},
    )
    response = client.post(
        f"{V1}/checkout",
        headers={"X-Cart-Token": token, "Idempotency-Key": idem_key()},
        json={
            "email": "cliente@alba.test",
            "shipping_address": dict(ADDRESS),
            "billing_address": None,
            "shipping_method": "standard",
            "customer_note": None,
            "create_account": False,
        },
    )
    payment_id = response.json()["payment"]["payment_id"]
    confirm(client, payment_id)
    events.deliver(client)

    session.expire_all()
    session.refresh(variant)
    assert variant.stock_on_hand == 7
    assert variant.stock_reserved == 0


def test_declined_card_returns_402_with_the_failure_code(
    client: TestClient, session: Session, events
) -> None:
    number, payment_id, _ = start_checkout(client, session)

    response = confirm(client, payment_id, card(CARD_DECLINED))
    assert response.status_code == 402
    assert error_code(response) == "PAYMENT_FAILED"
    details = response.json()["error"]["details"]
    assert details["failure_code"] == "card_declined"
    assert details["order_number"] == number

    payment = payment_of(session, order_of(session, number))
    assert PaymentStatus(payment.status) == PaymentStatus.FAILED
    assert payment.failure_code == "card_declined"


def test_declined_card_event_moves_the_order_to_payment_failed(
    client: TestClient, session: Session, events
) -> None:
    number, payment_id, _ = start_checkout(client, session)
    confirm(client, payment_id, card(CARD_DECLINED))
    events.deliver(client)

    order = order_of(session, number)
    assert OrderStatus(order.status) == OrderStatus.PAYMENT_FAILED


def test_insufficient_funds_card_is_rejected(client: TestClient, session: Session) -> None:
    _, payment_id, _ = start_checkout(client, session)
    response = confirm(client, payment_id, card(CARD_NO_FUNDS))
    assert response.status_code == 402
    assert response.json()["error"]["details"]["failure_code"] == "insufficient_funds"


def test_card_failing_luhn_is_rejected(client: TestClient, session: Session) -> None:
    _, payment_id, _ = start_checkout(client, session)
    response = confirm(client, payment_id, card(CARD_BAD_LUHN))
    assert response.status_code == 402
    assert response.json()["error"]["details"]["failure_code"] == "invalid_number"


def test_expired_card_is_rejected(client: TestClient, session: Session) -> None:
    _, payment_id, _ = start_checkout(client, session)
    response = confirm(client, payment_id, card(CARD_OK, exp_month=1, exp_year=2020))
    assert response.status_code == 402
    assert response.json()["error"]["details"]["failure_code"] == "expired_card"


def test_three_ds_card_asks_for_an_action_before_paying(
    client: TestClient, session: Session, events
) -> None:
    number, payment_id, _ = start_checkout(client, session)

    response = confirm(client, payment_id, card(CARD_3DS))
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "requires_action"
    assert body["next_action"]["type"] == "redirect"
    assert payment_id in body["next_action"]["url"]

    order = order_of(session, number)
    assert OrderStatus(order.status) == OrderStatus.PENDING_PAYMENT

    # La sfida «completata» arriva come evento firmato: solo allora l'ordine è pagato.
    events.deliver(client)
    assert OrderStatus(order_of(session, number).status) == OrderStatus.PAID


def test_retry_after_a_failure_can_succeed(client: TestClient, session: Session, events) -> None:
    """`payment_failed` è pagabile: il cliente cambia carta e riprova."""
    number, payment_id, _ = start_checkout(client, session)
    confirm(client, payment_id, card(CARD_DECLINED))
    events.deliver(client)
    assert OrderStatus(order_of(session, number).status) == OrderStatus.PAYMENT_FAILED

    assert confirm(client, payment_id, card(CARD_OK)).status_code == 200
    events.deliver(client)
    assert OrderStatus(order_of(session, number).status) == OrderStatus.PAID


def test_confirm_on_an_unknown_payment_returns_404(client: TestClient) -> None:
    response = confirm(client, str(uuid.uuid4()))
    assert response.status_code == 404
    assert error_code(response) == "NOT_FOUND"


def test_confirm_without_idempotency_key_returns_422(client: TestClient, session: Session) -> None:
    _, payment_id, _ = start_checkout(client, session)
    response = client.post(f"{V1}/payments/{payment_id}/confirm", json=card())
    assert response.status_code == 422


def test_confirm_on_a_cancelled_order_is_a_conflict(
    client: TestClient, session: Session, auth_headers
) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=5)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        user=user,
        reserve_stock=True,
        payment_status=PaymentStatus.REQUIRES_PAYMENT,
    )
    client.post(f"{V1}/orders/{order.number}/cancel", headers=auth_headers(user))
    payment = payment_of(session, order)

    response = confirm(client, str(payment.id))
    assert response.status_code == 409
    assert error_code(response) == "ORDER_NOT_PAYABLE"


def test_confirm_on_an_already_captured_payment_is_a_no_op(
    client: TestClient, session: Session, events
) -> None:
    """Nessun secondo incasso: la conferma su un pagamento già riuscito non chiama il provider."""
    number, payment_id, _ = start_checkout(client, session)
    confirm(client, payment_id)
    events.deliver(client)
    events.clear()

    response = confirm(client, payment_id)
    assert response.status_code == 200
    assert response.json()["status"] == "succeeded"
    assert len(events) == 0  # nessun nuovo evento, quindi nessun doppio incasso

    order = order_of(session, number)
    assert order.refunded_total_cents == 0
    assert int(
        session.execute(
            select(func.count()).select_from(OrderEvent).where(OrderEvent.order_id == order.id)
        ).scalar_one()
    ) == 2  # creazione + paid


# --- idempotenza della conferma ------------------------------------------------------------------


def test_same_idempotency_key_returns_the_stored_confirm_response(
    client: TestClient, session: Session, events
) -> None:
    _, payment_id, _ = start_checkout(client, session)
    key = idem_key("cnf")

    first = confirm(client, payment_id, key=key)
    second = confirm(client, payment_id, key=key)

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(events) == 1  # il provider è stato chiamato una volta sola


def test_repeated_declined_confirm_returns_the_same_402(
    client: TestClient, session: Session, events
) -> None:
    """Anche il rifiuto va conservato: la stessa chiave deve dare lo stesso 402."""
    _, payment_id, _ = start_checkout(client, session)
    key = idem_key("rifiuto")

    first = confirm(client, payment_id, card(CARD_DECLINED), key=key)
    second = confirm(client, payment_id, card(CARD_DECLINED), key=key)

    assert first.status_code == second.status_code == 402
    assert first.json() == second.json()
    assert len(events) == 1


def test_same_key_with_a_different_card_is_rejected(client: TestClient, session: Session) -> None:
    _, payment_id, _ = start_checkout(client, session)
    key = idem_key("carta-diversa")
    assert confirm(client, payment_id, card(CARD_OK), key=key).status_code == 200

    response = confirm(client, payment_id, card(CARD_3DS), key=key)
    assert response.status_code == 409
    assert error_code(response) == "IDEMPOTENCY_KEY_REUSED"


# --- firma del webhook --------------------------------------------------------------------------------


def test_webhook_without_signature_is_rejected(client: TestClient, session: Session) -> None:
    _, payment_id, _ = start_checkout(client, session)
    payment = session.get(Payment, uuid.UUID(payment_id))
    response = post_event(client, build_event(payment), no_signature=True)
    assert response.status_code == 400
    assert error_code(response) == "INVALID_SIGNATURE"


def test_webhook_with_a_wrong_signature_is_rejected(client: TestClient, session: Session) -> None:
    _, payment_id, _ = start_checkout(client, session)
    payment = session.get(Payment, uuid.UUID(payment_id))
    response = post_event(client, build_event(payment), bad_signature=True)
    assert response.status_code == 400
    assert error_code(response) == "INVALID_SIGNATURE"


def test_webhook_outside_the_tolerance_window_is_rejected(
    client: TestClient, session: Session
) -> None:
    """Difesa dai replay: una firma di un'ora fa non vale più."""
    _, payment_id, _ = start_checkout(client, session)
    payment = session.get(Payment, uuid.UUID(payment_id))
    old = int(utcnow().timestamp()) - 3_600
    response = post_event(client, build_event(payment), timestamp=old)
    assert response.status_code == 400


def test_webhook_with_a_tampered_body_is_rejected(client: TestClient, session: Session) -> None:
    """La firma copre i byte: cambiare l'importo dopo la firma non passa."""
    _, payment_id, _ = start_checkout(client, session)
    payment = session.get(Payment, uuid.UUID(payment_id))
    body, signature = payments.serialize_event(build_event(payment))
    original = f'"amount_cents":{payment.amount_cents}'.encode()
    assert original in body
    tampered = body.replace(original, b'"amount_cents":1')
    assert tampered != body

    response = client.post(
        WEBHOOK_PATH,
        content=tampered,
        headers={"Content-Type": "application/json", "X-Payment-Signature": signature},
    )
    assert response.status_code == 400


def test_webhook_with_an_unreadable_payload_is_rejected(client: TestClient) -> None:
    body = b"non-sono-json"
    response = client.post(
        WEBHOOK_PATH,
        content=body,
        headers={"Content-Type": "application/json", "X-Payment-Signature": sign_webhook(body)},
    )
    assert response.status_code == 400
    assert error_code(response) == "INVALID_PAYLOAD"


def test_signature_primitives_reject_tampering() -> None:
    body = b'{"id":"evt_1","type":"payment_intent.succeeded"}'
    header = sign_webhook(body)
    assert verify_webhook_signature(body, header) is True
    assert verify_webhook_signature(body + b" ", header) is False
    assert verify_webhook_signature(body, header, secret="altro-segreto") is False
    assert verify_webhook_signature(body, None) is False
    assert verify_webhook_signature(body, "spazzatura") is False


# --- webhook: duplicati, fuori ordine, importi ------------------------------------------------------------


def test_duplicate_webhook_has_no_second_effect(
    client: TestClient, session: Session, events
) -> None:
    """`(provider, event_id)` è unico: nessun doppio incasso, nessun doppio evento d'ordine."""
    number, payment_id, _ = start_checkout(client, session)
    confirm(client, payment_id)
    events.deliver(client)

    assert events.replay_last(client) == {"received": True}

    order = order_of(session, number)
    assert OrderStatus(order.status) == OrderStatus.PAID
    paid_events = [e for e in order.events if str(e.to_status) == "paid"]
    assert len(paid_events) == 1
    assert int(session.execute(select(func.count()).select_from(WebhookEvent)).scalar_one()) == 1


def test_out_of_order_failure_after_success_never_demotes_the_payment(
    client: TestClient, session: Session, events
) -> None:
    """`succeeded → failed` è una retrocessione: si logga e si risponde 200, senza toccare nulla."""
    number, payment_id, _ = start_checkout(client, session)
    confirm(client, payment_id)
    events.deliver(client)

    payment = session.get(Payment, uuid.UUID(payment_id))
    session.refresh(payment)
    late = build_event(payment, event_type=EVENT_FAILED, status=PaymentStatus.FAILED)
    response = post_event(client, late)
    assert response.status_code == 200

    order = order_of(session, number)
    assert OrderStatus(order.status) == OrderStatus.PAID
    assert PaymentStatus(payment_of(session, order).status) == PaymentStatus.SUCCEEDED

    row = session.exec(
        select(WebhookEvent).where(WebhookEvent.event_id == late["id"])
    ).one()
    assert row.error == "out_of_order"


def test_success_event_arriving_before_confirm_still_pays_the_order(
    client: TestClient, session: Session
) -> None:
    """Eventi fuori ordine rispetto alla risposta sincrona: il webhook resta autorevole."""
    number, payment_id, _ = start_checkout(client, session)
    payment = session.get(Payment, uuid.UUID(payment_id))

    assert post_event(client, build_event(payment)).status_code == 200

    order = order_of(session, number)
    assert OrderStatus(order.status) == OrderStatus.PAID


def test_amount_mismatch_flags_the_payment_for_review_and_pays_nothing(
    client: TestClient, session: Session
) -> None:
    """Regola 5: importo discordante ⇒ `needs_review`, nessuna conferma."""
    number, payment_id, total = start_checkout(client, session)
    payment = session.get(Payment, uuid.UUID(payment_id))
    bogus = build_event(payment, amount_cents=total + 1)

    response = post_event(client, bogus)
    assert response.status_code == 200

    order = order_of(session, number)
    assert OrderStatus(order.status) == OrderStatus.PENDING_PAYMENT
    reread = payment_of(session, order)
    assert reread.needs_review is True
    assert PaymentStatus(reread.status) == PaymentStatus.REQUIRES_PAYMENT

    row = session.exec(select(WebhookEvent).where(WebhookEvent.event_id == bogus["id"])).one()
    assert row.error == "amount_mismatch"


def test_webhook_for_an_unknown_payment_is_acknowledged(
    client: TestClient, session: Session
) -> None:
    """Un 4xx farebbe ritentare il provider all'infinito: si risponde 200 e si annota."""
    _, payment_id, _ = start_checkout(client, session)
    payment = session.get(Payment, uuid.UUID(payment_id))
    orphan = build_event(payment, payment_id=str(uuid.uuid4()))
    orphan["data"]["object"]["id"] = "mock_pi_inesistente"

    response = post_event(client, orphan)
    assert response.status_code == 200
    assert response.json() == {"received": True}

    row = session.exec(select(WebhookEvent).where(WebhookEvent.event_id == orphan["id"])).one()
    assert row.error == "payment_not_found"


def test_webhook_is_matched_by_provider_reference_when_payment_id_is_absent(
    client: TestClient, session: Session
) -> None:
    number, payment_id, _ = start_checkout(client, session)
    payment = session.get(Payment, uuid.UUID(payment_id))
    event = build_event(payment)
    event["data"]["object"]["payment_id"] = None

    assert post_event(client, event).status_code == 200
    assert OrderStatus(order_of(session, number).status) == OrderStatus.PAID


def test_every_processed_event_is_recorded_with_a_valid_signature_flag(
    client: TestClient, session: Session, events
) -> None:
    _, payment_id, _ = start_checkout(client, session)
    confirm(client, payment_id)
    events.deliver(client)

    row = session.exec(select(WebhookEvent)).one()
    assert row.provider == "mock"
    assert row.signature_valid is True
    assert row.processed_at is not None
    assert row.event_type == EVENT_SUCCEEDED


# --- rimborsi ----------------------------------------------------------------------------------------


def test_refund_records_a_row_and_updates_the_order_total(session: Session) -> None:
    product = f.make_product(session, price_cents=5_000, stock=5)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
    )

    refund = payments.record_refund(session, order, amount_cents=2_000, reason="Reso parziale")
    session.commit()
    session.refresh(order)

    assert refund.amount_cents == 2_000
    assert RefundStatus(refund.status) == RefundStatus.SUCCEEDED
    assert order.refunded_total_cents == 2_000
    assert PaymentStatus(payment_of(session, order).status) == PaymentStatus.PARTIALLY_REFUNDED


def test_refund_beyond_the_captured_amount_is_rejected(session: Session) -> None:
    product = f.make_product(session, price_cents=5_000, stock=5)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
    )

    with pytest.raises(AppError) as exc:
        payments.record_refund(session, order, amount_cents=order.total_cents + 1, reason="Troppo")
    assert exc.value.code == "REFUND_EXCEEDS_CAPTURED"
    assert exc.value.status_code == 409
    assert exc.value.details["refundable_cents"] == order.total_cents


def test_two_partial_refunds_cannot_exceed_the_total(session: Session) -> None:
    product = f.make_product(session, price_cents=5_000, stock=5)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
    )
    total = order.total_cents

    payments.record_refund(session, order, amount_cents=total - 100, reason="Primo")
    session.commit()
    with pytest.raises(AppError) as exc:
        payments.record_refund(session, order, amount_cents=200, reason="Secondo")
    assert exc.value.code == "REFUND_EXCEEDS_CAPTURED"
    session.rollback()

    session.refresh(order)
    assert order.refunded_total_cents == total - 100


def test_refund_without_a_captured_payment_is_a_conflict(session: Session) -> None:
    product = f.make_product(session, price_cents=5_000, stock=5)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        payment_status=PaymentStatus.REQUIRES_PAYMENT,
    )
    with pytest.raises(AppError) as exc:
        payments.record_refund(session, order, amount_cents=100, reason="Niente da rendere")
    assert exc.value.code == "NO_CAPTURED_PAYMENT"


def test_refund_order_moves_to_partially_then_fully_refunded(session: Session) -> None:
    product = f.make_product(session, price_cents=5_000, stock=5)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
    )
    total = order.total_cents

    payments.refund_order(session, order, amount_cents=1_000, reason="Primo")
    session.commit()
    session.refresh(order)
    assert OrderStatus(order.status) == OrderStatus.PARTIALLY_REFUNDED
    assert order.refunded_total_cents == 1_000

    payments.refund_order(session, order, reason="Il resto")
    session.commit()
    session.refresh(order)
    assert OrderStatus(order.status) == OrderStatus.REFUNDED
    assert order.refunded_total_cents == total
    assert (
        int(
            session.execute(
                select(func.coalesce(func.sum(Refund.amount_cents), 0)).where(
                    Refund.order_id == order.id
                )
            ).scalar_one()
        )
        == total
    )


def test_second_partial_refund_keeps_the_status_and_only_appends_audit(session: Session) -> None:
    product = f.make_product(session, price_cents=10_000, stock=5)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
    )

    payments.refund_order(session, order, amount_cents=1_000, reason="Primo")
    session.commit()
    payments.refund_order(session, order, amount_cents=1_000, reason="Secondo")
    session.commit()
    session.refresh(order)

    assert OrderStatus(order.status) == OrderStatus.PARTIALLY_REFUNDED
    assert order.refunded_total_cents == 2_000
    events = [e for e in order.events if str(e.to_status) == "partially_refunded"]
    assert len(events) == 2  # append-only: due righe di audit, un solo stato


def test_refund_event_confirms_an_existing_refund_row(client: TestClient, session: Session) -> None:
    product = f.make_product(session, price_cents=5_000, stock=5)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
    )
    refund = payments.record_refund(session, order, amount_cents=1_000, reason="Reso")
    refund.status = RefundStatus.PENDING
    session.add(refund)
    session.commit()

    payment = payment_of(session, order)
    event = build_event(
        payment,
        event_type=EVENT_REFUND_SUCCEEDED,
        status=None,
        refund_id=refund.id,
        amount_cents=1_000,
    )
    event["data"]["object"]["object"] = "refund"

    assert post_event(client, event).status_code == 200
    session.expire_all()
    session.refresh(refund)
    assert RefundStatus(refund.status) == RefundStatus.SUCCEEDED


def test_out_of_order_refund_failure_does_not_undo_a_succeeded_refund(
    client: TestClient, session: Session
) -> None:
    product = f.make_product(session, price_cents=5_000, stock=5)
    order = f.make_order(
        session,
        variant=f.first_variant(product),
        status=OrderStatus.PAID,
        payment_status=PaymentStatus.SUCCEEDED,
    )
    refund = payments.record_refund(session, order, amount_cents=1_000, reason="Reso")
    session.commit()
    payment = payment_of(session, order)

    event = build_event(
        payment, event_type=EVENT_REFUND_FAILED, status=None, refund_id=refund.id, amount_cents=1_000
    )
    assert post_event(client, event).status_code == 200

    session.expire_all()
    session.refresh(refund)
    assert RefundStatus(refund.status) == RefundStatus.SUCCEEDED


# --- dati di carta -------------------------------------------------------------------------------------


def test_card_number_and_cvc_are_never_persisted(
    client: TestClient, session: Session, events
) -> None:
    """Sul pagamento restano solo brand e ultimi 4: mai il PAN, mai il CVV."""
    number, payment_id, _ = start_checkout(client, session)
    confirm(client, payment_id, card(CARD_OK, cvc="987"))

    payment = payment_of(session, order_of(session, number))
    dumped = json.dumps(payment.raw, default=str)

    assert CARD_OK not in dumped
    assert "987" not in dumped
    assert payment.card_brand == "visa"
    assert payment.card_last4 == "4242"
    assert str(payment.method) == "card"


def test_confirm_normalises_a_spaced_card_number(client: TestClient, session: Session) -> None:
    _, payment_id, _ = start_checkout(client, session)
    response = confirm(client, payment_id, card("4242 4242 4242 4242"))
    assert response.status_code == 200
    assert response.json()["status"] == "succeeded"


def test_payment_status_transitions_never_go_backwards() -> None:
    """Tabella degli stati del pagamento: nessuna retrocessione da `succeeded`."""
    legal = payments.PAYMENT_LEGAL_TRANSITIONS
    assert PaymentStatus.FAILED not in legal[PaymentStatus.SUCCEEDED]
    assert legal[PaymentStatus.SUCCEEDED] == frozenset(
        {PaymentStatus.REFUNDED, PaymentStatus.PARTIALLY_REFUNDED}
    )
    assert legal[PaymentStatus.CANCELED] == frozenset()
    assert legal[PaymentStatus.REFUNDED] == frozenset()
    # `failed → succeeded` sì: il cliente ritenta, o l'evento arriva fuori ordine.
    assert PaymentStatus.SUCCEEDED in legal[PaymentStatus.FAILED]
