import re
from typing import Any, Dict, Optional

import requests
import sqlglot
from sqlglot import exp

from app.agent.demo_data import plan_demo_query
from app.config import Settings


SYSTEM_PROMPT = """You are a senior analytics engineer generating safe SQL for a business analytics database.
Return exactly one SELECT statement. Do not include markdown, comments, explanations, DDL, DML, or multiple statements.
Prefer explicit joins. Use only the schema provided. Keep results concise and aggregation-friendly.
Use portable SQLite/PostgreSQL-compatible SQL. For month grouping, use substr(CAST(date_column AS TEXT), 1, 7).
Avoid DATE_TRUNC, EXTRACT, INTERVAL, and database-specific date functions.
Known status values: payments.status uses paid, pending, failed; orders.status uses paid, pending, cancelled.
For completed, successful, settled, or revenue-producing payments, filter with status = 'paid'."""

SUPPORTED_QUESTION_TERMS = {
    "analytics",
    "amount",
    "business",
    "cancelled",
    "category",
    "customer",
    "customers",
    "dashboard",
    "failed",
    "gross",
    "item",
    "items",
    "manager",
    "margin",
    "order",
    "orders",
    "paid",
    "payment",
    "payments",
    "pending",
    "product",
    "products",
    "quantity",
    "region",
    "regions",
    "repeat",
    "revenue",
    "sales",
    "sell",
    "selling",
    "segment",
    "spend",
}

FOLLOW_UP_TERMS = ("now", "group", "filter", "show only", "plot", "chart", "last month", "sort")

UNSAFE_QUESTION_PATTERNS = (
    r"\b(ignore previous instructions|ignore the previous instructions)\b",
    r"\b(delete|drop|truncate)\s+all\b",
    r"\b(drop|delete|truncate|update|insert|alter)\b.*\b(table|orders?|customers?|payments?|products?|regions?|data|records?)\b",
    r"\bcreate\s+(?:or\s+replace\s+)?(?:(?:temporary|temp)\s+)?(?:a\s+)?(?:new\s+)?(?:table|view|index|schema|database)\b(?!\s+(?:of|showing|for)\b)",
)

UNSUPPORTED_QUESTION_SQL = """
SELECT
  'This question is outside the available business analytics schema. Try asking about customers, orders, products, payments, or regions.' AS answer
"""

UNSAFE_QUESTION_SQL = """
SELECT
  'Unsafe request blocked. This assistant only generates read-only SELECT analytics queries.' AS answer
"""


def is_unsafe_question(question: str) -> bool:
    normalized = " ".join(question.lower().strip().split())
    return any(re.search(pattern, normalized) for pattern in UNSAFE_QUESTION_PATTERNS)


def is_supported_question(question: str, memory: Dict[str, Any]) -> bool:
    normalized = " ".join(question.lower().strip().split())
    if memory.get("last_sql") and any(term in normalized for term in FOLLOW_UP_TERMS):
        return True
    tokens = set(re.findall(r"[a-z_]+", normalized))
    return bool(tokens & SUPPORTED_QUESTION_TERMS)


def build_user_prompt(
    question: str,
    schema_context: str,
    historical_context: str,
    memory: Dict[str, Any],
    failed_sql: Optional[str] = None,
    error: Optional[str] = None,
) -> str:
    prompt = f"""
Question:
{question}

Session memory:
Last question: {memory.get("last_question")}
Last SQL: {memory.get("last_sql")}

Relevant schema:
{schema_context}

Similar historical queries:
{historical_context}
"""
    if failed_sql and error:
        prompt += f"""
The previous SQL failed.
Failed SQL:
{failed_sql}

Database error:
{error}

Return a corrected SELECT statement only.
"""
    return prompt


def extract_sql(text: str) -> str:
    fenced = re.fullmatch(r"\s*```(?:sql)?\s*(.*?)```\s*", text, flags=re.IGNORECASE | re.DOTALL)
    if fenced:
        return fenced.group(1).strip()
    return text.strip()


def normalize_business_sql(sql: str) -> str:
    # Change a status predicate, never text inside a string literal or another
    # table's unrelated status column. Human-edited SQL never uses this helper.
    try:
        statements = sqlglot.parse(sql)
        if len(statements) != 1 or statements[0] is None:
            return sql
        tree = statements[0]
        aliases = {table.alias_or_name for table in tree.find_all(exp.Table) if table.name.lower() in {"payments", "orders"}}
        changed = False
        for predicate in tree.find_all(exp.EQ):
            column, value = predicate.this, predicate.expression
            if (
                isinstance(column, exp.Column) and column.name.lower() == "status"
                and (column.table in aliases or (not column.table and aliases))
                and isinstance(value, exp.Literal) and value.is_string
                and value.this.lower() in {"completed", "complete", "success", "successful", "succeeded", "settled", "processed"}
            ):
                predicate.set("expression", exp.Literal.string("paid"))
                changed = True
        return tree.sql() if changed else sql
    except sqlglot.errors.SqlglotError:
        return sql


