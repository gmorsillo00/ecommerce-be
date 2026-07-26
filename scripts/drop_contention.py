"""Prova di contesa sullo stock: UPDATE atomico contro SELECT ... FOR UPDATE.

Non è un test unitario, è una **misura**: apre N connessioni reali a Postgres e le fa
partire tutte insieme su una barriera, così la raffica è simultanea e non a scaglioni.

Verifica due cose che con i drop valgono soldi:

1. **Zero oversell**: i successi sono esattamente pari allo stock, mai uno di più.
2. **Latenza**: quanto costa servire la raffica con i due approcci.

Uso:
    .venv/bin/python scripts/drop_contention.py --clients 500 --stock 50
"""

import argparse
import statistics
import threading
import time
import uuid
from dataclasses import dataclass, field

from sqlalchemy import text

from app.db.session import SessionFactory, engine
from app.models import Category, Product, Variant
from app.services import drops as drop_service


@dataclass
class Result:
    label: str
    stock: int
    clients: int
    ok: int = 0
    rejected: int = 0
    errors: list[str] = field(default_factory=list)
    latencies_ms: list[float] = field(default_factory=list)
    wall_ms: float = 0.0
    reserved_in_db: int = 0

    @property
    def oversell(self) -> int:
        return max(0, self.ok - self.stock)

    def report(self) -> str:
        lat = sorted(self.latencies_ms)
        p50 = statistics.median(lat) if lat else 0.0
        p99 = lat[int(len(lat) * 0.99) - 1] if len(lat) >= 100 else (lat[-1] if lat else 0.0)
        verdict = "OVERSELL" if self.oversell else ("incoerente" if self.reserved_in_db != self.ok else "corretto")
        return (
            f"  {self.label:26s} riusciti={self.ok:4d}/{self.stock:<4d} respinti={self.rejected:4d} "
            f"errori={len(self.errors):3d}  p50={p50:7.1f}ms p99={p99:8.1f}ms  "
            f"totale={self.wall_ms:7.0f}ms  stock_reserved={self.reserved_in_db}  → {verdict}"
        )


def setup_variant(stock: int) -> uuid.UUID:
    """Crea (o azzera) una variante di prova dedicata."""
    with SessionFactory() as session:
        session.execute(text("DELETE FROM stock_reservations WHERE variant_id IN (SELECT id FROM variants WHERE sku = 'ZZ-CONTENTION')"))
        session.execute(text("DELETE FROM drop_stock_ledger WHERE variant_id IN (SELECT id FROM variants WHERE sku = 'ZZ-CONTENTION')"))
        existing = session.execute(
            text("SELECT id FROM variants WHERE sku = 'ZZ-CONTENTION'")
        ).first()
        if existing:
            session.execute(
                text("UPDATE variants SET stock_on_hand = :s, stock_reserved = 0 WHERE id = :i"),
                {"s": stock, "i": existing.id},
            )
            session.commit()
            return existing.id

        category = session.query(Category).first()
        product = Product(
            slug="zz-contention-probe",
            name="Pezzo di prova contesa",
            category_id=category.id if category else None,
        )
        session.add(product)
        session.flush()
        v = Variant(
            product_id=product.id,
            sku="ZZ-CONTENTION",
            name="Unica",
            price_cents=10_000,
            stock_on_hand=stock,
            stock_reserved=0,
        )
        session.add(v)
        session.commit()
        return v.id


def reset_stock(variant_id: uuid.UUID, stock: int) -> None:
    with SessionFactory() as session:
        session.execute(
            text("UPDATE variants SET stock_on_hand = :s, stock_reserved = 0 WHERE id = :i"),
            {"s": stock, "i": variant_id},
        )
        session.execute(text("DELETE FROM stock_reservations WHERE variant_id = :i"), {"i": variant_id})
        session.commit()


def read_reserved(variant_id: uuid.UUID) -> int:
    with SessionFactory() as session:
        return int(
            session.execute(
                text("SELECT stock_reserved FROM variants WHERE id = :i"), {"i": variant_id}
            ).scalar_one()
        )


