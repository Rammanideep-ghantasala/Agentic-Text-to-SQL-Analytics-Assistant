from functools import lru_cache
from pathlib import Path
from typing import List, Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=(Path(__file__).resolve().parents[2] / ".env", Path(__file__).resolve().parents[1] / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Agentic Text-to-SQL Assistant"
    environment: str = "local"

    database_url: Optional[str] = Field(default=None, alias="DATABASE_URL")

    openai_api_key: Optional[str] = Field(default=None, alias="OPENAI_API_KEY")
    openai_model: str = Field(default="gpt-4o-mini", alias="OPENAI_MODEL")
    groq_api_key: Optional[str] = Field(default=None, alias="GROQ_API_KEY")
    groq_base_url: str = Field(default="https://api.groq.com/openai/v1", alias="GROQ_BASE_URL")
    groq_model: str = Field(default="openai/gpt-oss-120b", alias="GROQ_MODEL")
    ollama_base_url: Optional[str] = Field(default=None, alias="OLLAMA_BASE_URL")
    ollama_model: str = Field(default="llama2", alias="OLLAMA_MODEL")

    demo_mode: bool = Field(default=False, alias="DEMO_MODE")
    frontend_origin: str = Field(default="http://localhost:3000", alias="FRONTEND_ORIGIN")
    cors_allow_origins: str = Field(default="", alias="CORS_ALLOW_ORIGINS")

    llm_access_token: Optional[str] = Field(default=None, alias="LLM_ACCESS_TOKEN")
    rate_limit_per_minute: int = Field(default=10, ge=1, le=10000, alias="RATE_LIMIT_PER_MINUTE")
    query_row_limit: int = Field(default=200, ge=1, le=10000, alias="QUERY_ROW_LIMIT")
    enable_matplotlib_export: bool = Field(default=False, alias="ENABLE_MATPLOTLIB_EXPORT")

    @property
    def effective_demo_mode(self) -> bool:
        return self.demo_mode or not (self.openai_api_key or self.groq_api_key or self.ollama_base_url)

    @property
    def access_token_required(self) -> bool:
        return not self.effective_demo_mode and bool(self.llm_access_token)

    @property
    def allowed_origins(self) -> List[str]:
        origins = [self.frontend_origin.strip().rstrip("/"), "http://localhost:3000", "http://127.0.0.1:3000"]
        if self.cors_allow_origins:
            origins.extend([origin.strip().rstrip("/") for origin in self.cors_allow_origins.split(",") if origin.strip()])
        return sorted(set(origins))


@lru_cache
def get_settings() -> Settings:
    return Settings()

