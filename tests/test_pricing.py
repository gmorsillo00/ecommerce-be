"""Totali, coupon e soglia di spedizione gratuita (API_CONTRACT § 9).

Le formule autorevoli sono:

```
line_total_cents = unit_price_cents * qty
subtotal_cents   = Σ line_total_cents
discount_cents   = percent → round(subtotal * value_bp / 10000), cap a max_discount_cents
                   fixed   → min(value, subtotal)
                   free_shipping → 0 (azzera shipping_cents)
shipping_cents   = 0 se (subtotal - discount) >= free_shipping_threshold_cents
tax_cents        = Σ per riga: round(line_total * tax_rate_bp / (10000 + tax_rate_bp))
total_cents      = subtotal - discount + shipping
```

Configurazione di default del negozio usata dai test: spedizione 590, espressa 1290,
soglia di gratuità letta dalla configurazione, aliquota 2200 basis point.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlmodel import Session

from app.core.config import settings
from app.core.errors import AppError
from app.core.money import div_round_half_up, tax_from_gross
from app.models import CouponKind, OrderStatus, ShippingMethod, utcnow
from app.services import pricing
from app.services.pricing import Totals
from tests import factories as f

SHIPPING_FLAT = 590
SHIPPING_EXPRESS = 1_290
#: Letta dalla configurazione: la soglia è una decisione commerciale (59 € → 300 €
#: col riposizionamento su pelletteria) e i test devono provare la regola, non il numero.
THRESHOLD = settings.FREE_SHIPPING_THRESHOLD_CENTS


def priced(session: Session, *pairs) -> list[pricing.PricedLine]:
    return pricing.price_lines(session, [(v.id, q) for v, q in pairs])


# --- configurazione del negozio ---------------------------------------------------------------


def test_store_config_falls_back_on_environment_settings(session: Session) -> None:
    cfg = pricing.store_config(session)
    assert cfg.shipping_flat_cents == SHIPPING_FLAT
    assert cfg.shipping_express_cents == SHIPPING_EXPRESS
    assert cfg.free_shipping_threshold_cents == THRESHOLD
    assert cfg.default_tax_rate_bp == 2_200
    assert cfg.currency == "EUR"


def test_store_settings_row_overrides_environment_settings(session: Session) -> None:
    f.set_store_setting(session, "free_shipping_threshold_cents", 1_000)
    f.set_store_setting(session, "shipping_flat_cents", 999)
    cfg = pricing.store_config(session)
    assert cfg.free_shipping_threshold_cents == 1_000
    assert cfg.shipping_flat_cents == 999


def test_store_config_ignores_unparsable_override(session: Session) -> None:
    """Un valore corrotto in `store_settings` non deve far esplodere il carrello."""
    f.set_store_setting(session, "shipping_flat_cents", "non-un-numero")
    assert pricing.store_config(session).shipping_flat_cents == SHIPPING_FLAT


def test_shipping_price_depends_on_the_chosen_method(session: Session) -> None:
    cfg = pricing.store_config(session)
    assert cfg.shipping_price_cents(ShippingMethod.STANDARD) == SHIPPING_FLAT
    assert cfg.shipping_price_cents(ShippingMethod.EXPRESS) == SHIPPING_EXPRESS


# --- righe prezzate ---------------------------------------------------------------------------


def test_price_lines_reads_the_price_from_the_catalog(session: Session) -> None:
    """Il client manda solo `variant_id` e `qty`: il prezzo lo decide il catalogo."""
    product = f.make_product(session, price_cents=1_234, stock=10)
    variant = f.first_variant(product)

    lines = priced(session, (variant, 3))
    assert lines[0].unit_price_cents == 1_234
    assert lines[0].line_total_cents == 1_234 * 3 == 3_702

    variant.price_cents = 999
    session.add(variant)
    session.commit()

    relisted = priced(session, (variant, 3))
    assert relisted[0].unit_price_cents == 999
    assert relisted[0].line_total_cents == 2_997


def test_price_lines_computes_tax_once_per_line(session: Session) -> None:
    """IVA scorporata sul totale di riga, non sul prezzo unitario × qty arrotondato."""
    product = f.make_product(session, price_cents=25, stock=100, tax_rate_bp=2_200)
    variant = f.first_variant(product)
    line = priced(session, (variant, 3))[0]
    # 75 × 2200 / 12200 = 13,52… → 14
    assert line.line_total_cents == 75
    assert line.line_tax_cents == 14
    assert line.tax_rate_bp == 2_200


def test_price_lines_uses_the_product_tax_rate(session: Session) -> None:
    product = f.make_product(session, price_cents=1_040, stock=5, tax_rate_bp=400)
    line = priced(session, (f.first_variant(product), 1))[0]
    assert line.tax_rate_bp == 400
    assert line.line_tax_cents == 40  # 10,40 € al 4% → 0,40 €


def test_price_lines_rejects_inactive_variant(session: Session) -> None:
    product = f.make_product(session, price_cents=1_000)
    variant = f.first_variant(product)
    variant.is_active = False
    session.add(variant)
    session.commit()
    with pytest.raises(AppError) as exc:
        priced(session, (variant, 1))
    assert exc.value.code == "NOT_FOUND"


def test_price_lines_rejects_variant_of_inactive_product(session: Session) -> None:
    product = f.make_product(session, price_cents=1_000)
    variant = f.first_variant(product)
    product.is_active = False
    session.add(product)
    session.commit()
    with pytest.raises(AppError) as exc:
        priced(session, (variant, 1))
    assert exc.value.code == "NOT_FOUND"


def test_price_lines_rejects_non_positive_quantity(session: Session) -> None:
    product = f.make_product(session, price_cents=1_000)
    with pytest.raises(AppError) as exc:
        priced(session, (f.first_variant(product), 0))
    assert exc.value.code == "VALIDATION_ERROR"


def test_price_lines_returns_empty_list_for_no_items(session: Session) -> None:
    assert pricing.price_lines(session, []) == []


def test_price_lines_preserves_input_order(session: Session) -> None:
    first = f.first_variant(f.make_product(session, name="Uno", price_cents=100))
    second = f.first_variant(f.make_product(session, name="Due", price_cents=200))
    lines = priced(session, (second, 1), (first, 1))
    assert [line.variant_id for line in lines] == [second.id, first.id]


# --- invariante dei totali ---------------------------------------------------------------------


def test_totals_refuses_to_exist_when_it_does_not_add_up() -> None:
    """`total = subtotal − discount + shipping` è un'invariante, non un suggerimento."""
    with pytest.raises(ValueError, match="non quadrato"):
        Totals(
            subtotal_cents=1_000,
            discount_cents=100,
            shipping_cents=590,
            tax_cents=180,
            total_cents=1_000,  # sarebbe 1490
            free_shipping_missing_cents=0,
        )


