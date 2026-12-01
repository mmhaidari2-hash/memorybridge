import os
from typing import Callable, Optional

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker


def get_database_url() -> str:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required")

    # Some platforms still emit the legacy postgres:// scheme.
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql://", 1)

    return database_url


DATABASE_URL = get_database_url()

# Connection-pool sizing (Q1, hard test 1 Dec 2026: the pool collapsed at
# 15 concurrent requests with the SQLAlchemy defaults of pool_size=5,
# max_overflow=10, pool_timeout=30s).
#
# pool_size=20 + max_overflow=20 allows 40 concurrent DB connections;
# pool_timeout=3s bounds how long a request waits for a connection before
# failing fast (see the 503 handler in main.py, Q3).
#
# These kwargs are PostgreSQL-only. The test suite runs on SQLite, whose
# pool classes (SingletonThreadPool/StaticPool for :memory:, QueuePool
# defaults for file DBs) do not accept pool_size/max_overflow/pool_timeout
# in the same way — passing them would break SQLite or change test
# behaviour — so SQLite engines keep SQLAlchemy's defaults exactly.
POOL_SIZE = 20
POOL_MAX_OVERFLOW = 20
POOL_TIMEOUT_SECONDS = 3


def _is_postgresql(url: str) -> bool:
    scheme = url.split("://", 1)[0]
    return scheme.split("+", 1)[0] in ("postgresql", "postgres")


def _pool_kwargs(url: str) -> dict:
    if not _is_postgresql(url):
        return {}
    return {
        "pool_size": POOL_SIZE,
        "max_overflow": POOL_MAX_OVERFLOW,
        "pool_timeout": POOL_TIMEOUT_SECONDS,
    }


engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    **_pool_kwargs(DATABASE_URL),
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

# Tests rebind this so autonomous audit writes hit the same in-memory DB.
_session_factory: Optional[Callable[[], Session]] = None


def set_session_factory(factory: Optional[Callable[[], Session]]) -> None:
    global _session_factory
    _session_factory = factory


def create_session() -> Session:
    factory = _session_factory or SessionLocal
    return factory()


def get_db():
    db = create_session()
    try:
        yield db
    finally:
        db.close()
