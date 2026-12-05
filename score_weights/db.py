"""Engine/session wiring. Connection strings come from env vars only."""
from __future__ import annotations

import os

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from .guards import install_immutable_guard
from .models import Base


def pg_url() -> str:
    url = os.environ.get("SWE_PG_URL")
    if url:
        return url
    host = os.environ.get("PGHOST", "127.0.0.1")
    port = os.environ.get("PGPORT", "5433")
    user = os.environ.get("PGUSER", "postgres")
    db = os.environ.get("PGDATABASE", "p2216_test")
    return f"postgresql+psycopg2://{user}@{host}:{port}/{db}"


_engine = None
_SessionLocal: sessionmaker | None = None


def get_engine():
    global _engine, _SessionLocal
    if _engine is None:
        _engine = create_engine(pg_url(), pool_pre_ping=True)
        _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
        # Installed here, once, because this factory is what the application
        # actually uses. The trigger alone cannot cover everything: it looks at
        # OLD.status, so "enters approved carrying a payload edit in the same
        # flush" slips past it — that path is the ORM guard's job.
        install_immutable_guard(_SessionLocal)
    return _engine


def session_factory() -> sessionmaker:
    get_engine()
    assert _SessionLocal is not None
    return _SessionLocal


def reset_engine() -> None:
    """Tests swap URLs; drop the cached engine/session factory."""
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None
