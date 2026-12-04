import base64
import binascii
import logging
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import desc, select
from sqlalchemy.exc import SQLAlchemyError

from app.agent.demo_data import DEMO_QUESTIONS
from app.agent.graph import ReviewConflictError, agent
from app.benchmark import run_benchmark
from app.config import get_settings
from app.database import (
    ENGINE,
    app_sessions,
    create_session_record,
    from_json,
    get_db_session,
    init_database,
    introspect_schema,
    json_safe,
    query_runs,
)
from app.models import (
    BenchmarkRequest,
    HistoryItem,
    QueryDraftResponse,
    QueryExecutionResponse,
    QueryRequest,
    ReviewEditRequest,
    ReviewRejectRequest,
    SchemaResponse,
    SessionResponse,
    SQLValidationResponse,
)
from app.rate_limit import protect_expensive_call


settings = get_settings()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_database()
    yield


app = FastAPI(title=settings.app_name, version="1.0.0", lifespan=lifespan)


@app.exception_handler(SQLAlchemyError)
async def database_error_handler(_request: Request, exc: SQLAlchemyError) -> JSONResponse:
    logger.error("Database request failed", exc_info=exc)
    return JSONResponse(status_code=503, content={"detail": "The database is temporarily unavailable. Please try again."})

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def health() -> Dict[str, Any]:
    with ENGINE.connect() as connection:
        connection.exec_driver_sql("SELECT 1")
    return {
        "status": "ok",
        "app": settings.app_name,
        "demo_mode": settings.effective_demo_mode,
        "access_token_required": settings.access_token_required,
        "llm_providers": {
            "openai": bool(settings.openai_api_key),
            "groq": bool(settings.groq_api_key),
            "ollama": bool(settings.ollama_base_url),
        },
    }


@app.post("/sessions", response_model=SessionResponse)
def create_session() -> SessionResponse:
    return SessionResponse(session_id=create_session_record(), demo_mode=settings.effective_demo_mode)


@app.get("/sessions/{session_id}", response_model=SessionResponse)
def get_session(session_id: str) -> SessionResponse:
    with get_db_session() as db:
        if not db.execute(select(app_sessions.c.id).where(app_sessions.c.id == session_id)).first():
            raise HTTPException(status_code=404, detail="Session not found.")
    return SessionResponse(session_id=session_id, demo_mode=settings.effective_demo_mode)


@app.post("/query", response_model=QueryDraftResponse)
def create_query(payload: QueryRequest, request: Request, _: None = Depends(protect_expensive_call)) -> QueryDraftResponse:
    try:
        state = agent.run_to_review(payload.question, payload.session_id, payload.provider)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return QueryDraftResponse(
        query_id=state["query_id"],
        session_id=state["session_id"],
        question=state["question"],
        resolved_question=state.get("resolved_question"),
        generated_sql=state.get("generated_sql"),
        status=state.get("status", "pending_review"),
        requires_review=True,
        schema_context=state.get("schema_context"),
        historical_context=state.get("historical_context"),
        error=state.get("error"),
        demo_mode=settings.effective_demo_mode,
    )


@app.post("/review/{query_id}/approve", response_model=QueryExecutionResponse)
def approve_query(query_id: str, payload: Optional[ReviewEditRequest] = None) -> QueryExecutionResponse:
    try:
        state = agent.approve_query(
            query_id,
            edited_sql=payload.sql if payload is not None else None,
            feedback=payload.feedback if payload is not None else None,
        )
        return QueryExecutionResponse(**agent.get_execution_payload(state))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReviewConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/review/{query_id}/edit", response_model=QueryExecutionResponse)
def edit_query(query_id: str, payload: ReviewEditRequest) -> QueryExecutionResponse:
    try:
        state = agent.approve_query(query_id, edited_sql=payload.sql, feedback=payload.feedback)
        return QueryExecutionResponse(**agent.get_execution_payload(state))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReviewConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/review/{query_id}/validate", response_model=SQLValidationResponse)
def validate_review_query(query_id: str, payload: ReviewEditRequest) -> SQLValidationResponse:
    try:
        return SQLValidationResponse(**agent.validate_review_query(query_id, payload.sql))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/query/{query_id}", response_model=QueryExecutionResponse)
def get_query_result(query_id: str) -> QueryExecutionResponse:
    with get_db_session() as db:
        row = db.execute(select(query_runs).where(query_runs.c.id == query_id)).mappings().first()
        if not row:
            raise HTTPException(status_code=404, detail="Query not found.")
        result = from_json(row["result_json"], {})
        return QueryExecutionResponse(
            query_id=query_id, session_id=row["session_id"], question=row["question"],
            generated_sql=row["generated_sql"], corrected_sql=row["corrected_sql"], final_sql=row["final_sql"],
            status=row["status"], columns=result.get("columns", []), rows=json_safe(result.get("rows", [])),
            plotly_json=json_safe(from_json(row["chart_json"], None)),
            chart_png_available=bool(row["chart_png_base64"]), error=row["error"], latency_ms=row["latency_ms"],
        )


@app.post("/review/{query_id}/reject")
def reject_query(query_id: str, payload: ReviewRejectRequest) -> Dict[str, str]:
    try:
        agent.reject_query(query_id, payload.feedback)
        return {"status": "rejected", "query_id": query_id}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReviewConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/history/{session_id}", response_model=List[HistoryItem])
def history(session_id: str) -> List[HistoryItem]:
    with get_db_session() as db:
        if not db.execute(select(app_sessions.c.id).where(app_sessions.c.id == session_id)).first():
            raise HTTPException(status_code=404, detail="Session not found.")
        rows = db.execute(
            select(query_runs)
            .where(query_runs.c.session_id == session_id)
            .order_by(desc(query_runs.c.created_at))
            .limit(50)
        ).mappings()
        return [
            HistoryItem(
                query_id=row["id"],
                question=row["question"],
                generated_sql=row["generated_sql"],
                corrected_sql=row["corrected_sql"],
                final_sql=row["final_sql"],
                status=row["status"],
                created_at=row["created_at"].isoformat(),
                feedback=row["feedback"],
                error=row["error"],
            )
            for row in rows
        ]


@app.get("/schema", response_model=SchemaResponse)
def schema() -> SchemaResponse:
    return SchemaResponse(tables=introspect_schema(ENGINE))


@app.get("/chart/{query_id}")
def chart(query_id: str, format: str = Query(default="json", pattern="^(json|png)$")) -> Any:
    with get_db_session() as db:
        row = db.execute(select(query_runs).where(query_runs.c.id == query_id)).mappings().first()
        if not row:
            raise HTTPException(status_code=404, detail="Query not found.")
        if format == "png":
            if not row["chart_png_base64"]:
                raise HTTPException(status_code=404, detail="PNG chart export is not available for this query.")
            try:
                png = base64.b64decode(row["chart_png_base64"], validate=True)
            except (ValueError, binascii.Error) as exc:
                raise HTTPException(status_code=404, detail="PNG chart export is unavailable. Run the query again.") from exc
            return Response(content=png, media_type="image/png")
        return json_safe(from_json(row["chart_json"], {"data": [], "layout": {"title": "No chart available"}}))


@app.post("/benchmark")
def benchmark(payload: BenchmarkRequest, request: Request, _: None = Depends(protect_expensive_call)) -> Dict[str, Any]:
    return run_benchmark(payload.providers, payload.questions)


@app.get("/demo/questions")
def demo_questions() -> Dict[str, List[str]]:
    return {"questions": DEMO_QUESTIONS}

