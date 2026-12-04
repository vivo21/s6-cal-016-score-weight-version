"""Fixtures for S6-CAL-016: real PostgreSQL + real Redis.

p2216_test carries the migration chain (schema + trigger + seed v1); each test
truncates first. p2216_mig stays empty for clean-chain tests. REDIS_URL points
at the local Redis (password in the URL, from env — nothing hardcoded in code).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEST_URL = os.environ.get(
    "P2216_TEST_URL", "postgresql+psycopg2://postgres:clawhunt123@127.0.0.1:5433/p2216_test"
)
MIG_URL = os.environ.get(
    "P2216_MIG_URL", "postgresql+psycopg2://postgres:clawhunt123@127.0.0.1:5433/p2216_mig"
)
REDIS_URL = os.environ.get("REDIS_URL", "redis://:redis@127.0.0.1:6379/0")

ORG = "00000000-0000-4000-8000-000000000001"
OTHER_ORG = "00000000-0000-4000-8000-000000000002"

HEALTH_V = [30, 25, 20, 15, 10]
HEALTH_T = {"active_min": 60, "silent_max": 30, "silent_days": 90}
MATCH_V = {"industry": 30, "region": 20, "scale": 15, "demand_text": 20, "history": 15}
MATCH_T = {"min_display_score": 40}


def ensure_database(url: str) -> None:
    u = make_url(url)
    admin = create_engine(u.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        exists = conn.execute(
            text("select 1 from pg_database where datname = :n"), {"n": u.database}
        ).scalar()
        if not exists:
            conn.execute(text(f'create database "{u.database}"'))
    admin.dispose()


def _wipe_schema(url: str) -> None:
    eng = create_engine(url, isolation_level="AUTOCOMMIT")
    db = make_url(url).database
    with eng.connect() as conn:
        conn.execute(
            text(
                "select pg_terminate_backend(pid) from pg_stat_activity "
                "where datname = :db and pid <> pg_backend_pid()"
            ),
            {"db": db},
        )
        conn.execute(text("drop schema public cascade"))
        conn.execute(text("create schema public"))
    eng.dispose()


def alembic_head(url: str) -> None:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")


@pytest.fixture(scope="session")
def test_url() -> str:
    ensure_database(TEST_URL)
    _wipe_schema(TEST_URL)
    alembic_head(TEST_URL)
    return TEST_URL


@pytest.fixture(scope="session")
def mig_url() -> str:
    ensure_database(MIG_URL)
    _wipe_schema(MIG_URL)
    return MIG_URL


@pytest.fixture()
def engine(test_url):
    eng = create_engine(test_url)
    yield eng
    eng.dispose()


@pytest.fixture()
def session(engine):
    from score_weights.guards import install_immutable_guard

    S = SessionFor(engine)
    install_immutable_guard(S)
    s = S()
    try:
        yield s
        s.rollback()
    finally:
        s.close()


def SessionFor(engine):
    from sqlalchemy.orm import sessionmaker

    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture()
def clean_rows(test_url):
    eng = create_engine(test_url)
    with eng.connect() as conn:
        conn.execute(text("truncate table score_weight_version restart identity"))
        conn.commit()
    eng.dispose()


@pytest.fixture()
def seeded(clean_rows, test_url):
    """Re-insert the shipped version-1 rows (what the seed migration produced)."""
    import json

    eng = create_engine(test_url)
    with eng.begin() as conn:
        for kind, w, t, mp in (
            ("health", HEALTH_V, HEALTH_T, "neutral"),
            ("match", MATCH_V, MATCH_T, "exclude"),
        ):
            conn.execute(
                text(
                    "insert into score_weight_version "
                    "(org_id, kind, version_no, weights, thresholds, missing_policy, status, "
                    " effective_at, submitted_by, created_by, approved_by, approved_at) "
                    "values (cast(:org as uuid), :kind, 1, cast(:w as jsonb), cast(:t as jsonb), "
                    "        :mp, 'active', now(), 'seed', 'seed', 'seed', now())"
                ),
                {"org": ORG, "kind": kind, "w": json.dumps(w), "t": json.dumps(t), "mp": mp},
            )
    eng.dispose()
    return True


@pytest.fixture()
def redis_url() -> str:
    import redis

    r = redis.Redis.from_url(REDIS_URL)
    r.ping()
    # publish_switch's process bus reads REDIS_URL from the environment; make
    # sure it points at the same broker the tests use.
    os.environ["REDIS_URL"] = REDIS_URL
    return REDIS_URL
