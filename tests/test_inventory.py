"""Disponibilità, riservazioni, scadenze, lock pessimistico.

Regola di dominio difesa qui: **lo stock si riserva, non si decrementa a occhio**.
`available = stock_on_hand − stock_reserved`; `stock_on_hand` scende solo quando il
pagamento è confermato (`consume_reservations`).

I `CHECK` di `variants` fanno parte del contratto col database: se qualcuno prova a
riservare più di quanto esiste, deve essere Postgres a dire no.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core.errors import AppError
from app.models import StockReservation, utcnow
from app.services import inventory
from tests import factories as f


def reservations_of(session: Session, variant) -> list[StockReservation]:
    return list(
        session.exec(select(StockReservation).where(StockReservation.variant_id == variant.id)).all()
    )


# --- disponibilità -----------------------------------------------------------------------------


def test_available_is_on_hand_minus_reserved(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=10))
    variant.stock_reserved = 4
    session.add(variant)
    session.commit()

    assert inventory.available_qty(variant) == 6
    assert variant.available_qty == 6
    assert variant.in_stock is True


def test_available_never_goes_negative(session: Session) -> None:
    """Anche con dati incoerenti la disponibilità esposta non è mai negativa."""
    variant = f.first_variant(f.make_product(session, stock=0))
    assert inventory.available_qty(variant) == 0
    assert variant.available_qty == 0
    assert variant.in_stock is False


def test_inactive_variant_is_never_in_stock(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=10))
    variant.is_active = False
    session.add(variant)
    session.commit()
    assert variant.available_qty == 10
    assert variant.in_stock is False


@pytest.mark.parametrize(
    ("on_hand", "reserved", "threshold", "expected"),
    [
        (10, 0, 5, False),
        (5, 0, 5, True),
        (10, 6, 5, True),
        (0, 0, 5, False),  # esaurito non è «scorta bassa», è peggio
    ],
)
def test_is_low_stock_uses_the_available_quantity(
    session: Session, on_hand: int, reserved: int, threshold: int, expected: bool
) -> None:
    variant = f.first_variant(
        f.make_product(session, stock=on_hand, low_stock_threshold=threshold)
    )
    variant.stock_reserved = reserved
    session.add(variant)
    session.commit()
    assert variant.is_low_stock is expected


def test_assert_available_passes_up_to_the_available_quantity(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=3))
    inventory.assert_available(variant, 3)  # nessuna eccezione


def test_assert_available_raises_out_of_stock_with_the_numbers(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=3))
    with pytest.raises(AppError) as exc:
        inventory.assert_available(variant, 4)

    assert exc.value.code == "OUT_OF_STOCK"
    assert exc.value.status_code == 409
    assert exc.value.details == {
        "variant_id": str(variant.id),
        "available": 3,
        "requested": 4,
    }


def test_out_of_stock_message_names_the_product(session: Session) -> None:
    product = f.make_product(session, name="Sneaker Alba", stock=1)
    variant = f.first_variant(product)
    with pytest.raises(AppError) as exc:
        inventory.assert_available(variant, 2)
    assert "Sneaker Alba" in exc.value.message


# --- riservazioni --------------------------------------------------------------------------------


def test_reserve_increments_reserved_and_leaves_on_hand_untouched(session: Session) -> None:
    """La riservazione impegna la merce ma non la scarica: è il cuore della regola."""
    variant = f.first_variant(f.make_product(session, stock=10))
    order = f.make_order(session, variant=variant)

    reservation = inventory.reserve(session, variant, 3, order_id=order.id)
    session.commit()
    session.refresh(variant)

    assert variant.stock_on_hand == 10
    assert variant.stock_reserved == 3
    assert variant.available_qty == 7
    assert reservation.qty == 3
    assert reservation.order_id == order.id
    assert reservation.released_at is None
    assert reservation.expires_at > utcnow()


def test_reserve_refuses_more_than_available(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=2))
    with pytest.raises(AppError) as exc:
        inventory.reserve(session, variant, 3)
    assert exc.value.code == "OUT_OF_STOCK"

    session.rollback()
    session.refresh(variant)
    assert variant.stock_reserved == 0


def test_reserve_rejects_non_positive_quantity(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=5))
    with pytest.raises(ValueError):
        inventory.reserve(session, variant, 0)


def test_two_reservations_accumulate_until_stock_runs_out(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=5))
    inventory.reserve(session, variant, 3, cart_id=None)
    inventory.reserve(session, variant, 2, cart_id=None)
    session.commit()
    session.refresh(variant)

    assert variant.stock_reserved == 5
    assert variant.available_qty == 0
    with pytest.raises(AppError):
        inventory.reserve(session, variant, 1)


def test_database_rejects_reserving_more_than_on_hand(session: Session) -> None:
    """`ck_variants_reserved_le_stock`: l'ultima parola è del database, non del codice."""
    variant = f.first_variant(f.make_product(session, stock=2))
    variant.stock_reserved = 3
    session.add(variant)
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_database_rejects_negative_stock(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=2))
    variant.stock_on_hand = -1
    session.add(variant)
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


# --- rilascio -------------------------------------------------------------------------------------


def test_release_reservations_gives_the_stock_back(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=10))
    order = f.make_order(session, variant=variant, qty=4, reserve_stock=True)
    session.refresh(variant)
    assert variant.stock_reserved == 4

    released = inventory.release_reservations(session, order_id=order.id)
    session.commit()
    session.refresh(variant)

    assert released == 1
    assert variant.stock_reserved == 0
    assert variant.stock_on_hand == 10  # mai scaricato: nulla da ripristinare
    assert reservations_of(session, variant)[0].released_at is not None


