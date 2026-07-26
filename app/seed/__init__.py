"""Dati dimostrativi di Alba Store.

- `app.seed.data` — i dati, dichiarativi e senza side effect;
- `app.seed.run`  — il caricatore idempotente (`python -m app.seed.run [--reset]`).

Il caricatore non passa dai service di dominio: scrive direttamente sui modelli, così
resta indipendente dai moduli applicativi e utilizzabile anche a metà refactoring.
"""

from __future__ import annotations

__all__ = ["data"]

from app.seed import data
