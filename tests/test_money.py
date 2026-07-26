"""Aritmetica del denaro: interi, IVA scorporata, arrotondamenti cattivi.

Ogni valore atteso è calcolato **a mano** nel test, oppure con `decimal.Decimal` come
oracolo indipendente (`ROUND_HALF_UP` esatto, nessun binario in mezzo): non si copia
mai l'output del codice sotto test.

Perché è il primo file della suite: se questo modulo sbaglia un centesimo, sbagliano
tutti i totali, tutte le fatture e tutte le statistiche.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

import pytest

from app.core.money import (
    BP_SCALE,
    apply_bp,
    clamp_non_negative,
    csv_amount,
    div_round_half_up,
    format_eur,
    gross_from_net,
    net_from_gross,
    tax_from_gross,
)


def half_up(numerator: int, denominator: int) -> int:
    """Oracolo indipendente: divisione esatta con arrotondamento half-up."""
    return int(
        (Decimal(numerator) / Decimal(denominator)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )


# --- divisione half-up ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("numerator", "denominator", "expected"),
    [
        (0, 3, 0),
        (1, 2, 1),  # 0,5 → 1 (half-up, non «half-even» che darebbe 0)
        (3, 2, 2),  # 1,5 → 2
        (5, 4, 1),  # 1,25 → 1
        (7, 4, 2),  # 1,75 → 2
        (-1, 2, -1),  # simmetrico: -0,5 → -1
        (-3, 2, -2),
        (10, 5, 2),
        (1, -2, -1),  # denominatore negativo normalizzato
    ],
)
def test_div_round_half_up_matches_hand_computed_values(
    numerator: int, denominator: int, expected: int
) -> None:
    assert div_round_half_up(numerator, denominator) == expected


def test_div_round_half_up_rejects_zero_denominator() -> None:
    with pytest.raises(ValueError):
        div_round_half_up(100, 0)


@pytest.mark.parametrize("numerator", [0, 1, 7, 49, 333, 1_237, 99_999, -7, -333])
@pytest.mark.parametrize("denominator", [3, 7, 12_200, 10_000])
def test_div_round_half_up_agrees_with_decimal_oracle(numerator: int, denominator: int) -> None:
    assert div_round_half_up(numerator, denominator) == half_up(numerator, denominator)


def test_div_round_half_up_always_returns_int() -> None:
    result = div_round_half_up(1_237, 7)
    assert isinstance(result, int) and not isinstance(result, bool)


# --- percentuali in basis point --------------------------------------------------------------


def test_bp_scale_is_ten_thousand() -> None:
    """2200 basis point = 22%: la scala è 10.000, non 100."""
    assert BP_SCALE == 10_000


@pytest.mark.parametrize(
    ("amount", "rate_bp", "expected"),
    [
        (10_000, 2_200, 2_200),  # 100,00 € al 22% = 22,00 €
        (10_000, 0, 0),
        (999, 2_200, 220),  # 219,78 centesimi → 220
        (1, 5_000, 1),  # 0,5 → 1 (half-up)
        (1, 4_999, 0),  # 0,4999 → 0
        (12_345, 1_000, 1_235),  # 1234,5 → 1235
    ],
)
def test_apply_bp_matches_hand_computed_values(amount: int, rate_bp: int, expected: int) -> None:
    assert apply_bp(amount, rate_bp) == expected


# --- IVA scorporata --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("gross", "rate_bp", "expected_tax"),
    [
        (1_220, 2_200, 220),  # 12,20 € al 22% → 2,20 € di IVA, 10,00 € di base
        (1_100, 1_000, 100),  # 11,00 € al 10% → 1,00 €
        (1_040, 400, 40),  # 10,40 € al 4% → 0,40 €
        (0, 2_200, 0),
        (1_999, 2_200, 360),  # 360,47… → 360
        (25, 2_200, 5),  # 4,508… → 5 (arrotondamento verso l'alto su importi minimi)
        (2_331, 2_200, 420),  # prezzo dispari × quantità dispari: 333 × 7
    ],
)
def test_tax_from_gross_matches_hand_computed_values(
    gross: int, rate_bp: int, expected_tax: int
) -> None:
    assert tax_from_gross(gross, rate_bp) == expected_tax


def test_tax_from_gross_is_zero_for_non_positive_rate() -> None:
    assert tax_from_gross(9_999, 0) == 0
    assert tax_from_gross(9_999, -100) == 0


@pytest.mark.parametrize("gross", [1, 7, 25, 99, 333, 1_237, 2_331, 45_678, 999_999])
@pytest.mark.parametrize("rate_bp", [400, 500, 1_000, 2_200])
def test_tax_from_gross_agrees_with_decimal_oracle(gross: int, rate_bp: int) -> None:
    """Formula autorevole: `lordo × aliquota / (100% + aliquota)` half-up."""
    assert tax_from_gross(gross, rate_bp) == half_up(gross * rate_bp, BP_SCALE + rate_bp)


@pytest.mark.parametrize("gross", [1, 25, 99, 333, 1_220, 2_331, 45_678])
@pytest.mark.parametrize("rate_bp", [400, 1_000, 2_200])
def test_net_plus_tax_reconstructs_the_gross_price_exactly(gross: int, rate_bp: int) -> None:
    """Invariante contabile: base imponibile + imposta = prezzo al pubblico, al centesimo."""
    assert net_from_gross(gross, rate_bp) + tax_from_gross(gross, rate_bp) == gross


@pytest.mark.parametrize(
    ("net", "rate_bp", "expected_gross"),
    [
        (1_000, 2_200, 1_220),
        (1_000, 1_000, 1_100),
        (1_000, 400, 1_040),
        (0, 2_200, 0),
    ],
)
def test_gross_from_net_matches_hand_computed_values(
    net: int, rate_bp: int, expected_gross: int
) -> None:
    assert gross_from_net(net, rate_bp) == expected_gross


# --- arrotondamenti cattivi -------------------------------------------------------------------


def test_tax_rounded_once_per_line_can_differ_from_tax_of_the_subtotal() -> None:
    """Due righe da 0,25 € al 22%: 5 + 5 = 10 centesimi di IVA, non 9.

    È il caso che smaschera chi scorpora l'IVA dal subtotale invece che riga per riga:
    `tax_from_gross(50, 2200)` vale 9 (9,016 → 9), mentre la somma corretta per riga
    vale 10. Il contratto (§ 9) impone l'arrotondamento **una volta per riga**.
    """
    per_line = tax_from_gross(25, 2_200)
    assert per_line == 5
    assert per_line * 2 == 10
    assert tax_from_gross(50, 2_200) == 9


def test_odd_price_times_odd_quantity_keeps_line_total_exact() -> None:
    """333 centesimi × 7 = 2331: nessun float, nessuna deriva."""
    unit, qty = 333, 7
    line_total = unit * qty
    assert line_total == 2_331
    assert tax_from_gross(line_total, 2_200) == 420
    assert net_from_gross(line_total, 2_200) == 2_331 - 420


def test_summing_many_odd_lines_never_drifts() -> None:
    """Somma di 97 righe da 0,07 €: 679 centesimi esatti, IVA 122 centesimi.

    Calcolo a mano: 7 × 97 = 679; 679 × 2200 / 12200 = 122,42… → 122.
    """
    line_total = 7 * 97
    assert line_total == 679
    assert tax_from_gross(line_total, 2_200) == 122


# --- utilità -----------------------------------------------------------------------------------


@pytest.mark.parametrize("cents", [-1, 0, -999_999])
def test_clamp_non_negative_floors_at_zero(cents: int) -> None:
    assert clamp_non_negative(cents) == 0


def test_clamp_non_negative_keeps_positive_amounts() -> None:
    assert clamp_non_negative(1) == 1
    assert clamp_non_negative(123_456) == 123_456


@pytest.mark.parametrize(
    ("cents", "expected"),
    [
        (0, "0,00 €"),
        (5, "0,05 €"),
        (99, "0,99 €"),
        (100, "1,00 €"),
        (1_234_567, "12.345,67 €"),
        (-500, "-5,00 €"),
    ],
)
def test_format_eur_uses_italian_conventions(cents: int, expected: str) -> None:
    assert format_eur(cents) == expected


@pytest.mark.parametrize(
    ("cents", "expected"),
    [
        (0, "0,00"),
        (5, "0,05"),
        (1_234_567, "12345,67"),  # nessun separatore di migliaia: Excel lo interpreterebbe male
        (-5, "-0,05"),
    ],
)
def test_csv_amount_uses_comma_and_no_thousand_separator(cents: int, expected: str) -> None:
    assert csv_amount(cents) == expected
