import time
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, TypedDict

from sqlalchemy import or_, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from app.agent.llm import generate_sql as llm_generate_sql
from app.agent.rag import retrieve_historical_queries, retrieve_schema_context
from app.agent.sql import validate_select_sql
from app.agent.visualization import chart_hint_from_question, generate_matplotlib_png, generate_plotly_json
from app.config import get_settings
from app.database import (
    ENGINE,
    app_sessions,
    from_json,
    get_db_session,
    get_session_memory,
    json_safe,
    query_runs,
    rows_to_dicts,
    to_json,
    update_session_memory,
)


QUERY_TIMEOUT_SECONDS = 15
REVIEW_LEASE_SECONDS = 60


class ReviewConflictError(RuntimeError):
    pass


class AgentState(TypedDict, total=False):
    session_id: str
    query_id: str
    question: str
    resolved_question: str
    provider: Optional[str]
    schema_context: str
    historical_context: str
    memory: Dict[str, Any]
    generated_sql: Optional[str]
    corrected_sql: Optional[str]
    final_sql: Optional[str]
    status: str
    error: Optional[str]
    requires_review: bool
    rows: List[Dict[str, Any]]
    columns: List[str]
    plotly_json: Dict[str, Any]
    chart_png_base64: Optional[str]
    chart_hint: Optional[str]
    latency_ms: float
    review_started_at: datetime


