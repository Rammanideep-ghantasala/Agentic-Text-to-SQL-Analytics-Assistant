import time
from typing import Any, Dict, List, Optional

from app.agent.demo_data import DEMO_SQL, plan_demo_query
from app.agent.graph import agent
from app.agent.llm import generate_sql
from app.agent.rag import retrieve_schema_context
from app.agent.sql import validate_select_sql
from app.config import get_settings


BENCHMARK_CASES = [{"question": item["question"]} for item in DEMO_SQL.values()]


def provider_available(provider: str) -> tuple[bool, str]:
    settings = get_settings()
    if provider not in {"openai", "groq", "ollama", "demo"}:
        return False, f"Unknown provider: {provider}"
    if provider != "demo" and settings.demo_mode:
        return False, "DEMO_MODE is enabled; no LLM benchmark was run."
    configured = {
        "openai": (settings.openai_api_key, "OPENAI_API_KEY"),
        "groq": (settings.groq_api_key, "GROQ_API_KEY"),
        "ollama": (settings.ollama_base_url, "OLLAMA_BASE_URL"),
    }
    if provider in configured and not configured[provider][0]:
        return False, f"{configured[provider][1]} is not configured."
    return True, "available"


def _same_result(actual: Dict[str, Any], expected: Dict[str, Any]) -> bool:
    if len(actual.get("columns", [])) != len(expected.get("columns", [])):
        return False

    def values(result: Dict[str, Any]) -> List[tuple]:
        rows = []
        for row in result.get("rows", []):
            cells = []
            for column in result["columns"]:
                value = row[column]
                cells.append(round(float(value), 6) if isinstance(value, (int, float)) and not isinstance(value, bool) else value)
            rows.append(tuple(cells))
        # Demo reference queries include ORDER BY; a reversed ranking is a
        # different answer even when it contains the same rows.
        return rows

    return values(actual) == values(expected)


def run_benchmark(providers: List[str], questions: Optional[List[str]] = None) -> Dict[str, Any]:
    settings = get_settings()
    cases = [{"question": question} for question in questions] if questions else BENCHMARK_CASES
    schema_context = None
    references: Dict[str, Dict[str, Any]] = {}
    results: List[Dict[str, Any]] = []
    for provider in dict.fromkeys(name.strip().lower() for name in providers):
        available, reason = provider_available(provider)
        if not available:
            results.append({
                "provider": provider, "status": "skipped", "reason": reason,
                "summary": {
                    "total": len(cases), "execution_success_rate": None, "sql_correctness_rate": None,
                    "correctness_evaluated": 0, "error_rate": None, "avg_latency_ms": None,
                },
                "cases": [],
            })
            continue
        if schema_context is None:
            schema_context = retrieve_schema_context("business analytics revenue customer orders products payments", agent.engine)
        provider_rows: List[Dict[str, Any]] = []
        for case in cases:
            started = time.perf_counter()
            reference = plan_demo_query(case["question"])
            row: Dict[str, Any] = {
                "question": case["question"], "sql_valid": False,
                "sql_correct": False if reference["matched"] else None,
                "correctness_method": "reference_result_comparison" if reference["matched"] else "not_evaluated",
                "execution_success": False,
            }
            try:
                generated = generate_sql(
                    case["question"], schema_context, "Benchmark run; no history.",
                    {"turns": [], "last_sql": None, "last_question": None}, settings, provider=provider,
                )
                row["actual_provider"] = generated.get("provider")
                if generated.get("provider") != provider:
                    row.update(status="skipped", sql_correct=None, correctness_method="not_evaluated", error="The question was handled without calling the requested provider.")
                elif generated.get("error") or not generated.get("sql"):
                    row.update(status="generation_failed", error=generated.get("error") or "No SQL was generated.")
                else:
                    sql = generated["sql"]
                    validation = validate_select_sql(sql, settings.query_row_limit, dialect=agent.engine.dialect.name)
                    row.update(sql=validation.sql or sql, sql_valid=validation.ok)
                    executed = agent.execute_sql({"final_sql": validation.sql}) if validation.ok else {
                        "status": "validation_failed", "error": validation.reason,
                    }
                    row.update(
                        status=executed["status"], execution_success=executed["status"] == "completed",
                        error=executed.get("error"), latency_ms=round((time.perf_counter() - started) * 1000, 2),
                    )
                    if reference["matched"]:
                        if case["question"] not in references:
                            checked = validate_select_sql(reference["sql"], settings.query_row_limit, dialect=agent.engine.dialect.name)
                            references[case["question"]] = agent.execute_sql({"final_sql": checked.sql}) if checked.ok else {"status": "validation_failed"}
                        expected = references[case["question"]]
                        if expected["status"] == "completed":
                            row["sql_correct"] = row["execution_success"] and _same_result(executed, expected)
                            row["correctness_method"] = "reference_result_comparison"
                        else:
                            row.update(sql_correct=None, correctness_method="reference_unavailable")
            except Exception as exc:
                row.update(status="failed", error=str(exc))
            row.setdefault("latency_ms", round((time.perf_counter() - started) * 1000, 2))
            provider_rows.append(row)
        evaluated = [row for row in provider_rows if row["status"] != "skipped"]
        correctness = [row["sql_correct"] for row in provider_rows if row["sql_correct"] is not None]
        latencies = [row["latency_ms"] for row in evaluated]
        results.append({
            "provider": provider, "status": "completed",
            "summary": {
                "total": len(provider_rows),
                "execution_success_rate": round(sum(row["execution_success"] for row in evaluated) / len(evaluated), 3) if evaluated else None,
                "sql_correctness_rate": round(sum(correctness) / len(correctness), 3) if correctness else None,
                "correctness_evaluated": len(correctness),
                "error_rate": round(sum(bool(row.get("error")) for row in evaluated) / len(evaluated), 3) if evaluated else None,
                "avg_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else None,
            },
            "cases": provider_rows,
        })
    return {"results": results}