def test_totals_refuses_negative_amounts() -> None:
    with pytest.raises(ValueError, match="negativi"):
        Totals(
            subtotal_cents=100,
            discount_cents=-50,
            shipping_cents=0,
            tax_cents=18,
            total_cents=150,
            free_shipping_missing_cents=0,
        )


# --- spedizione e soglia ----------------------------------------------------------------------


def test_shipping_is_charged_below_the_free_threshold(session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=10)
    lines = priced(session, (f.first_variant(product), 2))
    totals, coupon = pricing.compute_totals(session, lines)

    assert coupon is None
    assert totals.subtotal_cents == 2_000
    assert totals.discount_cents == 0
    assert totals.shipping_cents == SHIPPING_FLAT
    assert totals.tax_cents == 361  # 2000 × 2200 / 12200 = 360,65 → 361
    assert totals.total_cents == 2_000 + SHIPPING_FLAT
    assert totals.free_shipping_missing_cents == THRESHOLD - 2_000


def test_shipping_is_free_exactly_at_the_threshold(session: Session) -> None:
    """La soglia è inclusiva: 59,00 € esatti non pagano la spedizione."""
    product = f.make_product(session, price_cents=THRESHOLD, stock=5)
    lines = priced(session, (f.first_variant(product), 1))
    totals, _ = pricing.compute_totals(session, lines)

    assert totals.subtotal_cents == THRESHOLD
    assert totals.shipping_cents == 0
    assert totals.free_shipping_missing_cents == 0
    assert totals.total_cents == THRESHOLD
    assert totals.tax_cents == div_round_half_up(THRESHOLD * 2200, 12200)


