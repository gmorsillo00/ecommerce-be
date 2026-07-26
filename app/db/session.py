"""Engine e sessione SQLAlchemy **sincroni**.

Scelta deliberata (vedi CLAUDE.md): con il DB sincrono le transazioni con lock
pessimistico (`SELECT ... FOR UPDATE`) sono molto più semplici da rendere corrette,
e FastAPI esegue gli endpoint dichiarati `def` in un threadpool.
Il passaggio ad async, se servirà, resta confinato a questo modulo.
"""

from __future__ import annotations

from collections.abc import Generator, Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlmodel import Session

from app.core.config import settings

engine = create_engine(
    settings.DATABASE_URL,
    echo=settings.DB_ECHO,
    pool_pre_ping=True,          # regge il riavvio del container Postgres
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_recycle=1800,
    future=True,
)

SessionFactory = sessionmaker(
    bind=engine,
    class_=Session,
    expire_on_commit=False,      # gli oggetti restano leggibili dopo il commit
    autoflush=False,
)


def get_session() -> Generator[Session, None, None]:
    """Dipendenza FastAPI: una sessione per richiesta, rollback in caso di eccezione."""
    session = SessionFactory()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    """Sessione per script, seed e task in background: commit/rollback automatici."""
    session = SessionFactory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def check_db() -> bool:
    """Ping per l'endpoint /health."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
