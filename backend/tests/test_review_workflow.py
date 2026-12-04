import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

import app.agent.graph as graph_module
import app.database as database
import app.main as main
import app.rate_limit as rate_limit
from app.config import Settings


@pytest.fixture
def review_app(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'review.db'}", connect_args={"check_same_thread": False})
    settings = Settings(_env_file=None, DEMO_MODE=True, QUERY_ROW_LIMIT=5, ENABLE_MATPLOTLIB_EXPORT=False)
    monkeypatch.setattr(database, "ENGINE", engine)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(graph_module, "ENGINE", engine)
    monkeypatch.setattr(graph_module, "get_settings", lambda: settings)
    agent = graph_module.TextToSQLAgent()
    monkeypatch.setattr(main, "agent", agent)
    monkeypatch.setattr(main, "ENGINE", engine)
    monkeypatch.setattr(main, "settings", settings)
    main.app.dependency_overrides[main.protect_expensive_call] = lambda: None
    with TestClient(main.app) as client:
        session_id = client.post("/sessions").json()["session_id"]
        state = {
            "session_id": session_id,
            "question": "Show revenue by region",
            "generated_sql": "SELECT 1 AS value LIMIT 5",
            "status": "pending_review",
            "schema_context": "Business analytics tables",
        }
        query_id = agent.store_history(state)["query_id"]
        yield client, agent, engine, session_id, query_id
    main.app.dependency_overrides.clear()
    engine.dispose()


def approve(client, query_id, sql):
    response = client.post(f"/review/{query_id}/approve", json={"sql": sql})
    assert response.status_code == 200, response.text
    return response.json()


def test_approval_executes_editor_sql_and_legacy_rerun_keeps_it(review_app):
    client, _, _, session_id, query_id = review_app
    result = approve(client, query_id, "SELECT 42 AS value")
    assert result["status"] == "completed"
    assert result["rows"] == [{"value": 42}]
    assert result["final_sql"] == "SELECT 42 AS value LIMIT 5"
    rerun = client.post(f"/review/{query_id}/approve").json()
    assert rerun["rows"] == [{"value": 42}]
    history = client.get(f"/history/{session_id}").json()[0]
    assert history["final_sql"] == result["final_sql"]
    assert history["generated_sql"] == "SELECT 1 AS value LIMIT 5"


def test_blank_previous_review_does_not_make_legacy_approval_use_generated_sql(review_app):
    client, _, _, _, query_id = review_app
    approve(client, query_id, "")
    rerun = client.post(f"/review/{query_id}/approve").json()
    assert rerun["status"] == "validation_failed"
    assert rerun["rows"] == []
    assert rerun["final_sql"] == ""


@pytest.mark.parametrize("status", ["generation_failed", "validation_failed", "execution_failed"])
def test_explicit_repair_can_run_after_prior_failure(review_app, status):
    client, _, engine, _, query_id = review_app
    with engine.begin() as connection:
        connection.execute(
            database.query_runs.update().where(database.query_runs.c.id == query_id)
            .values(status=status, generated_sql=None, error="Previous failure")
        )
    repaired = approve(client, query_id, "SELECT 42 AS value")
    assert repaired["status"] == "completed"
    assert repaired["rows"] == [{"value": 42}]
    assert repaired["error"] is None


@pytest.mark.parametrize("endpoint", ["approve", "edit"])
@pytest.mark.parametrize("sql", ["", "   \n", "x", "SELECT * FROM", "SELECT 1; SELECT 2", "DELETE FROM orders", "```sql\nSELECT 42\n```garbage"])
def test_invalid_editor_never_falls_back_to_generated_sql(review_app, endpoint, sql):
    client, _, _, _, query_id = review_app
    response = client.post(f"/review/{query_id}/{endpoint}", json={"sql": sql})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "validation_failed"
    assert result["error"]
    assert result["rows"] == []
    assert result["final_sql"] == sql


@pytest.mark.parametrize("use_graph", [True, False])
def test_unknown_column_is_not_silently_repaired_and_can_be_fixed(review_app, use_graph):
    client, agent, _, session_id, query_id = review_app
    if use_graph:
        assert agent.execution_graph is not None
    else:
        agent.execution_graph = None
    failed = approve(client, query_id, "SELECT revenue FROM orders")
    assert failed["status"] == "execution_failed"
    assert "revenue" in failed["error"]
    assert failed["rows"] == []
    assert failed["final_sql"] == "SELECT revenue FROM orders LIMIT 5"
    fixed = approve(client, query_id, "SELECT total_amount FROM orders")
    assert fixed["status"] == "completed"
    assert fixed["error"] is None
    assert fixed["rows"]
    assert client.get(f"/history/{session_id}").json()[0]["error"] is None


