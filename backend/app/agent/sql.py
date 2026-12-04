import re
from dataclasses import dataclass
from typing import Optional

import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType


PRIVATE_TABLES = {"app_sessions", "query_runs"}
SYSTEM_SCHEMAS = {"pg_catalog", "information_schema"}
UNSAFE_FUNCTIONS = {
    "load_extension", "readfile", "writefile", "lo_import", "lo_export", "dblink", "dblink_connect",
    "dblink_exec", "nextval", "setval", "current_setting", "set_config", "ts_stat",
}
UNSAFE_FUNCTION_PREFIXES = (
    "pg_", "dblink_", "pragma_", "crosstab",
    "query_to_xml", "table_to_xml", "schema_to_xml", "database_to_xml",
)


@dataclass
class SqlValidationResult:
    ok: bool
    sql: Optional[str] = None
    reason: Optional[str] = None


def clean_sql(sql: str) -> str:
    return sql.strip().removesuffix(";").rstrip()


def validate_select_sql(sql: str, row_limit: int = 500, dialect: Optional[str] = None) -> SqlValidationResult:
    """Check supported read-only query shapes and known unsafe operations.

    Database roles must still restrict accessible tables and functions. This
    parser is a guardrail, not a security sandbox for arbitrary SQL or UDFs.
    """
    source = sql.strip()
    if not source:
        return SqlValidationResult(False, reason="SQL is empty.")
    if source.startswith("```"):
        return SqlValidationResult(False, reason="Enter only SQL, without Markdown code fences.")
    read_dialect = "postgres" if dialect == "postgresql" else dialect
    try:
        tokens = sqlglot.tokenize(source, read=read_dialect)
        if any(token.comments for token in tokens):
            return SqlValidationResult(False, reason="SQL comments are not allowed in executable queries.")
        # A semicolon in a quoted value is not a statement delimiter.
        delimiters = [index for index, token in enumerate(tokens) if token.token_type == TokenType.SEMICOLON]
        if delimiters and delimiters != [len(tokens) - 1]:
            return SqlValidationResult(False, reason="Only one SQL statement is allowed.")
        cleaned = clean_sql(source)
        parsed = sqlglot.parse(cleaned, read=read_dialect)
        if len(parsed) != 1:
            return SqlValidationResult(False, reason="Only one SQL statement is allowed.")
        tree = parsed[0]
        if not isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
            return SqlValidationResult(False, reason="Only SELECT queries are allowed.")
        dangerous_nodes = tuple(
            getattr(exp, name)
            for name in ["Delete", "Drop", "Insert", "Update", "Create", "Alter", "Command", "Into", "Lock", "Merge", "Copy"]
            if hasattr(exp, name)
        )
        if dangerous_nodes and any(tree.find(node_type) for node_type in dangerous_nodes):
            return SqlValidationResult(False, reason="Query contains a write or DDL operation.")
        if any(not select.expressions for select in tree.find_all(exp.Select)):
            return SqlValidationResult(False, reason="SQL parse error: SELECT must include a column or expression.")
        for table in tree.find_all(exp.Table):
            name = table.name.lower()
            if name in PRIVATE_TABLES or name.startswith(("sqlite_", "pg_")) or table.db.lower() in SYSTEM_SCHEMAS:
                return SqlValidationResult(False, reason="Only business data may be queried; application history and system tables are private.")
        for function in tree.find_all(exp.Func):
            name = (function.name if isinstance(function, exp.Anonymous) else function.sql_name()).lower()
            if name in UNSAFE_FUNCTIONS or name.startswith(UNSAFE_FUNCTION_PREFIXES):
                return SqlValidationResult(False, reason=f"Function {name} is not available in read-only business queries.")
        limited = apply_limit(cleaned, row_limit, tree)
    except Exception as exc:
        reason = re.sub(r"\x1b\[[0-9;]*m", "", str(exc))
        return SqlValidationResult(False, reason=f"SQL parse error: {reason}")

    return SqlValidationResult(True, sql=limited)


def apply_limit(sql: str, row_limit: int, tree: Optional[exp.Expression] = None) -> str:
    tree = tree if tree is not None else sqlglot.parse_one(sql)
    row_limit = max(1, row_limit)
    limit = tree.args.get("limit")
    if limit is not None:
        count = limit.expression
        if isinstance(count, exp.Literal) and count.is_int and 0 <= int(count.this) <= row_limit:
            return sql
        # Preserve the reviewed query and its ordering/offset while enforcing the cap.
        return f"SELECT * FROM ({sql}) AS limited_query LIMIT {row_limit}"
    if tree.args.get("offset") is not None:
        return f"SELECT * FROM ({sql}) AS limited_query LIMIT {row_limit}"
    return f"{sql} LIMIT {row_limit}"


def deterministic_sql_repair(sql: str, error: str) -> Optional[str]:
    lowered = error.lower()
    repaired = clean_sql(sql)
    portable = re.sub(
        r"DATE_TRUNC\(\s*'month'\s*,\s*([^)]+?)\s*\)",
        r"substr(CAST(\1 AS TEXT), 1, 7)",
        repaired,
        flags=re.IGNORECASE,
    )
    portable = re.sub(
        r"EXTRACT\(\s*YEAR\s+FROM\s+([^)]+?)\s*\)\s*=\s*(\d{4})",
        r"substr(CAST(\1 AS TEXT), 1, 4) = '\2'",
        portable,
        flags=re.IGNORECASE,
    )
    if portable != repaired and any(term in lowered for term in ["syntax", "date_trunc", "extract"]):
        return portable
    replacements = {
        "revenue": "total_amount",
        "customer_name": "name",
        "region": "name",
        "order_month": "month",
    }
    if "no such column" in lowered or "does not exist" in lowered:
        for bad, good in replacements.items():
            if re.search(rf"\b{bad}\b", repaired, flags=re.IGNORECASE):
                return re.sub(rf"\b{bad}\b", good, repaired, flags=re.IGNORECASE)
    if "syntax" in lowered:
        return clean_sql(repaired)
    return None