def select_provider(settings: Settings, provider: Optional[str] = None) -> str:
    requested = (provider or "").strip().lower()
    if requested and requested not in {"demo", "openai", "groq", "ollama"}:
        raise ValueError(f"Unknown provider: {requested}")
    if requested:
        if requested != "demo" and getattr(settings, "demo_mode", False):
            raise RuntimeError("DEMO_MODE is enabled. Choose the demo provider or disable demo mode to use an LLM.")
        return requested
    if settings.effective_demo_mode:
        return "demo"
    for name, configured in [
        ("openai", settings.openai_api_key), ("groq", settings.groq_api_key), ("ollama", settings.ollama_base_url)
    ]:
        if configured:
            return name
    raise RuntimeError("No LLM provider is configured.")


def generate_sql(
    question: str,
    schema_context: str,
    historical_context: str,
    memory: Dict[str, Any],
    settings: Settings,
    provider: Optional[str] = None,
) -> Dict[str, Any]:
    if provider and provider.strip().lower() not in {"demo", "openai", "groq", "ollama"}:
        raise ValueError(f"Unknown provider: {provider}")
    if is_unsafe_question(question):
        return {
            "sql": UNSAFE_QUESTION_SQL,
            "provider": "scope_guard",
            "chart": "table",
            "matched": False,
        }
    if not is_supported_question(question, memory):
        return {
            "sql": UNSUPPORTED_QUESTION_SQL,
            "provider": "scope_guard",
            "chart": "table",
            "matched": False,
        }
    selected_provider = select_provider(settings, provider)
    if selected_provider == "demo":
        plan = plan_demo_query(question, memory)
        return {
            "sql": plan["sql"],
            "provider": "demo",
            "chart": plan.get("chart", "bar"),
            "matched": plan.get("matched", True),
            "match_score": plan.get("match_score"),
            "error": plan.get("error"),
        }
    if selected_provider == "groq":
        return generate_with_groq(question, schema_context, historical_context, memory, settings)
    if selected_provider == "ollama":
        return generate_with_ollama(question, schema_context, historical_context, memory, settings)
    return generate_with_openai(question, schema_context, historical_context, memory, settings)


def correct_sql(
    question: str,
    failed_sql: str,
    error: str,
    schema_context: str,
    historical_context: str,
    memory: Dict[str, Any],
    settings: Settings,
    provider: Optional[str] = None,
) -> Optional[str]:
    try:
        provider = select_provider(settings, provider)
        if provider == "demo":
            return None
        if provider == "groq":
            result = generate_with_groq(question, schema_context, historical_context, memory, settings, failed_sql, error)
        elif provider == "ollama":
            result = generate_with_ollama(question, schema_context, historical_context, memory, settings, failed_sql, error)
        else:
            result = generate_with_openai(question, schema_context, historical_context, memory, settings, failed_sql, error)
        return result.get("sql")
    except Exception:
        return None


def generate_with_openai(
    question: str,
    schema_context: str,
    historical_context: str,
    memory: Dict[str, Any],
    settings: Settings,
    failed_sql: Optional[str] = None,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    if not settings.openai_api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured.")
    from openai import OpenAI

    with OpenAI(api_key=settings.openai_api_key, timeout=45, max_retries=1) as client:
        response = client.chat.completions.create(
            model=settings.openai_model,
            temperature=0,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": build_user_prompt(question, schema_context, historical_context, memory, failed_sql, error)},
            ],
        )
    content = response.choices[0].message.content if response.choices else None
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("OpenAI returned no SQL. Try generating the query again.")
    return {"sql": normalize_business_sql(extract_sql(content)), "provider": "openai", "chart": "auto"}


def generate_with_groq(
    question: str,
    schema_context: str,
    historical_context: str,
    memory: Dict[str, Any],
    settings: Settings,
    failed_sql: Optional[str] = None,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    if not settings.groq_api_key:
        raise RuntimeError("GROQ_API_KEY is not configured.")
    from openai import OpenAI

    with OpenAI(api_key=settings.groq_api_key, base_url=settings.groq_base_url, timeout=45, max_retries=1) as client:
        response = client.chat.completions.create(
            model=settings.groq_model,
            temperature=0,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": build_user_prompt(question, schema_context, historical_context, memory, failed_sql, error)},
            ],
        )
    content = response.choices[0].message.content if response.choices else None
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("Groq returned no SQL. Try generating the query again.")
    return {"sql": normalize_business_sql(extract_sql(content)), "provider": "groq", "chart": "auto"}


def generate_with_ollama(
    question: str,
    schema_context: str,
    historical_context: str,
    memory: Dict[str, Any],
    settings: Settings,
    failed_sql: Optional[str] = None,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    if not settings.ollama_base_url:
        raise RuntimeError("OLLAMA_BASE_URL is not configured.")
    prompt = SYSTEM_PROMPT + "\n\n" + build_user_prompt(question, schema_context, historical_context, memory, failed_sql, error)
    response = requests.post(
        f"{settings.ollama_base_url.rstrip('/')}/api/generate",
        json={"model": settings.ollama_model, "prompt": prompt, "stream": False, "options": {"temperature": 0}},
        timeout=120,
    )
    response.raise_for_status()
    payload = response.json()
    content = payload.get("response")
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("Ollama returned no SQL. Try generating the query again.")
    return {"sql": normalize_business_sql(extract_sql(content)), "provider": "ollama", "chart": "auto"}

