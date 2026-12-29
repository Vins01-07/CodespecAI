from pathlib import Path
import json
import re
from urllib.parse import urlsplit
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from app.core.llm.prompts import CODESPEC_SYSTEM_PROMPT

_VALID_EMBEDDING_PROVIDERS = frozenset({"dual", "tei", "local"})
_WEAK_NEO4J_PASSWORDS = frozenset({"password", "password123", "neo4j", "changeme", "admin"})


def _is_local_qdrant_url(url: str) -> bool:
    """Return True for loopback or single-label private Docker service Qdrant URLs."""
    parsed = urlsplit((url or "").strip())
    host = (parsed.hostname or "").lower()
    if not host:
        return True
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    # Single-label hostnames (e.g. "qdrant") represent private Docker Compose services.
    if "." not in host and parsed.scheme.lower() == "http":
        return True
    return False


##configuration for the appliication, including database connections, API prefixes, and other settings.
class Settings(BaseSettings):
    APP_NAME: str = "CodeSpec AI"
    DEBUG: bool = False
    API_V1_PREFIX: str = "/api/v1"
    CORS_ALLOWED_ORIGINS: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173"]
    )
    CORS_ALLOW_CREDENTIALS: bool = True

    REDIS_URL: str = "redis://localhost:6379/0"
    CELERY_RESULT_BACKEND: str | None = None

    NEO4J_URI: str = "bolt://localhost:7687"
    NEO4J_USERNAME: str = "neo4j"
    NEO4J_PASSWORD: str = "password123"

    REPO_WORKSPACE_DIR: str = str(Path("/tmp/codespec_repos"))
    MAX_ZIP_UPLOAD_BYTES: int = Field(default=50 * 1024 * 1024, ge=1)
    MAX_ZIP_EXTRACTED_BYTES: int = Field(default=200 * 1024 * 1024, ge=1)
    MAX_ZIP_ENTRIES: int = Field(default=10_000, ge=1)
    ALLOW_LOCAL_GIT_REPOS: bool = False
    ALLOW_PRIVATE_GIT_HOSTS: bool = False

    QDRANT_URL: str = "http://localhost:6333"
    QDRANT_API_KEY: str | None = None
    QDRANT_REQUIRE_API_KEY: bool = False
    QDRANT_COLLECTION: str = "codespec_chunks"
    QDRANT_VECTOR_SIZE: int = Field(default=1024, ge=1)
    QDRANT_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0)

    EMBEDDING_MODEL_PATH: str = "BAAI/bge-m3"
    EMBEDDING_LOCAL_FILES_ONLY: bool = True
    EMBEDDING_DEVICE: str = "cpu"
    EMBEDDING_CACHE_DIR: str = "./workspace/model-cache"
    EMBEDDING_BATCH_SIZE: int = Field(default=8, ge=1, le=128)
    EMBEDDING_MAX_LENGTH: int = Field(default=1024, ge=16, le=8192)
    TEI_ENDPOINT: str | None = None
    TEI_TIMEOUT_SECONDS: float = Field(default=60.0, gt=0)
    EMBEDDING_PROVIDER: str = "dual"  # "dual", "tei", "local"

    QDRANT_UPSERT_BATCH_SIZE: int = Field(default=64, ge=1, le=512)

    INDEX_MAX_CHUNK_CHARS: int = Field(default=1800, ge=100, le=20000)
    INDEX_CHUNK_OVERLAP_LINES: int = Field(default=2, ge=0, le=100)
    INDEX_MIN_CHUNK_CHARS: int = Field(default=20, ge=0)
    INDEX_MAX_FILE_BYTES: int = Field(default=2_000_000, ge=1)
    INDEX_BATCH_SIZE: int = Field(default=16, ge=1, le=256)
    INDEX_TOP_K: int = Field(default=8, ge=1, le=50)
    INDEX_SCORE_THRESHOLD: float = Field(default=0.0, ge=0, le=1)
    INDEX_MAX_CONTEXT_CHARS: int = Field(default=12000, ge=100, le=200000)
    IMPACT_MAX_DEPTH: int = Field(default=3, ge=1, le=8)
    IMPACT_MAX_RESULTS: int = Field(default=200, ge=1, le=1000)
    INDEX_LOCK_TIMEOUT_SECONDS: int = Field(default=3600, ge=60)
    INDEX_LOCK_WAIT_SECONDS: int = Field(default=30, ge=1, le=300)

    NEO4J_QUERY_TIMEOUT_SECONDS: float = Field(default=15.0, gt=0)
    NEO4J_CONNECTION_TIMEOUT_SECONDS: float = Field(default=5.0, gt=0)
    HEALTH_CHECK_TIMEOUT_SECONDS: float = Field(default=5.0, gt=0)
    TASK_STALE_TIMEOUT_SECONDS: int = Field(default=600, ge=30)
    TASK_PENDING_TIMEOUT_SECONDS: int = Field(default=1800, ge=60)
    REDIS_CACHE_ENABLED: bool = True
    REDIS_CACHE_TTL_SECONDS: int = Field(default=3600, ge=1)

    OLLAMA_BASE_URL: str = "http://host.docker.internal:11434"
    OLLAMA_MODEL: str = "qwen3.5:4b"
    OLLAMA_TIMEOUT: float = Field(default=120.0, gt=0)
    OLLAMA_CONNECT_TIMEOUT: float = Field(default=5.0, gt=0)
    OLLAMA_KEEP_ALIVE: str | None = "10m"
    OLLAMA_HEALTH_RETRIES: int = Field(default=2, ge=0, le=5)
    OLLAMA_HEALTH_RETRY_DELAY_SECONDS: float = Field(default=0.25, ge=0)
    OLLAMA_TEMPERATURE: float = Field(default=0.2, ge=0.0, le=2.0)
    OLLAMA_NUM_PREDICT: int = Field(default=2048, ge=64, le=8192)
    OLLAMA_NUM_CTX: int = Field(default=4096, ge=1024, le=32768)
    OLLAMA_MAX_CONCURRENCY: int = Field(default=1, ge=1, le=16)
    AI_TOP_K: int = Field(default=6, ge=1, le=20)
    AI_MAX_CONTEXT_CHARS: int = Field(default=10000, ge=500, le=50000)
    OLLAMA_SYSTEM_PROMPT: str = CODESPEC_SYSTEM_PROMPT

    @field_validator("CORS_ALLOWED_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, value):
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    return [str(item).strip() for item in parsed if str(item).strip()]
            return [item.strip() for item in stripped.split(",") if item.strip()]
        return value

    @field_validator("EMBEDDING_PROVIDER")
    @classmethod
    def validate_embedding_provider(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in _VALID_EMBEDDING_PROVIDERS:
            allowed = ", ".join(sorted(_VALID_EMBEDDING_PROVIDERS))
            raise ValueError(f"EMBEDDING_PROVIDER must be one of: {allowed}")
        return normalized

    @field_validator("EMBEDDING_DEVICE")
    @classmethod
    def validate_embedding_device(cls, value: str) -> str:
        if value != "auto" and value != "cpu" and not re.fullmatch(r"cuda(?::\d+)?", value):
            raise ValueError("EMBEDDING_DEVICE must be cpu, auto, or cuda[:index]")
        return value

    @model_validator(mode="after")
    def validate_production_config(self) -> "Settings":
        if self.CORS_ALLOW_CREDENTIALS and any(
            origin.strip() == "*" for origin in self.CORS_ALLOWED_ORIGINS
        ):
            raise ValueError(
                "CORS_ALLOWED_ORIGINS cannot contain '*' when CORS_ALLOW_CREDENTIALS is enabled"
            )

        if self.EMBEDDING_PROVIDER == "tei" and not (self.TEI_ENDPOINT or "").strip():
            raise ValueError(
                "TEI_ENDPOINT is required when EMBEDDING_PROVIDER is set to 'tei'"
            )

        if not self.DEBUG:
            password = (self.NEO4J_PASSWORD or "").strip()
            if not password or password.lower() in _WEAK_NEO4J_PASSWORDS:
                raise ValueError(
                    "A non-empty, non-placeholder NEO4J_PASSWORD is required when DEBUG is False"
                )
            requires_qdrant_key = self.QDRANT_REQUIRE_API_KEY or not _is_local_qdrant_url(
                self.QDRANT_URL
            )
            if requires_qdrant_key and not (self.QDRANT_API_KEY or "").strip():
                raise ValueError(
                    "QDRANT_API_KEY is required for remote or authenticated Qdrant deployments"
                )

        return self

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()