@pytest.mark.parametrize("bad_sql", ["", "SELECT missing_column FROM orders"])
def test_failed_rerun_clears_previous_results_and_chart(review_app, bad_sql):
    client, _, engine, _, query_id = review_app
    completed = approve(client, query_id, "SELECT name, id FROM regions")
    assert completed["status"] == "completed"
    assert completed["rows"]
    failed = approve(client, query_id, bad_sql)
    assert failed["error"]
    assert failed["rows"] == []
    assert failed["plotly_json"] is None
    assert not failed["chart_png_available"]
    assert client.get(f"/chart/{query_id}").json()["data"] == []
    with engine.connect() as connection:
        saved = connection.execute(select(database.query_runs).where(database.query_runs.c.id == query_id)).mappings().one()
        assert json.loads(saved["result_json"])["rows"] == []
        assert saved["chart_json"] is None


def test_rejection_clears_previous_error_and_chart(review_app):
    client, _, engine, session_id, query_id = review_app
    approve(client, query_id, "SELECT name, id FROM regions")
    response = client.post(f"/review/{query_id}/reject", json={"feedback": "Reject"})
    assert response.status_code == 200
    assert client.get(f"/history/{session_id}").json()[0]["status"] == "rejected"
    assert client.get(f"/chart/{query_id}").json()["data"] == []
    with engine.connect() as connection:
        saved = connection.execute(select(database.query_runs).where(database.query_runs.c.id == query_id)).mappings().one()
        assert saved["result_json"] is None
        assert saved["error"] is None


@pytest.mark.parametrize("sql, valid, error_fragment", [
    ("SELECT name FROM regions", True, None),
    ("SELECT unknown_column FROM regions", False, "unknown_column"),
    ("SELECT * FROM unknown_table", False, "unknown_table"),
    ("SELECT 1 @", False, None),
    ("", False, "empty"),
    ("SELECT * FROM regions -- comment", False, "comments"),
    ("SELECT 'update; -- :name' AS value", True, None),
    ("SELECT '100%' AS value WHERE 'paid' LIKE '%ai%'", True, None),
])
def test_live_validation_checks_current_sql_without_changing_history(review_app, sql, valid, error_fragment):
    client, _, _, session_id, query_id = review_app
    before = client.get(f"/history/{session_id}").json()
    response = client.post(f"/review/{query_id}/validate", json={"sql": sql})
    assert response.status_code == 200
    result = response.json()
    assert result["valid"] is valid
    if error_fragment:
        assert error_fragment in result["error"]
    if valid:
        assert result["sql"]
    assert client.get(f"/history/{session_id}").json() == before


def test_live_validation_explains_without_executing_functions(review_app):
    client, _, engine, _, query_id = review_app
    calls = []
    with engine.connect() as connection:
        connection.connection.driver_connection.create_function("record_call", 0, lambda: calls.append(True) or 7)
    checked = client.post(f"/review/{query_id}/validate", json={"sql": "SELECT record_call() AS value"}).json()
    assert checked["valid"]
    assert calls == []
    assert approve(client, query_id, "SELECT record_call() AS value")["rows"] == [{"value": 7}]
    assert calls == [True]


def test_read_only_connection_blocks_writes_and_restores_pool(review_app):
    _, agent, engine, _, _ = review_app
    with pytest.raises(Exception, match="readonly"):
        with agent.read_only_connection() as connection:
            connection.exec_driver_sql("DELETE FROM orders")
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA query_only").scalar() == 0
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM orders").scalar() == 72


def test_recursive_query_timeout_is_reported_and_connection_recovers(review_app, monkeypatch):
    client, _, _, _, query_id = review_app
    monkeypatch.setattr(graph_module, "QUERY_TIMEOUT_SECONDS", 0)
    failed = approve(
        client, query_id,
        "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) SELECT SUM(x) FROM n",
    )
    assert failed["status"] == "execution_failed"
    assert "timed out" in failed["error"]
    monkeypatch.setattr(graph_module, "QUERY_TIMEOUT_SECONDS", 15)
    assert approve(client, query_id, "SELECT 42 AS value")["rows"] == [{"value": 42}]


