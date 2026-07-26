"""Aritmetica del denaro: **solo interi**.

Un e-commerce che usa float perde soldi. Tutte le funzioni qui lavorano su centesimi
interi e arrotondano half-up in modo esplicito. Le aliquote sono in basis point
(2200 = 22,00%), così anche le percentuali restano interi.

Vedi docs/API_CONTRACT.md § 9 per le formule autorevoli.
"""

from __future__ import annotations

BP_SCALE = 10_000  # 100,00% espresso in basis point


def div_round_half_up(numerator: int, denominator: int) -> int:
    """Divisione intera con arrotondamento half-up, corretta anche per i negativi."""
    if denominator == 0:
        raise ValueError("denominatore nullo")
    if denominator < 0:
        numerator, denominator = -numerator, -denominator
    if numerator >= 0:
        return (numerator * 2 + denominator) // (denominator * 2)
    return -((-numerator * 2 + denominator) // (denominator * 2))


def apply_bp(amount_cents: int, rate_bp: int) -> int:
    """Percentuale di un importo: `amount * rate_bp / 10000`, half-up."""
    return div_round_half_up(amount_cents * rate_bp, BP_SCALE)


def tax_from_gross(gross_cents: int, rate_bp: int) -> int:
    """IVA **scorporata** da un prezzo già comprensivo di imposta.

    Con prezzi al pubblico IVA inclusa (standard italiano):
        imposta = lordo * aliquota / (100% + aliquota)
    Esempio: 12,20 € al 22% → 2,20 € di IVA e 10,00 € di base.
    """
    if rate_bp <= 0:
        return 0
    return div_round_half_up(gross_cents * rate_bp, BP_SCALE + rate_bp)


def net_from_gross(gross_cents: int, rate_bp: int) -> int:
    """Base imponibile = lordo − imposta scorporata."""
    return gross_cents - tax_from_gross(gross_cents, rate_bp)


def gross_from_net(net_cents: int, rate_bp: int) -> int:
    """Prezzo lordo a partire dalla base imponibile."""
    return net_cents + apply_bp(net_cents, rate_bp)


def clamp_non_negative(cents: int) -> int:
    return cents if cents > 0 else 0


def format_eur(cents: int) -> str:
    """Formattazione italiana, per email e CSV. La UI formatta con l'Intl del browser."""
    sign = "-" if cents < 0 else ""
    units, sub = divmod(abs(cents), 100)
    thousands = f"{units:,}".replace(",", ".")
    return f"{sign}{thousands},{sub:02d} €"


def csv_amount(cents: int) -> str:
    """Importo per CSV italiano: virgola decimale, nessun separatore di migliaia."""
    sign = "-" if cents < 0 else ""
    units, sub = divmod(abs(cents), 100)
    return f"{sign}{units},{sub:02d}"