def test_one_cent_below_the_threshold_still_pays_shipping(session: Session) -> None:
    product = f.make_product(session, price_cents=THRESHOLD - 1, stock=5)
    lines = priced(session, (f.first_variant(product), 1))
    totals, _ = pricing.compute_totals(session, lines)
    assert totals.shipping_cents == SHIPPING_FLAT
    assert totals.free_shipping_missing_cents == 1
    assert totals.total_cents == THRESHOLD - 1 + SHIPPING_FLAT


def test_express_shipping_costs_more_below_the_threshold(session: Session) -> None:
    product = f.make_product(session, price_cents=1_000, stock=10)
    lines = priced(session, (f.first_variant(product), 1))
    totals, _ = pricing.compute_totals(
        session, lines, shipping_method=ShippingMethod.EXPRESS
    )
    assert totals.shipping_cents == SHIPPING_EXPRESS
    assert totals.total_cents == 1_000 + SHIPPING_EXPRESS


def test_express_shipping_is_free_above_the_threshold(session: Session) -> None:
    """La gratuità vale anche per l'express: lo dice API_CONTRACT § 9 alla lettera."""
    amount = THRESHOLD + 1_000
    product = f.make_product(session, price_cents=amount, stock=5)
    lines = priced(session, (f.first_variant(product), 1))
    totals, _ = pricing.compute_totals(
        session, lines, shipping_method=ShippingMethod.EXPRESS
    )
    assert totals.shipping_cents == 0
    assert totals.total_cents == amount


def test_empty_cart_costs_nothing(session: Session) -> None:
    """Un carrello vuoto non deve costare 5,90 € di spedizione."""
    totals, _ = pricing.compute_totals(session, [])
    assert totals == Totals(
        subtotal_cents=0,
        discount_cents=0,
        shipping_cents=0,
        tax_cents=0,
        total_cents=0,
        free_shipping_missing_cents=0,
        currency="EUR",
    )


def test_threshold_is_evaluated_after_the_discount(session: Session) -> None:
    """Sconto che fa scendere il netto sotto la soglia ⇒ la spedizione torna a pagamento."""
    # Lordo appena sopra la soglia, sconto del 20% che lo riporta sotto: è il caso che
    # distingue «soglia sul lordo» da «soglia sul netto».
    gross = THRESHOLD + 1_000
    product = f.make_product(session, price_cents=gross, stock=5)
    f.make_coupon(session, code="MENO20", kind=CouponKind.PERCENT, value=2_000)
    lines = priced(session, (f.first_variant(product), 1))
    totals, coupon = pricing.compute_totals(session, lines, coupon_code="MENO20")

    discount = div_round_half_up(gross * 2_000, 10_000)
    net = gross - discount
    assert coupon is not None
    assert net < THRESHOLD, "il caso di prova deve attraversare la soglia"
    assert totals.subtotal_cents == gross
    assert totals.discount_cents == discount
    assert totals.shipping_cents == SHIPPING_FLAT
    assert totals.total_cents == net + SHIPPING_FLAT
    assert totals.free_shipping_missing_cents == THRESHOLD - net


# --- coupon ------------------------------------------------------------------------------------


def test_percent_coupon_applies_rounded_percentage(session: Session) -> None:
    product = f.make_product(session, price_cents=5_000, stock=5)
    f.make_coupon(session, code="SCONTO10", kind=CouponKind.PERCENT, value=1_000)
    lines = priced(session, (f.first_variant(product), 1))
    totals, _ = pricing.compute_totals(session, lines, coupon_code="SCONTO10")

    assert totals.discount_cents == 500
    assert totals.total_cents == 5_000 - 500 + SHIPPING_FLAT == 5_090