def test_literal_bind_like_text_and_empty_result_execute(review_app):
    client, _, _, _, query_id = review_app
    literal = approve(client, query_id, "SELECT 'update; -- :name' AS value")
    assert literal["status"] == "completed"
    assert literal["rows"] == [{"value": "update; -- :name"}]
    percent = approve(client, query_id, "SELECT '100%' AS value WHERE 'paid' LIKE '%ai%'")
    assert percent["status"] == "completed"
    assert percent["rows"] == [{"value": "100%"}]
    empty = approve(client, query_id, "SELECT name FROM regions WHERE 1 = 0")
    assert empty["status"] == "completed"
    assert empty["columns"] == ["name"]
    assert empty["rows"] == []


def test_duplicate_result_labels_report_error_instead_of_overwriting_values(review_app):
    client, _, _, _, query_id = review_app
    failed = approve(client, query_id, "SELECT 1 AS value, 2 AS value")
    assert failed["status"] == "execution_failed"
    assert failed["rows"] == []
    assert "unique alias" in failed["error"]
    fixed = approve(client, query_id, "SELECT 1 AS first_value, 2 AS second_value")
    assert fixed["rows"] == [{"first_value": 1, "second_value": 2}]


@pytest.mark.parametrize("question", ["", "   ", " x "])
def test_blank_or_short_question_is_rejected_before_generation(review_app, question):
    client, _, _, session_id, _ = review_app
    response = client.post("/query", json={"session_id": session_id, "question": question})
    assert response.status_code == 422


@pytest.mark.parametrize("endpoint", ["approve", "edit", "validate"])
def test_missing_query_has_clear_404(review_app, endpoint):
    client, _, _, _, _ = review_app
    response = client.post(f"/review/missing/{endpoint}", json={"sql": "SELECT 1"})
    assert response.status_code == 404
    assert response.json()["detail"] == "Query not found."


def test_session_restore_and_missing_session_rejection(review_app, monkeypatch):
    client, agent, _, session_id, _ = review_app
    assert client.get(f"/sessions/{session_id}").json()["session_id"] == session_id
    assert client.get("/sessions/missing").status_code == 404
    assert client.get("/history/missing").status_code == 404
    monkeypatch.setattr(agent, "generate_sql", lambda _state: pytest.fail("Unknown session must not generate SQL"))
    response = client.post("/query", json={"question": "Show revenue", "session_id": "missing"})
    assert response.status_code == 404
    assert "Session not found" in response.json()["detail"]


def test_stored_result_is_restored_without_rerunning_sql(review_app, monkeypatch):
    client, agent, _, _, query_id = review_app
    completed = approve(client, query_id, "SELECT name, id FROM regions")
    monkeypatch.setattr(agent, "execute_sql", lambda _state: pytest.fail("History must not execute SQL"))
    restored = client.get(f"/query/{query_id}")
    assert restored.status_code == 200
    assert restored.json() == completed
    assert client.get("/query/missing").status_code == 404


def test_unusual_result_values_round_trip_as_valid_json(review_app):
    client, _, _, _, query_id = review_app
    result = approve(client, query_id, "SELECT 1e999 AS infinity, X'ff00' AS binary_value, 9007199254740993 AS large_id, NULL AS empty_value")
    assert result["status"] == "completed", result
    assert result["rows"] == [{"infinity": None, "binary_value": "0xff00", "large_id": "9007199254740993", "empty_value": None}]
    assert client.get(f"/query/{query_id}").json()["rows"] == result["rows"]


def test_concurrent_review_and_reject_cannot_overwrite_running_query(review_app, monkeypatch):
    client, agent, _, _, query_id = review_app
    agent.execution_graph = None
    started, release = Event(), Event()
    execute = agent.execute_sql

    def slow_execute(state):
        started.set()
        assert release.wait(5)
        return execute(state)

    monkeypatch.setattr(agent, "execute_sql", slow_execute)
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(approve, client, query_id, "SELECT 42 AS value")
        try:
            assert started.wait(5)
            conflict = client.post(f"/review/{query_id}/approve", json={"sql": "SELECT 99 AS value"})
            assert conflict.status_code == 409
            rejected = client.post(f"/review/{query_id}/reject", json={})
            assert rejected.status_code == 409
            assert client.get(f"/query/{query_id}").json()["status"] == "executing"
        finally:
            release.set()
        assert running.result()["rows"] == [{"value": 42}]
    assert client.get(f"/query/{query_id}").json()["rows"] == [{"value": 42}]


