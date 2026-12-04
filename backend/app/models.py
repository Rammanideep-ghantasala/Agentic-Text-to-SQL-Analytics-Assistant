from typing import Annotated, Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, StringConstraints, field_validator


Provider = Literal["openai", "groq", "ollama", "demo"]
QuestionText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=4000)]


class SessionResponse(BaseModel):
    session_id: str
    demo_mode: bool


class QueryRequest(BaseModel):
    question: str = Field(..., min_length=2, max_length=4000)
    session_id: Optional[str] = Field(default=None, min_length=1, max_length=64)
    provider: Optional[Provider] = Field(default=None, description="openai, groq, ollama, or demo")

    @field_validator("question", mode="before")
    @classmethod
    def trim_question(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value


class QueryDraftResponse(BaseModel):
    query_id: str
    session_id: str
    question: str
    resolved_question: Optional[str] = None
    generated_sql: Optional[str] = None
    status: str
    requires_review: bool = True
    schema_context: Optional[str] = None
    historical_context: Optional[str] = None
    error: Optional[str] = None
    demo_mode: bool


class ReviewEditRequest(BaseModel):
    # Empty editor contents must reach SQL validation, never fall back to stored SQL.
    sql: str = Field(max_length=50000)
    feedback: Optional[str] = Field(default=None, max_length=4000)


class SQLValidationResponse(BaseModel):
    valid: bool
    sql: Optional[str] = None
    error: Optional[str] = None


class ReviewRejectRequest(BaseModel):
    feedback: Optional[str] = Field(default=None, max_length=4000)


class QueryExecutionResponse(BaseModel):
    query_id: str
    session_id: str
    question: str
    generated_sql: Optional[str]
    corrected_sql: Optional[str] = None
    final_sql: Optional[str] = None
    status: str
    columns: List[str] = Field(default_factory=list)
    rows: List[Dict[str, Any]] = Field(default_factory=list)
    plotly_json: Optional[Dict[str, Any]] = None
    chart_png_available: bool = False
    error: Optional[str] = None
    latency_ms: Optional[float] = None


class HistoryItem(BaseModel):
    query_id: str
    question: str
    generated_sql: Optional[str]
    corrected_sql: Optional[str]
    final_sql: Optional[str]
    status: str
    created_at: str
    feedback: Optional[str] = None
    error: Optional[str] = None


class SchemaResponse(BaseModel):
    tables: List[Dict[str, Any]]


class BenchmarkRequest(BaseModel):
    providers: List[Provider] = Field(default_factory=lambda: ["openai", "groq", "ollama"], min_length=1, max_length=4)
    questions: Optional[List[QuestionText]] = Field(default=None, min_length=1, max_length=20)

    @field_validator("providers")
    @classmethod
    def unique_providers(cls, value: List[Provider]) -> List[Provider]:
        return list(dict.fromkeys(value))

