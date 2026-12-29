"""
CodeSpec AI — FastAPI application entry point.

Startup sequence:
  1. Neo4j schema constraints & indexes created (idempotent)
  2. All API routers mounted under /api/v1

Routes:
  /api/v1/repos/*    — repository ingestion & task polling
  /api/v1/graph/*    — Neo4j graph query endpoints
    /api/v1/impact/*   — graph-based impact analysis
    /api/v1/retrieval/*— repository-scoped hybrid retrieval
    /api/v1/rag/*      — structured grounded context (no generation)
    /api/v1/chat/*     — reserved for a future LLM layer
  /api/v1/diagrams/* — [Module 4 stub] architecture diagrams
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import settings
from app.core.health import check_readiness
from app.db.neo4j import close_driver, init_neo4j_schema
from app.api.deps import get_ollama_provider, get_vector_store
from app.api.routes import repos, graph, impact, chat, diagrams, rag, retrieval

logging.basicConfig(
    level=logging.DEBUG if settings.DEBUG else logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s — %(message)s",
)
logger = logging.getLogger(__name__)


async def _run_with_backoff(
    name: str,
    operation: Callable[[], object],
    *,
    max_attempts: int = 5,
    initial_delay: float = 1.0,
    max_delay: float = 8.0,
) -> bool:
    """Run a synchronous startup operation with bounded exponential backoff."""
    delay = initial_delay
    for attempt in range(1, max_attempts + 1):
        try:
            await asyncio.to_thread(operation)
            return True
        except Exception as exc:
            if attempt == max_attempts:
                logger.warning(
                    "%s failed after %d attempts (%s)",
                    name,
                    max_attempts,
                    type(exc).__name__,
                )
                return False
            logger.warning(
                "%s attempt %d/%d failed (%s); retrying in %.1fs",
                name,
                attempt,
                max_attempts,
                type(exc).__name__,
                delay,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, max_delay)
    return False


@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[type-arg]
    """Run startup / shutdown tasks around the application lifecycle."""
    logger.info("CodeSpec AI starting up …")
    app.state.neo4j_schema_ready = await _run_with_backoff(
        "Neo4j schema init", init_neo4j_schema
    )
    if app.state.neo4j_schema_ready:
        logger.info("Neo4j schema initialised ✓")
    app.state.vector_store_ready = await _run_with_backoff(
        "Qdrant collection init", lambda: get_vector_store().ensure_collection()
    )
    yield
    try:
        close_driver()
    except Exception as exc:
        logger.warning("Neo4j driver close failed (%s)", type(exc).__name__)
    try:
        await get_ollama_provider().aclose()
    except Exception as exc:
        logger.warning("Ollama HTTP client close failed (%s)", type(exc).__name__)
    logger.info("CodeSpec AI shutting down.")


app = FastAPI(
    title=settings.APP_NAME,
    description=(
        "Codebase intelligence with AST-derived Neo4j dependencies, Qdrant semantic "
        "retrieval, graph impact analysis, and source-grounded context."
    ),
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# ---------------------------------------------------------------------------
# CORS
# ---------------------------------------------------------------------------
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ALLOWED_ORIGINS,
    allow_credentials=settings.CORS_ALLOW_CREDENTIALS,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Routers
# ---------------------------------------------------------------------------
prefix = settings.API_V1_PREFIX  # "/api/v1"

app.include_router(repos.router,    prefix=prefix)
app.include_router(graph.router,    prefix=prefix)
app.include_router(impact.router,   prefix=prefix)
app.include_router(chat.router,     prefix=prefix)
app.include_router(diagrams.router, prefix=prefix)
app.include_router(retrieval.router, prefix=prefix)
app.include_router(rag.router, prefix=prefix)


# ---------------------------------------------------------------------------
# Global exception handler
# ---------------------------------------------------------------------------
@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Log unhandled errors server-side and return a generic 500 response."""
    logger.exception("Unhandled error for %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
    )


# ---------------------------------------------------------------------------
# Health checks
# ---------------------------------------------------------------------------
@app.get("/health", tags=["health"])
async def health() -> dict:
    """Lightweight liveness probe; makes no external network calls."""
    return {
        "status": "ok",
        "app": settings.APP_NAME,
        "version": "0.1.0",
    }


@app.get("/health/ready", tags=["health"])
async def health_ready() -> JSONResponse:
    """Readiness probe checking Neo4j, Qdrant, Redis, TEI, and Ollama."""
    status_code, payload = await check_readiness()
    return JSONResponse(status_code=status_code, content=payload)