class TextToSQLAgent:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.engine = ENGINE
        self.review_graph = self._build_review_graph()
        self.execution_graph = self._build_execution_graph()

    def _build_review_graph(self) -> Any:
        try:
            from langgraph.graph import END, START, StateGraph

            graph = StateGraph(AgentState)
            graph.add_node("understand_question", self.understand_question)
            graph.add_node("retrieve_schema_context", self.retrieve_schema_context)
            graph.add_node("retrieve_historical_queries", self.retrieve_historical_queries)
            graph.add_node("generate_sql", self.generate_sql)
            graph.add_node("validate_sql", self.validate_sql)
            graph.add_node("human_review", self.human_review)
            graph.add_node("store_history", self.store_history)

            graph.add_edge(START, "understand_question")
            graph.add_edge("understand_question", "retrieve_schema_context")
            graph.add_edge("retrieve_schema_context", "retrieve_historical_queries")
            graph.add_edge("retrieve_historical_queries", "generate_sql")
            graph.add_edge("generate_sql", "validate_sql")
            graph.add_edge("validate_sql", "human_review")
            graph.add_edge("human_review", "store_history")
            graph.add_edge("store_history", END)
            return graph.compile()
        except Exception:
            return None

    def _build_execution_graph(self) -> Any:
        try:
            from langgraph.graph import END, START, StateGraph

            graph = StateGraph(AgentState)
            graph.add_node("execute_sql", self.execute_sql)
            graph.add_node("generate_visualization", self.generate_visualization)

            graph.add_edge(START, "execute_sql")
            graph.add_conditional_edges(
                "execute_sql",
                self._route_after_execute,
                {
                    "store_history": END,
                    "generate_visualization": "generate_visualization",
                },
            )
            graph.add_edge("generate_visualization", END)
            return graph.compile()
        except Exception:
            return None

    def _route_after_execute(self, state: AgentState) -> str:
        if state.get("status") == "execution_failed":
            return "store_history"
        return "generate_visualization"

    def run_to_review(self, question: str, session_id: Optional[str], provider: Optional[str] = None) -> AgentState:
        if not session_id:
            with get_db_session() as db:
                session_id = uuid.uuid4().hex
                db.execute(
                    app_sessions.insert().values(
                        id=session_id,
                        created_at=datetime.now(timezone.utc),
                        memory_json=to_json({"turns": [], "last_sql": None, "last_question": None}),
                    )
                )
        else:
            with get_db_session() as db:
                if not db.execute(select(app_sessions.c.id).where(app_sessions.c.id == session_id)).first():
                    raise ValueError("Session not found. Start a new session and try again.")
        state: AgentState = {"question": question, "session_id": session_id, "provider": provider}
        if self.review_graph:
            return self.review_graph.invoke(state)
        for node in [
            self.understand_question,
            self.retrieve_schema_context,
            self.retrieve_historical_queries,
            self.generate_sql,
            self.validate_sql,
            self.human_review,
            self.store_history,
        ]:
            state.update(node(state))
        return state

    def understand_question(self, state: AgentState) -> AgentState:
        with get_db_session() as db:
            memory = get_session_memory(db, state["session_id"])
        question = state["question"].strip()
        resolved = question
        if memory.get("last_question") and any(
            phrase in question.lower() for phrase in ["now ", "group it", "show only", "plot this", "last month"]
        ):
            resolved = f"{question}\nFollow-up to: {memory.get('last_question')}\nPrevious SQL: {memory.get('last_sql')}"
        return {"memory": memory, "resolved_question": resolved}

    def retrieve_schema_context(self, state: AgentState) -> AgentState:
        context = retrieve_schema_context(state["resolved_question"], self.engine)
        return {"schema_context": context}

    def retrieve_historical_queries(self, state: AgentState) -> AgentState:
        with get_db_session() as db:
            context = retrieve_historical_queries(state["resolved_question"], state["session_id"], db)
        return {"historical_context": context}

    def generate_sql(self, state: AgentState) -> AgentState:
        start = time.perf_counter()
        try:
            result = llm_generate_sql(
                state["question"],
                state["schema_context"],
                state["historical_context"],
                state.get("memory", {}),
                self.settings,
                state.get("provider"),
            )
            return {
                "generated_sql": result.get("sql"),
                "chart_hint": result.get("chart"),
                "status": "generated",
                "error": result.get("error"),
                "latency_ms": round((time.perf_counter() - start) * 1000, 2),
            }
        except Exception as exc:
            return {
                "generated_sql": None,
                "status": "generation_failed",
                "error": str(exc),
                "latency_ms": round((time.perf_counter() - start) * 1000, 2),
            }

    def validate_sql(self, state: AgentState) -> AgentState:
        sql = state.get("generated_sql")
        if not sql:
            return {"status": "generation_failed", "error": state.get("error") or "No SQL was generated."}
        validation = validate_select_sql(sql, self.settings.query_row_limit, dialect=self.engine.dialect.name)
        if not validation.ok:
            return {"status": "validation_failed", "error": validation.reason}
        return {"generated_sql": validation.sql, "status": "pending_review"}

    def human_review(self, state: AgentState) -> AgentState:
        return {"requires_review": True, "status": state.get("status", "pending_review")}

    def store_history(self, state: AgentState) -> AgentState:
        query_id = state.get("query_id") or uuid.uuid4().hex
        now = datetime.now(timezone.utc)
        with get_db_session() as db:
            existing = db.execute(select(query_runs.c.id).where(query_runs.c.id == query_id)).first()
            values = {
                "session_id": state["session_id"],
                "question": state["question"],
                "resolved_question": state.get("resolved_question"),
                "generated_sql": state.get("generated_sql"),
                "corrected_sql": state.get("corrected_sql"),
                "final_sql": state.get("final_sql"),
                "status": state.get("status", "pending_review"),
                "schema_context": state.get("schema_context"),
                "historical_context": state.get("historical_context"),
                "result_json": to_json({"columns": state.get("columns", []), "rows": state.get("rows", [])})
                if "rows" in state
                else None,
                "chart_json": to_json(state.get("plotly_json")) if state.get("plotly_json") else None,
                "chart_png_base64": state.get("chart_png_base64"),
                "error": state.get("error"),
                "latency_ms": state.get("latency_ms"),
                "updated_at": now,
            }
            if existing:
                db.execute(query_runs.update().where(query_runs.c.id == query_id).values(**values))
            else:
                values["id"] = query_id
                values["created_at"] = now
                db.execute(query_runs.insert().values(**values))
        return {"query_id": query_id}

    def approve_query(self, query_id: str, edited_sql: Optional[str] = None, feedback: Optional[str] = None) -> AgentState:
        started_at = datetime.now(timezone.utc)
        with get_db_session() as db:
            row = db.execute(select(query_runs).where(query_runs.c.id == query_id)).mappings().first()
            if not row:
                raise ValueError("Query not found.")
            claimed = db.execute(
                query_runs.update().where(
                    query_runs.c.id == query_id,
                    or_(query_runs.c.status != "executing", query_runs.c.updated_at < started_at - timedelta(seconds=REVIEW_LEASE_SECONDS)),
                ).values(
                    status="executing", updated_at=started_at, error=None,
                    result_json=None, chart_json=None, chart_png_base64=None,
                )
            )
            if claimed.rowcount != 1:
                raise ReviewConflictError("This query is already running. Wait for it to finish before reviewing it again.")
            row = db.execute(select(query_runs).where(query_runs.c.id == query_id)).mappings().one()
            memory = get_session_memory(db, row["session_id"])
        # An explicit editor value is authoritative, even when it is empty.
        # Legacy clients without a body rerun the most recently reviewed SQL.
        sql = edited_sql if edited_sql is not None else (
            row["final_sql"] if row["final_sql"] is not None else row["generated_sql"]
        )
        state: AgentState = {
            "query_id": query_id,
            "session_id": row["session_id"],
            "question": row["question"],
            "resolved_question": row["resolved_question"] or row["question"],
            "provider": None,
            "schema_context": row["schema_context"] or "",
            "historical_context": row["historical_context"] or "",
            "memory": memory,
            "generated_sql": row["generated_sql"],
            "corrected_sql": (
                row["corrected_sql"] if edited_sql is None
                else edited_sql if edited_sql != row["generated_sql"] else None
            ),
            "final_sql": sql,
            "chart_hint": None,
            "review_started_at": started_at,
        }
        state.update(self.validate_final_sql(state))
        if state["status"] == "validation_failed":
            state.update(self.store_execution_result(state, feedback))
            return state

        try:
            if self.execution_graph:
                state = self.execution_graph.invoke(state)
            else:
                state.update(self.execute_sql(state))
                if state["status"] == "completed":
                    state.update(self.generate_visualization(state))
        except Exception:
            state.update(status="execution_failed", error="Query execution failed. Please retry.", rows=[], columns=[])
        state.update(self.store_execution_result(state, feedback))
        return state

    def validate_final_sql(self, state: AgentState) -> AgentState:
        validation = validate_select_sql(
            state.get("final_sql") or "", self.settings.query_row_limit, dialect=self.engine.dialect.name
        )
        if not validation.ok:
            return {"status": "validation_failed", "error": validation.reason}
        return {"final_sql": validation.sql, "status": "approved"}

    @contextmanager
    def read_only_connection(self) -> Iterator[Connection]:
        with self.engine.connect() as connection:
            dialect = self.engine.dialect.name
            if dialect == "postgresql":
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                connection.exec_driver_sql("SET LOCAL statement_timeout = '15s'")
            elif dialect == "sqlite":
                connection.exec_driver_sql("PRAGMA query_only = ON")
                deadline = time.monotonic() + QUERY_TIMEOUT_SECONDS
                connection.connection.driver_connection.set_progress_handler(
                    lambda: int(time.monotonic() >= deadline), 1000
                )
            try:
                yield connection
            finally:
                if dialect == "sqlite":
                    connection.connection.driver_connection.set_progress_handler(None, 0)
                connection.rollback()
                if dialect == "sqlite":
                    # This connection returns to a pool also used to save history.
                    connection.exec_driver_sql("PRAGMA query_only = OFF")
                    connection.rollback()

    def validate_review_query(self, query_id: str, sql: str) -> Dict[str, Any]:
        with get_db_session() as db:
            if not db.execute(select(query_runs.c.id).where(query_runs.c.id == query_id)).first():
                raise ValueError("Query not found.")
        validation = validate_select_sql(sql, self.settings.query_row_limit, dialect=self.engine.dialect.name)
        if not validation.ok:
            return {"valid": False, "error": validation.reason}
        try:
            # EXPLAIN compiles without running the query. Never use ANALYZE here.
            with self.read_only_connection() as connection:
                connection.exec_driver_sql(
                    f"EXPLAIN {validation.sql}", execution_options={"no_parameters": True}
                ).close()
        except Exception as exc:
            if isinstance(exc, DBAPIError) and (exc.connection_invalidated or exc.statement is None):
                raise
            return {"valid": False, "error": str(getattr(exc, "orig", exc))}
        return {"valid": True, "sql": validation.sql}

    def execute_sql(self, state: AgentState) -> AgentState:
        start = time.perf_counter()
        try:
            with self.read_only_connection() as connection:
                result = connection.exec_driver_sql(state["final_sql"], execution_options={"no_parameters": True})
                columns = list(result.keys())
                duplicates = sorted(name for name, count in Counter(columns).items() if count > 1)
                if duplicates:
                    result.close()
                    raise ValueError(
                        f"Duplicate result column names: {', '.join(duplicates)}. "
                        "Give each selected column a unique alias using AS."
                    )
                rows = rows_to_dicts(result.fetchall())
            return {
                "status": "completed",
                "rows": rows,
                "columns": columns,
                "error": None,
                "latency_ms": round((time.perf_counter() - start) * 1000, 2),
            }
        except Exception as exc:
            error = str(getattr(exc, "orig", exc))
            if error == "interrupted" and self.engine.dialect.name == "sqlite":
                error = "Query execution timed out. Simplify the query and try again."
            return {
                "status": "execution_failed",
                "error": error,
                "rows": [],
                "columns": [],
                "latency_ms": round((time.perf_counter() - start) * 1000, 2),
            }

    def generate_visualization(self, state: AgentState) -> AgentState:
        rows = state.get("rows", [])
        hint = state.get("chart_hint") or chart_hint_from_question(state["question"])
        plotly_json = generate_plotly_json(rows, state["question"], hint)
        png = generate_matplotlib_png(rows, hint, state["question"]) if self.settings.enable_matplotlib_export else None
        return {"plotly_json": json_safe(plotly_json), "chart_png_base64": png}

    def store_execution_result(self, state: AgentState, feedback: Optional[str]) -> AgentState:
        now = datetime.now(timezone.utc)
        with get_db_session() as db:
            values = {
                "corrected_sql": state.get("corrected_sql"),
                "final_sql": state.get("final_sql"),
                "status": state.get("status"),
                "result_json": to_json({"columns": state.get("columns", []), "rows": state.get("rows", [])}),
                "chart_json": to_json(state.get("plotly_json")) if state.get("plotly_json") else None,
                "chart_png_base64": state.get("chart_png_base64"),
                "feedback": feedback,
                "error": state.get("error"),
                "latency_ms": state.get("latency_ms"),
                "updated_at": now,
            }
            saved = db.execute(query_runs.update().where(
                query_runs.c.id == state["query_id"], query_runs.c.status == "executing",
                query_runs.c.updated_at == state["review_started_at"],
            ).values(**values))
            if saved.rowcount != 1:
                raise ReviewConflictError("This review was superseded by a newer action. Refresh the query history.")
            update_session_memory(db, state["session_id"], state["question"], state.get("final_sql"), state["status"])
        return state

    def reject_query(self, query_id: str, feedback: Optional[str]) -> None:
        now = datetime.now(timezone.utc)
        with get_db_session() as db:
            row = db.execute(select(query_runs).where(query_runs.c.id == query_id)).mappings().first()
            if not row:
                raise ValueError("Query not found.")
            rejected = db.execute(
                query_runs.update()
                .where(
                    query_runs.c.id == query_id,
                    or_(query_runs.c.status != "executing", query_runs.c.updated_at < now - timedelta(seconds=REVIEW_LEASE_SECONDS)),
                )
                .values(
                    status="rejected", feedback=feedback, error=None,
                    result_json=None, chart_json=None, chart_png_base64=None, latency_ms=None,
                    updated_at=now,
                )
            )
            if rejected.rowcount != 1:
                raise ReviewConflictError("This query is already running. Wait for it to finish before rejecting it.")
            update_session_memory(db, row["session_id"], row["question"], row["generated_sql"], "rejected")

    def get_execution_payload(self, state: AgentState) -> Dict[str, Any]:
        return {
            "query_id": state["query_id"],
            "session_id": state["session_id"],
            "question": state["question"],
            "generated_sql": state.get("generated_sql"),
            "corrected_sql": state.get("corrected_sql"),
            "final_sql": state.get("final_sql"),
            "status": state.get("status", "unknown"),
            "columns": state.get("columns", []),
            "rows": state.get("rows", []),
            "plotly_json": state.get("plotly_json"),
            "chart_png_available": bool(state.get("chart_png_base64")),
            "error": state.get("error"),
            "latency_ms": state.get("latency_ms"),
        }


agent = TextToSQLAgent()