def test_percent_coupon_is_capped_by_max_discount(session: Session) -> None:
    # Importo scelto perché il netto resti sopra la soglia: qui si prova il tetto dello
    # sconto, non l'interazione con la spedizione (che ha un test suo).
    amount = THRESHOLD + 5_000
    product = f.make_product(session, price_cents=amount, stock=5)
    f.make_coupon(
        session, code="META", kind=CouponKind.PERCENT, value=5_000, max_discount_cents=1_000
    )
    lines = priced(session, (f.first_variant(product), 1))
    totals, _ = pricing.compute_totals(session, lines, coupon_code="META")

    assert totals.discount_cents == 1_000  # metà richiesta, tetto a 10 €
    assert totals.shipping_cents == 0  # netto ancora ≥ soglia
    assert totals.total_cents == amount - 1_000


def test_fixed_coupon_never_exceeds_the_subtotal(session: Session) -> None:
    """Uno sconto fisso più grande del carrello non deve produrre un totale negativo."""
    product = f.make_product(session, price_cents=2_000, stock=5)
    f.make_coupon(session, code="REGALO", kind=CouponKind.FIXED, value=99_999)
    lines = priced(session, (f.first_variant(product), 1))
    totals, _ = pricing.compute_totals(session, lines, coupon_code="REGALO")

    assert totals.discount_cents == 2_000
    assert totals.total_cents == SHIPPING_FLAT  # merce a zero, spedizione ancora dovuta
    assert totals.total_cents >= 0


def test_free_shipping_coupon_zeroes_shipping_without_discounting_goods(session: Session) -> None:
    product = f.make_product(session, price_cents=2_000, stock=5)
    f.make_coupon(session, code="SPEDGRATIS", kind=CouponKind.FREE_SHIPPING, value=0)
    lines = priced(session, (f.first_variant(product), 1))
    totals, coupon = pricing.compute_totals(session, lines, coupon_code="SPEDGRATIS")

    assert coupon is not None and coupon.kind == CouponKind.FREE_SHIPPING
    assert totals.discount_cents == 0
    assert totals.shipping_cents == 0
    assert totals.free_shipping_missing_cents == 0
    assert totals.total_cents == 2_000


def test_coupon_code_is_matched_case_insensitively(session: Session) -> None:
    product = f.make_product(session, price_cents=5_000, stock=5)
    f.make_coupon(session, code="SCONTO10", kind=CouponKind.PERCENT, value=1_000)
    lines = priced(session, (f.first_variant(product), 1))
    totals, coupon = pricing.compute_totals(session, lines, coupon_code="  sconto10 ")
    assert coupon is not None and coupon.code == "SCONTO10"
    assert totals.discount_cents == 500


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        (lambda s: None, "not_found"),
        (lambda s: f.make_coupon(s, code="X", is_active=False), "inactive"),
        (
            lambda s: f.make_coupon(s, code="X", starts_at=utcnow() + timedelta(days=1)),
            "not_yet_valid",
        ),
        (lambda s: f.make_coupon(s, code="X", ends_at=utcnow() - timedelta(days=1)), "expired"),
        (lambda s: f.make_coupon(s, code="X", min_subtotal_cents=999_999), "min_subtotal"),
        (
            lambda s: f.make_coupon(s, code="X", usage_limit=2, used_count=2),
            "usage_limit_reached",
        ),
    ],
)
def test_invalid_coupon_raises_with_the_reason_in_details(session: Session, setup, reason) -> None:
    setup(session)
    product = f.make_product(session, price_cents=1_000, stock=5)
    lines = priced(session, (f.first_variant(product), 1))

    with pytest.raises(AppError) as exc:
        pricing.compute_totals(session, lines, coupon_code="X")
    assert exc.value.code == "COUPON_INVALID"
    assert exc.value.status_code == 409
    assert exc.value.details["reason"] == reason


def test_per_customer_limit_counts_previous_non_cancelled_orders(session: Session) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    variant = f.first_variant(product)
    coupon = f.make_coupon(
        session, code="UNAVOLTA", kind=CouponKind.PERCENT, value=1_000, per_customer_limit=1
    )
    f.make_order(session, variant=variant, user=user, coupon_code=coupon.code)

    lines = priced(session, (variant, 1))
    with pytest.raises(AppError) as exc:
        pricing.compute_totals(session, lines, coupon_code="UNAVOLTA", user_id=user.id)
    assert exc.value.details["reason"] == "per_customer_limit_reached"


