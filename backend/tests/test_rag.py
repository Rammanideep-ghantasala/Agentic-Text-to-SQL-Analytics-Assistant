from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.agent.rag as rag
from app.database import APP_METADATA, app_sessions, query_runs


def test_schema_context_does_not_drop_zero_overlap_join_tables(monkeypatch):
    docs = [
        {"table": name, "columns": [{"name": "name", "type": "TEXT"}], "foreign_keys": []}
        for name in ["orders", "payments", "customers", "regions", "products"]
    ]
    monkeypatch.setattr(rag, "introspect_schema", lambda _: docs)
    context = rag.retrieve_schema_context("revenue by regions", None)
    for doc in docs:
        assert f"Table {doc['table']} " in context


def test_schema_context_includes_referenced_tables_beyond_initial_budget(monkeypatch):
    docs = [
        {"table": "orders", "columns": [{"name": "id", "type": "INTEGER"}], "foreign_keys": [{"column": "customer_id", "references": "customers(id)"}]},
        {"table": "customers", "columns": [{"name": "id", "type": "INTEGER"}], "foreign_keys": []},
    ]
    monkeypatch.setattr(rag, "introspect_schema", lambda _: docs)
    context = rag.retrieve_schema_context("orders", None, top_k=1)
    assert "Table orders" in context
    assert "Table customers" in context


def test_only_successfully_executed_sql_is_retrieved_as_history():
    engine = create_engine("sqlite:///:memory:")
    APP_METADATA.create_all(engine)
    with Session(engine) as db:
        db.execute(app_sessions.insert().values(id="session"))
        for index, status in enumerate(["completed", "execution_failed", "rejected", "pending_review"]):
            db.execute(query_runs.insert().values(
                id=f"query-{index}", session_id="session", question="Revenue by region",
                generated_sql=f"SELECT {index} AS generated_revenue", final_sql=f"SELECT {index} AS reviewed_revenue", status=status,
            ))
        db.commit()
        context = rag.retrieve_historical_queries("revenue region", "session", db)
    assert "SELECT 0 AS reviewed_revenue" in context
    assert "generated_revenue" not in context
    assert "SELECT 1" not in context and "SELECT 2" not in context and "SELECT 3" not in context
    engine.dispose()