def test_abandoned_review_can_be_retried(review_app):
    client, _, engine, _, query_id = review_app
    with engine.begin() as connection:
        connection.execute(database.query_runs.update().where(database.query_runs.c.id == query_id).values(
            status="executing", updated_at=datetime.now(timezone.utc) - timedelta(minutes=2),
        ))
    assert approve(client, query_id, "SELECT 7 AS value")["rows"] == [{"value": 7}]


def test_superseded_execution_cannot_save_over_a_newer_review(review_app, monkeypatch):
    client, agent, engine, _, query_id = review_app
    agent.execution_graph = None
    execute = agent.execute_sql

    def superseded_execute(state):
        result = execute(state)
        with engine.begin() as connection:
            connection.execute(database.query_runs.update().where(database.query_runs.c.id == query_id).values(
                status="rejected", updated_at=datetime.now(timezone.utc),
            ))
        return result

    monkeypatch.setattr(agent, "execute_sql", superseded_execute)
    response = client.post(f"/review/{query_id}/approve", json={"sql": "SELECT 7 AS value"})
    assert response.status_code == 409
    assert client.get(f"/query/{query_id}").json()["status"] == "rejected"


@pytest.mark.parametrize("payload", [
    {"question": "x" * 4001}, {"question": "Show revenue", "session_id": ""},
    {"question": "Show revenue", "provider": "not-a-provider"},
])
def test_invalid_query_payload_has_actionable_validation_error(review_app, payload):
    client, _, _, _, _ = review_app
    assert client.post("/query", json=payload).status_code == 422


def test_api_size_limits_and_benchmark_input_constraints(review_app):
    client, _, _, _, query_id = review_app
    assert client.post(f"/review/{query_id}/approve", json={"sql": "x" * 50001}).status_code == 422
    for payload in [{"providers": []}, {"providers": ["unknown"]}, {"questions": [" "]}, {"questions": []}]:
        assert client.post("/benchmark", json=payload).status_code == 422


def test_corrupted_png_is_reported_as_unavailable(review_app):
    client, _, engine, _, query_id = review_app
    with engine.begin() as connection:
        connection.execute(database.query_runs.update().where(database.query_runs.c.id == query_id).values(chart_png_base64="not_base64"))
    assert client.get(f"/chart/{query_id}?format=png").status_code == 404


def test_database_unavailability_returns_clear_503_without_internal_details(review_app, monkeypatch):
    client, _, _, _, _ = review_app

    def disconnected():
        raise OperationalError(None, None, Exception("private connection diagnostics"))

    monkeypatch.setattr(main.ENGINE, "connect", disconnected)
    response = client.get("/health")
    assert response.status_code == 503
    assert "temporarily unavailable" in response.json()["detail"]
    assert "private" not in response.text


def test_protected_mode_advertises_and_accepts_access_token_without_live_llm(review_app, monkeypatch):
    client, _, _, session_id, _ = review_app
    settings = Settings(_env_file=None, DEMO_MODE=False, OPENAI_API_KEY="fake", LLM_ACCESS_TOKEN="expected")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(rate_limit, "get_settings", lambda: settings)
    monkeypatch.setattr(rate_limit, "rate_limiter", rate_limit.InMemoryRateLimiter())
    monkeypatch.setattr(graph_module, "llm_generate_sql", lambda *_args: {"sql": "SELECT 1 AS value", "chart": "auto"})
    main.app.dependency_overrides.pop(main.protect_expensive_call)
    assert client.get("/health").json()["access_token_required"] is True
    payload = {"session_id": session_id, "question": "Show revenue"}
    assert client.post("/query", json=payload).status_code == 401
    allowed = client.post("/query", json=payload, headers={"X-LLM-Access-Token": "expected"})
    assert allowed.status_code == 200
    assert allowed.json()["status"] == "pending_review"


@pytest.mark.parametrize("limit", ["1e9999999999999999999", "1e-9999999999999999999"])
def test_extreme_limit_validation_does_not_leave_query_executing(review_app, limit):
    client, _, _, _, query_id = review_app
    invalid = approve(client, query_id, f"SELECT 1 LIMIT {limit}")
    assert invalid["status"] == "validation_failed"
    assert client.get(f"/query/{query_id}").json()["status"] == "validation_failed"
    assert approve(client, query_id, "SELECT 42 AS value")["rows"] == [{"value": 42}]