def run_atomic(variant_id: uuid.UUID, clients: int, stock: int) -> Result:
    """UPDATE condizionale: una sola istruzione, lock per la durata di quella."""
    res = Result("UPDATE atomico", stock, clients)
    barrier = threading.Barrier(clients)
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        started = time.perf_counter()
        try:
            with SessionFactory() as session:
                outcome = drop_service.reserve_atomic(session, variant_id, 1)
                session.commit()
            elapsed = (time.perf_counter() - started) * 1000
            with lock:
                res.latencies_ms.append(elapsed)
                if outcome.ok:
                    res.ok += 1
                else:
                    res.rejected += 1
        except Exception as exc:  # noqa: BLE001
            with lock:
                res.errors.append(f"{type(exc).__name__}: {exc}"[:120])

    threads = [threading.Thread(target=worker) for _ in range(clients)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    res.wall_ms = (time.perf_counter() - t0) * 1000
    res.reserved_in_db = read_reserved(variant_id)
    return res


def run_for_update(variant_id: uuid.UUID, clients: int, stock: int) -> Result:
    """SELECT ... FOR UPDATE + UPDATE: corretto, ma il lock dura tutta la transazione."""
    res = Result("SELECT ... FOR UPDATE", stock, clients)
    barrier = threading.Barrier(clients)
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        started = time.perf_counter()
        try:
            with SessionFactory() as session:
                row = session.execute(
                    text(
                        "SELECT stock_on_hand - stock_reserved AS available FROM variants "
                        "WHERE id = :i FOR UPDATE"
                    ),
                    {"i": variant_id},
                ).one()
                granted = row.available >= 1
                if granted:
                    session.execute(
                        text("UPDATE variants SET stock_reserved = stock_reserved + 1 WHERE id = :i"),
                        {"i": variant_id},
                    )
                session.commit()
            elapsed = (time.perf_counter() - started) * 1000
            with lock:
                res.latencies_ms.append(elapsed)
                if granted:
                    res.ok += 1
                else:
                    res.rejected += 1
        except Exception as exc:  # noqa: BLE001
            with lock:
                res.errors.append(f"{type(exc).__name__}: {exc}"[:120])

    threads = [threading.Thread(target=worker) for _ in range(clients)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    res.wall_ms = (time.perf_counter() - t0) * 1000
    res.reserved_in_db = read_reserved(variant_id)
    return res


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clients", type=int, default=300, help="richieste simultanee")
    parser.add_argument("--pool", type=int, default=0, help="dimensione pool (0 = default app)")
    parser.add_argument("--stock", type=int, default=50, help="pezzi disponibili")
    args = parser.parse_args()

    # Pool **limitato**, come in produzione: Postgres non regge mille connessioni dirette
    # (max_connections è 100 per default). Il punto della prova è proprio questo: con un
    # pool piccolo, ciò che conta è per quanto tempo ogni richiesta tiene la connessione —
    # ed è lì che l'UPDATE atomico batte il FOR UPDATE.
    engine.dispose()
    if args.pool:
        engine.pool._pool.maxsize = args.pool  # type: ignore[attr-defined]

    print(f"\nContesa: {args.clients} richieste simultanee su {args.stock} pezzi\n")
    variant_id = setup_variant(args.stock)

    results = []
    for runner in (run_atomic, run_for_update):
        reset_stock(variant_id, args.stock)
        results.append(runner(variant_id, args.clients, args.stock))
        print(results[-1].report())

    print()
    failures = 0
    for r in results:
        if r.oversell:
            print(f"  ✗ {r.label}: venduti {r.oversell} pezzi oltre disponibilità")
            failures += 1
        elif r.ok != r.stock:
            print(f"  ! {r.label}: {r.ok} successi su {r.stock} pezzi — merce invenduta")
        if r.reserved_in_db != r.ok:
            print(f"  ✗ {r.label}: DB dice {r.reserved_in_db}, i client dicono {r.ok}")
            failures += 1

    if not failures:
        print("  ✓ nessun oversell, contabilità coerente in entrambi gli approcci")

    # Il pezzo di prova non deve restare nel catalogo: comparirebbe in vetrina.
    with SessionFactory() as session:
        session.execute(text("DELETE FROM drop_stock_ledger WHERE variant_id IN (SELECT id FROM variants WHERE sku = 'ZZ-CONTENTION')"))
        session.execute(text("DELETE FROM stock_reservations WHERE variant_id IN (SELECT id FROM variants WHERE sku = 'ZZ-CONTENTION')"))
        session.execute(text("DELETE FROM products WHERE slug = 'zz-contention-probe'"))
        session.commit()
    print("  ✓ pezzo di prova rimosso dal catalogo")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
