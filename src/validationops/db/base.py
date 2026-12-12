"""SQLAlchemy engine, session factory, and the declarative Base.

Every ORM model inherits from Base; Alembic reads Base.metadata to know
which tables should exist.
"""

from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from validationops.config import settings


def sqlalchemy_url(url: str) -> str:
    """Add the psycopg (v3) driver name that SQLAlchemy needs.

    config.py stores 'postgresql://...'; SQLAlchemy wants
    'postgresql+psycopg://...' so it uses the installed psycopg 3 driver.
    """
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


engine = create_engine(sqlalchemy_url(settings.database_url), pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    """Base class for all ORM models."""


def get_db() -> Iterator[Session]:
    """FastAPI dependency: yield a session, always close it after the request.

    ``yield`` hands the session to the endpoint; the ``finally`` runs once the
    response is sent, so the connection goes back to the pool even on error.
    Tests override this dependency with an in-memory SQLite session, so the
    endpoint needs no real Postgres.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
