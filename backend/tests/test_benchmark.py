import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.agent.graph as graph
import app.benchmark as benchmark
from app.agent.demo_data import plan_demo_query
from app.config import Settings
from app.database import BUSINESS_METADATA, seed_business_data


@pytest.fixture
def benchmark_app(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'benchmark.db'}")
    BUSINESS_METADATA.create_all(engine)
    with Session(engine) as db:
        seed_business_data(db)
        db.commit()
    settings = Settings(
        _env_file=None, DEMO_MODE=False, OPENAI_API_KEY="test-key", GROQ_API_KEY="", OLLAMA_BASE_URL="", QUERY_ROW_LIMIT=200,
    )
    monkeypatch.setattr(graph, "ENGINE", engine)
    monkeypatch.setattr(graph, "get_settings", lambda: settings)
    agent = graph.TextToSQLAgent()
    monkeypatch.setattr(benchmark, "agent", agent)
    monkeypatch.setattr(benchmark, "get_settings", lambda: settings)
    yield agent, settings
    engine.dispose()


def test_valid_but_wrong_query_is_not_scored_as_correct(benchmark_app, monkeypatch):
    monkeypatch.setattr(benchmark, "generate_sql", lambda *args, **kwargs: {"provider": "openai", "sql": "SELECT 999 AS revenue"})
    result = benchmark.run_benchmark(["openai"], ["Show revenue by region"])["results"][0]
    assert result["cases"][0]["sql_valid"]
    assert result["cases"][0]["execution_success"]
    assert result["cases"][0]["sql_correct"] is False
    assert result["summary"]["sql_correctness_rate"] == 0


def test_reference_query_matches_but_reverse_ranking_does_not(benchmark_app, monkeypatch):
    question = "Which products generated the most revenue?"
    sql = plan_demo_query(question)["sql"]
    monkeypatch.setattr(benchmark, "generate_sql", lambda *args, **kwargs: {"provider": "openai", "sql": sql})
    first = benchmark.run_benchmark(["openai"], [question])["results"][0]
    assert first["cases"][0]["sql_correct"] is True
    reversed_sql = f"SELECT * FROM ({sql}) ranked ORDER BY revenue ASC"
    monkeypatch.setattr(benchmark, "generate_sql", lambda *args, **kwargs: {"provider": "openai", "sql": reversed_sql})
    second = benchmark.run_benchmark(["openai"], [question])["results"][0]
    assert second["cases"][0]["sql_correct"] is False


def test_custom_question_correctness_is_not_claimed_without_reference(benchmark_app, monkeypatch):
    monkeypatch.setattr(benchmark, "generate_sql", lambda *args, **kwargs: {"provider": "openai", "sql": "SELECT 42"})
    result = benchmark.run_benchmark(["openai"], ["Show orders by weekday"])["results"][0]
    assert result["cases"][0]["execution_success"]
    assert result["cases"][0]["sql_correct"] is None
    assert result["summary"]["sql_correctness_rate"] is None
    assert result["summary"]["correctness_evaluated"] == 0


def test_demo_mode_does_not_fabricate_real_provider_benchmarks(benchmark_app, monkeypatch):
    _, settings = benchmark_app
    settings.demo_mode = True
    monkeypatch.setattr(benchmark, "generate_sql", lambda *args, **kwargs: pytest.fail("Must not call an LLM"))
    result = benchmark.run_benchmark(["openai"])["results"][0]
    assert result["status"] == "skipped"
    assert "DEMO_MODE" in result["reason"]
    assert result["cases"] == []


def test_provider_substitution_is_detected(benchmark_app, monkeypatch):
    monkeypatch.setattr(benchmark, "generate_sql", lambda *args, **kwargs: {"provider": "demo", "sql": "SELECT 42"})
    result = benchmark.run_benchmark(["openai"], ["Show revenue by region"])["results"][0]
    assert result["cases"][0]["status"] == "skipped"
    assert result["cases"][0]["actual_provider"] == "demo"
    assert result["summary"]["execution_success_rate"] is None


def test_benchmark_uses_safe_shared_execution_and_deduplicates_providers(benchmark_app, monkeypatch):
    agent, _ = benchmark_app
    calls = []
    monkeypatch.setattr(benchmark, "generate_sql", lambda *args, **kwargs: {"provider": "openai", "sql": "SELECT 42"})

    def execute(state):
        calls.append(state["final_sql"])
        return {"status": "execution_failed", "error": "Query execution timed out."}

    monkeypatch.setattr(agent, "execute_sql", execute)
    result = benchmark.run_benchmark(["openai", "openai"], ["Show orders by weekday"])["results"]
    assert len(result) == 1
    assert calls == ["SELECT 42 LIMIT 200"]
    assert result[0]["cases"][0]["status"] == "execution_failed"
    assert "timed out" in result[0]["cases"][0]["error"]


def test_generation_failures_are_not_removed_from_known_question_correctness_rate(benchmark_app, monkeypatch):
    def generate(*args, **kwargs):
        raise RuntimeError("Provider timeout")

    monkeypatch.setattr(benchmark, "generate_sql", generate)
    result = benchmark.run_benchmark(["openai"], ["Show revenue by region"])["results"][0]
    assert result["cases"][0]["status"] == "failed"
    assert result["summary"]["correctness_evaluated"] == 1
    assert result["summary"]["sql_correctness_rate"] == 0