def test_release_reservations_is_idempotent(session: Session) -> None:
    """Due annullamenti dello stesso ordine non devono liberare lo stock due volte."""
    variant = f.first_variant(f.make_product(session, stock=10))
    order = f.make_order(session, variant=variant, qty=4, reserve_stock=True)

    assert inventory.release_reservations(session, order_id=order.id) == 1
    session.commit()
    assert inventory.release_reservations(session, order_id=order.id) == 0
    session.commit()
    session.refresh(variant)
    assert variant.stock_reserved == 0


def test_release_reservations_can_target_a_cart(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=10))
    cart = f.make_cart(session)
    inventory.reserve(session, variant, 2, cart_id=cart.id)
    session.commit()
    session.refresh(variant)
    assert variant.stock_reserved == 2

    assert inventory.release_reservations(session, cart_id=cart.id) == 1
    session.commit()
    session.refresh(variant)
    assert variant.stock_reserved == 0


def test_release_reservations_requires_a_target(session: Session) -> None:
    with pytest.raises(ValueError):
        inventory.release_reservations(session)


# --- consumo ----------------------------------------------------------------------------------------


def test_consume_reservations_decrements_both_counters(session: Session) -> None:
    """Pagamento confermato: la merce esce dal magazzino e la riservazione si chiude."""
    variant = f.first_variant(f.make_product(session, stock=10))
    order = f.make_order(session, variant=variant, qty=3, reserve_stock=True)

    inventory.consume_reservations(session, order.id)
    session.commit()
    session.refresh(variant)

    assert variant.stock_on_hand == 7
    assert variant.stock_reserved == 0
    assert variant.available_qty == 7
    assert reservations_of(session, variant)[0].released_at is not None


def test_consume_reservations_without_reservations_does_nothing(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=10))
    order = f.make_order(session, variant=variant, qty=3)

    inventory.consume_reservations(session, order.id)
    session.commit()
    session.refresh(variant)
    assert variant.stock_on_hand == 10


def test_consume_reservations_is_idempotent(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=10))
    order = f.make_order(session, variant=variant, qty=3, reserve_stock=True)

    inventory.consume_reservations(session, order.id)
    session.commit()
    inventory.consume_reservations(session, order.id)
    session.commit()
    session.refresh(variant)
    assert variant.stock_on_hand == 7


def test_consume_never_pushes_stock_below_zero(session: Session) -> None:
    """Un admin che azzera la giacenza nel frattempo non deve far violare i CHECK."""
    variant = f.first_variant(f.make_product(session, stock=5))
    order = f.make_order(session, variant=variant, qty=5, reserve_stock=True)
    session.refresh(variant)
    variant.stock_on_hand = 2
    variant.stock_reserved = 2
    session.add(variant)
    session.commit()

    inventory.consume_reservations(session, order.id)
    session.commit()
    session.refresh(variant)
    assert variant.stock_on_hand == 0
    assert variant.stock_reserved == 0


# --- ripristino --------------------------------------------------------------------------------------


def test_restock_puts_the_goods_back_on_the_shelf(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=10))
    order = f.make_order(session, variant=variant, qty=3, reserve_stock=True)
    inventory.consume_reservations(session, order.id)
    session.commit()
    session.refresh(variant)
    assert variant.stock_on_hand == 7

    inventory.restock(session, order)
    session.commit()
    session.refresh(variant)
    assert variant.stock_on_hand == 10


def test_restock_sums_quantities_of_repeated_variants(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=10))
    order = f.make_order(session, lines=((variant, 2), (variant, 3)))

    inventory.restock(session, order)
    session.commit()
    session.refresh(variant)
    assert variant.stock_on_hand == 15


# --- scadenze -----------------------------------------------------------------------------------------


def test_release_expired_frees_only_expired_reservations(session: Session) -> None:
    fresh_variant = f.first_variant(f.make_product(session, name="Fresca", stock=10))
    stale_variant = f.first_variant(f.make_product(session, name="Scaduta", stock=10))

    inventory.reserve(session, fresh_variant, 2, minutes=30)
    stale = inventory.reserve(session, stale_variant, 4, minutes=30)
    stale.expires_at = utcnow() - timedelta(minutes=1)
    session.add(stale)
    session.commit()

    assert inventory.release_expired(session) == 1
    session.commit()
    session.refresh(fresh_variant)
    session.refresh(stale_variant)

    assert fresh_variant.stock_reserved == 2
    assert stale_variant.stock_reserved == 0


def test_release_expired_ignores_already_released_rows(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=10))
    reservation = inventory.reserve(session, variant, 3, minutes=30)
    reservation.expires_at = utcnow() - timedelta(minutes=1)
    session.add(reservation)
    session.commit()

    assert inventory.release_expired(session) == 1
    session.commit()
    assert inventory.release_expired(session) == 0


def test_reservation_ttl_comes_from_the_minutes_argument(session: Session) -> None:
    variant = f.first_variant(f.make_product(session, stock=10))
    reservation = inventory.reserve(session, variant, 1, minutes=1)
    session.commit()
    assert reservation.expires_at <= utcnow() + timedelta(minutes=1, seconds=5)


# --- lock -----------------------------------------------------------------------------------------------


def test_lock_variants_returns_the_existing_rows_only(session: Session) -> None:
    first = f.first_variant(f.make_product(session, name="Uno"))
    second = f.first_variant(f.make_product(session, name="Due"))
    ghost = uuid.uuid4()

    locked = inventory.lock_variants(session, [second.id, ghost, first.id])
    session.rollback()

    assert set(locked) == {first.id, second.id}


def test_lock_variants_with_no_ids_is_a_no_op(session: Session) -> None:
    assert inventory.lock_variants(session, []) == {}
