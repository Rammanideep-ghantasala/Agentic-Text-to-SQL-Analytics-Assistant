import json
import random
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
import psycopg
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

import app.database as database
import app.rate_limit as rate_limit
from app.config import Settings


@pytest.mark.parametrize("url", ["sqlite:///:memory:", "sqlite://", "sqlite+pysqlite://"])
def test_in_memory_database_survives_worker_threads_and_enforces_foreign_keys(monkeypatch, url):
    monkeypatch.setattr(database, "get_settings", lambda: SimpleNamespace(database_url=url))
    engine = database.build_engine()
    monkeypatch.setattr(database, "ENGINE", engine)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    random_state = random.getstate()
    try:
        database.init_database()
        assert random.getstate() == random_state
        with ThreadPoolExecutor(max_workers=4) as executor:
            sessions = list(executor.map(lambda _: database.create_session_record(), range(8)))
            list(executor.map(lambda _: database.init_database(), range(4)))
        assert len(set(sessions)) == 8
        with engine.connect() as connection:
            assert len(connection.execute(select(database.app_sessions.c.id)).all()) == 8
            assert connection.exec_driver_sql("SELECT COUNT(*) FROM orders").scalar() == 72
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    finally:
        engine.dispose()


def test_json_normalization_is_strict_and_preserves_unsafe_integer_precision():
    values = {
        "float": float("inf"), "nan": float("nan"), "decimal": Decimal("sNaN"),
        "date": date(2026, 1, 2), "binary": b"\xff\x00", "large": 9007199254740993,
        "nested": [Decimal("4.25"), None, True],
    }
    normalized = json.loads(database.to_json(values))
    assert normalized == {
        "float": None, "nan": None, "decimal": None, "date": "2026-01-02",
        "binary": "0xff00", "large": "9007199254740993", "nested": [4.25, None, True],
    }
    assert database.from_json('{"value": NaN}', {}) == {"value": None}


@pytest.mark.parametrize("value, expected", [
    (Decimal("12.34"), 12.34),
    (Decimal("-12.3400"), -12.34),
    (Decimal("0.12345678901234567890123456789"), "0.12345678901234567890123456789"),
    (Decimal("9007199254740993"), "9007199254740993"),
    (Decimal("-9007199254740993"), "-9007199254740993"),
    (Decimal("1E+10000"), "1E+10000"),
    (Decimal("1E-10000"), "1E-10000"),
])
def test_decimal_serialization_preserves_values_that_cannot_round_trip_as_numbers(value, expected):
    assert database.json_safe(value) == expected
    assert json.loads(database.to_json({"value": value}))["value"] == expected


def test_database_url_normalization_is_stable(monkeypatch, tmp_path):
    default = database.normalize_database_url(None)
    monkeypatch.chdir(tmp_path)
    assert database.normalize_database_url("  ") == default
    assert database.normalize_database_url(" postgres://user@localhost/db ") == "postgresql+psycopg://user@localhost/db"


@pytest.mark.parametrize("prefix", ["postgres://", "postgresql://", "postgresql+psycopg://"])
def test_psycopg_connections_disable_prepared_statements_for_transaction_poolers(monkeypatch, prefix):
    monkeypatch.setattr(database, "get_settings", lambda: SimpleNamespace(database_url=prefix + "test_user@127.0.0.1/test_db"))
    observed = {}

    class ConnectionProbe(Exception):
        pass

    def capture_connect(*_args, **kwargs):
        observed.update(kwargs)
        raise ConnectionProbe("Stopped before opening a network connection")

    monkeypatch.setattr(psycopg, "connect", capture_connect)
    engine = database.build_engine()
    try:
        with pytest.raises(ConnectionProbe):
            engine.raw_connection()
        assert observed["prepare_threshold"] is None
        assert observed["connect_timeout"] == 10
    finally:
        engine.dispose()


@pytest.mark.parametrize("field", ["QUERY_ROW_LIMIT", "RATE_LIMIT_PER_MINUTE"])
def test_configuration_rejects_nonpositive_limits(field):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{field: 0})


def test_cors_origin_settings_accept_accidental_trailing_slashes():
    settings = Settings(_env_file=None, FRONTEND_ORIGIN=" https://frontend.example/ ", CORS_ALLOW_ORIGINS="https://another.example/,")
    assert "https://frontend.example" in settings.allowed_origins
    assert "https://another.example" in settings.allowed_origins


def test_rate_limiter_is_atomic_and_expires_idle_clients(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: now[0])
    limiter = rate_limit.InMemoryRateLimiter()

    def request(_):
        try:
            limiter.check("client", 3)
            return True
        except HTTPException as exc:
            assert exc.status_code == 429
            assert "Retry-After" in exc.headers
            return False

    with ThreadPoolExecutor(max_workers=8) as executor:
        assert sum(executor.map(request, range(20))) == 3
    now[0] += 60
    limiter.check("new-client", 3)
    assert "client" not in limiter._hits


def test_bad_access_token_does_not_consume_authorized_clients_quota(monkeypatch):
    settings = Settings(_env_file=None, DEMO_MODE=False, OPENAI_API_KEY="fake", LLM_ACCESS_TOKEN="expected", RATE_LIMIT_PER_MINUTE=1)
    monkeypatch.setattr(rate_limit, "get_settings", lambda: settings)
    monkeypatch.setattr(rate_limit, "rate_limiter", rate_limit.InMemoryRateLimiter())

    def request(token):
        return Request({"type": "http", "client": ("test-client", 123), "headers": [(b"x-llm-access-token", token.encode())]})

    with pytest.raises(HTTPException) as denied:
        rate_limit.protect_expensive_call(request("wrong"))
    assert denied.value.status_code == 401
    rate_limit.protect_expensive_call(request("expected"))
    with pytest.raises(HTTPException) as limited:
        rate_limit.protect_expensive_call(request("expected"))
    assert limited.value.status_code == 429