def test_cancelled_orders_do_not_consume_the_per_customer_limit(session: Session) -> None:
    user = f.make_user(session)
    product = f.make_product(session, price_cents=1_000, stock=10)
    variant = f.first_variant(product)
    coupon = f.make_coupon(
        session, code="UNAVOLTA", kind=CouponKind.PERCENT, value=1_000, per_customer_limit=1
    )
    f.make_order(
        session,
        variant=variant,
        user=user,
        coupon_code=coupon.code,
        status=OrderStatus.CANCELLED,
    )

    lines = priced(session, (variant, 1))
    totals, applied = pricing.compute_totals(
        session, lines, coupon_code="UNAVOLTA", user_id=user.id
    )
    assert applied is not None
    assert totals.discount_cents == 100


def test_coupon_discount_is_zero_on_an_empty_cart(session: Session) -> None:
    coupon = f.make_coupon(session, code="SCONTO10", kind=CouponKind.PERCENT, value=1_000)
    assert pricing.coupon_discount_cents(coupon, 0) == 0


@pytest.mark.parametrize(
    ("kind", "value", "expected_label"),
    [
        (CouponKind.PERCENT, 1_000, "Sconto 10%"),
        (CouponKind.PERCENT, 1_550, "Sconto 15,5%"),
        (CouponKind.FIXED, 500, "Sconto 5,00 €"),
        (CouponKind.FREE_SHIPPING, 0, "Spedizione gratuita"),
    ],
)
def test_coupon_label_is_generated_when_missing(
    session: Session, kind: CouponKind, value: int, expected_label: str
) -> None:
    coupon = f.make_coupon(session, code="ETICHETTA", kind=kind, value=value, label="")
    assert pricing.coupon_label(coupon) == expected_label


def test_explicit_coupon_label_wins(session: Session) -> None:
    coupon = f.make_coupon(session, code="ETICHETTA", label="Saldi estivi")
    assert pricing.coupon_label(coupon) == "Saldi estivi"


# --- somma su più righe -------------------------------------------------------------------------


def test_multi_line_totals_sum_per_line_amounts(session: Session) -> None:
    """Tre righe con prezzi e aliquote diverse: ogni pezzo è calcolato a mano.

    riga A: 333 × 7 = 2331, IVA 22% → 420
    riga B: 25 × 3   =   75, IVA 22% →  14
    riga C: 1040 × 2 = 2080, IVA  4% →  80
    subtotale 4486, IVA 514, spedizione 590 (netto < 5900), totale 5076
    """
    a = f.first_variant(f.make_product(session, name="A", price_cents=333, stock=50))
    b = f.first_variant(f.make_product(session, name="B", price_cents=25, stock=50))
    c = f.first_variant(
        f.make_product(session, name="C", price_cents=1_040, stock=50, tax_rate_bp=400)
    )

    lines = priced(session, (a, 7), (b, 3), (c, 2))
    totals, _ = pricing.compute_totals(session, lines)

    assert [line.line_total_cents for line in lines] == [2_331, 75, 2_080]
    assert [line.line_tax_cents for line in lines] == [420, 14, 80]
    assert totals.subtotal_cents == 4_486
    assert totals.tax_cents == 514
    assert totals.shipping_cents == SHIPPING_FLAT
    assert totals.total_cents == 5_076
    # L'invariante contabile vale su ogni combinazione.
    assert totals.total_cents == totals.subtotal_cents - totals.discount_cents + totals.shipping_cents


def test_tax_is_the_sum_of_per_line_taxes_not_the_tax_of_the_subtotal(session: Session) -> None:
    """Due varianti da 0,25 €: l'IVA totale è 10, non 9 (vedi test_money)."""
    product = f.make_product(session, price_cents=25, stock=50, variants=2)
    first, second = sorted(product.variants, key=lambda v: v.position)

    lines = priced(session, (first, 1), (second, 1))
    totals, _ = pricing.compute_totals(session, lines)

    assert totals.subtotal_cents == 50
    assert totals.tax_cents == 10
    assert tax_from_gross(50, 2_200) == 9  # quel che sarebbe stato sbagliato
