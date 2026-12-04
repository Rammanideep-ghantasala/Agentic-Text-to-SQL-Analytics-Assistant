import pytest

from app.agent.sql import deterministic_sql_repair, validate_select_sql


def test_allows_safe_select_with_limit() -> None:
    result = validate_select_sql("SELECT name, total_amount FROM orders ORDER BY total_amount DESC", row_limit=50)
    assert result.ok
    assert result.sql is not None
    assert "LIMIT 50" in result.sql


def test_rejects_delete() -> None:
    result = validate_select_sql("DELETE FROM customers")
    assert not result.ok
    assert "Unsafe" in (result.reason or "") or "Only SELECT" in (result.reason or "")


def test_rejects_multiple_statements() -> None:
    result = validate_select_sql("SELECT * FROM orders; DROP TABLE orders")
    assert not result.ok
    assert "one SQL statement" in (result.reason or "")


def test_rejects_comments() -> None:
    result = validate_select_sql("SELECT * FROM orders -- hide an update")
    assert not result.ok


@pytest.mark.parametrize("sql", [
    "SELECT 'update' AS label",
    "SELECT 'a;b' AS label",
    "SELECT '-- is literal text' AS label",
    "SELECT '/* is literal text */' AS label",
    'SELECT 1 AS "delete"',
    "WITH source AS (SELECT 1 AS id) SELECT id FROM source",
    "SELECT 1 UNION SELECT 2",
])
def test_allows_safe_literals_identifiers_and_read_only_queries(sql):
    result = validate_select_sql(sql)
    assert result.ok, result.reason


@pytest.mark.parametrize("sql", [
    "SELECT",
    "SELECT FROM orders",
    "SELECT * FROM",
    "SELECT 1;;",
    "SELECT 1; SELECT 2;",
    "SELECT 1 /* comment */",
    "SELECT 1 INTO copied_table",
    "SELECT * FROM orders FOR UPDATE",
    "WITH removed AS (DELETE FROM orders RETURNING *) SELECT * FROM removed",
    "```sql\nSELECT 1\n``` and extra characters",
    "oops ```sql\nSELECT 1\n```",
])
def test_rejects_malformed_or_writing_sql_without_cleaning_away_input(sql):
    result = validate_select_sql(sql)
    assert not result.ok


def test_only_top_level_limit_controls_the_result_cap():
    result = validate_select_sql("SELECT * FROM orders WHERE id IN (SELECT id FROM orders LIMIT 1)", row_limit=5)
    assert result.sql == "SELECT * FROM orders WHERE id IN (SELECT id FROM orders LIMIT 1) LIMIT 5"


@pytest.mark.parametrize("limit", ["999999", "-1", "(2 + 10)"])
def test_large_or_computed_limits_are_capped(limit):
    result = validate_select_sql(f"SELECT * FROM orders LIMIT {limit}", row_limit=5)
    assert result.ok, result.reason
    assert result.sql.endswith("AS limited_query LIMIT 5")


def test_small_limit_and_trailing_semicolon_preserve_query():
    result = validate_select_sql(" SELECT * FROM orders LIMIT 2; ", row_limit=5)
    assert result.ok
    assert result.sql == "SELECT * FROM orders LIMIT 2"


@pytest.mark.parametrize("sql", [
    "SELECT * FROM app_sessions", 'SELECT * FROM "query_runs"', "SELECT * FROM main.query_runs",
    "SELECT * FROM sqlite_master", "SELECT * FROM pg_settings", "SELECT * FROM information_schema.tables",
    "SELECT pg_read_file('/etc/passwd')", "SELECT pg_sleep(99)", "SELECT load_extension('anything')",
    "SELECT dblink_exec('connection', 'DELETE FROM orders')", "SELECT pg_advisory_lock(1)",
])
def test_internal_tables_and_side_effect_functions_are_not_business_queries(sql):
    result = validate_select_sql(sql)
    assert not result.ok


@pytest.mark.parametrize("function", [
    "query_to_xml", "query_to_xmlschema", "query_to_xml_and_xmlschema",
    "table_to_xml", "table_to_xmlschema", "table_to_xml_and_xmlschema",
    "schema_to_xml", "schema_to_xmlschema", "schema_to_xml_and_xmlschema",
    "database_to_xml", "database_to_xmlschema", "database_to_xml_and_xmlschema",
    "ts_stat", "crosstab", "crosstab2", "crosstab3", "crosstab4",
])
def test_postgres_dynamic_query_and_export_functions_cannot_bypass_table_guards(function):
    if function.startswith("query_to_xml"):
        arguments = "'SELECT * FROM query_runs', true, true, ''"
    elif function.startswith("table_to_xml"):
        arguments = "'query_runs', true, true, ''"
    elif function.startswith("schema_to_xml"):
        arguments = "'public', true, true, ''"
    elif function.startswith("database_to_xml"):
        arguments = "true, true, ''"
    elif function == "ts_stat":
        arguments = "'SELECT to_tsvector(question) FROM query_runs'"
    else:
        arguments = "'SELECT id, question, generated_sql FROM query_runs'"
    result = validate_select_sql(
        f"SELECT * FROM {function}({arguments})",
        dialect="postgresql",
    )
    assert not result.ok
    assert "not available" in result.reason


@pytest.mark.parametrize("limit", ["1e9999999999999999999", "1e-9999999999999999999"])
def test_extreme_limit_literals_return_validation_errors(limit):
    result = validate_select_sql(f"SELECT 1 LIMIT {limit}")
    assert not result.ok
    assert result.reason


def test_schema_qualified_query_export_is_rejected_in_select_expression():
    result = validate_select_sql(
        "SELECT pg_catalog.query_to_xml('SELECT * FROM query_runs', true, true, '')",
        dialect="postgresql",
    )
    assert not result.ok
    assert "not available" in result.reason


def test_repairs_postgres_month_functions_for_sqlite_fallback() -> None:
    repaired = deterministic_sql_repair(
        """
        SELECT DATE_TRUNC('month', o.order_date) AS month, SUM(o.total_amount) AS revenue
        FROM orders o
        WHERE EXTRACT(YEAR FROM o.order_date) = 2026
        GROUP BY month
        """,
        "sqlite3.OperationalError near FROM syntax error",
    )
    assert repaired is not None
    assert "substr(CAST(o.order_date AS TEXT), 1, 7)" in repaired
    assert "substr(CAST(o.order_date AS TEXT), 1, 4) = '2026'" in repaired

