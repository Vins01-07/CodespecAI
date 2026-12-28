"""Repository-grounded chat routes."""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse

from app.api.deps import get_hybrid_retrieval_service, get_ollama_provider
from app.config import settings
from app.core.llm.ollama import (
    OllamaChatProvider,
    OllamaModelUnavailable,
    OllamaResponseError,
    OllamaTimeout,
    OllamaUnavailable,
)
from app.core.retrieval.context import build_rag_context_with_evidence
from app.core.retrieval.service import HybridRetrievalService, RetrievalUnavailable
from app.models.chat import (
    ChatAskRequest,
    ChatAskResponse,
    ChatRetrievalSummary,
    ChatSource,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/chat", tags=["chat"])


@router.post(
    "/ask",
    response_model=ChatAskResponse,
    summary="Ask a repository-grounded question",
)
async def ask(
    body: ChatAskRequest,
    retrieval_service: HybridRetrievalService = Depends(get_hybrid_retrieval_service),
    ollama: OllamaChatProvider = Depends(get_ollama_provider),
) -> ChatAskResponse:
    try:
        retrieval = await asyncio.to_thread(
            retrieval_service.search,
            body.repository_url,
            body.question,
            body.top_k,
            body.graph_depth,
            settings.AI_MAX_CONTEXT_CHARS,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RetrievalUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Repository retrieval is temporarily unavailable",
        ) from exc

    built_context = build_rag_context_with_evidence(
        retrieval,
        body.question,
        settings.AI_MAX_CONTEXT_CHARS,
    )
    generation = None
    if not built_context.items and not built_context.graph_evidence:
        answer = (
            "Information is insufficient: no relevant source or graph evidence "
            "was available within the context limit for this repository and question."
        )
    else:
        try:
            generation = await ollama.generate_result(
                settings.OLLAMA_SYSTEM_PROMPT,
                built_context.text,
            )
            answer = generation.answer
        except OllamaModelUnavailable as exc:
            logger.exception("Configured Ollama model is unavailable")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Configured LLM model is unavailable",
            ) from exc
        except OllamaTimeout as exc:
            logger.exception("Ollama generation timed out")
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="LLM generation timed out",
            ) from exc
        except (OllamaUnavailable, OllamaResponseError) as exc:
            logger.exception("Ollama service error")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="LLM service is temporarily unavailable",
            ) from exc

    sources_by_location: dict[tuple[str, int, int], ChatSource] = {}

    def add_source(
        file_path: str,
        symbols: list[str],
        start_line: int | None,
        end_line: int | None,
    ) -> None:
        key = (file_path, start_line or 0, end_line or start_line or 0)
        existing = sources_by_location.get(key)
        if existing:
            merged_symbols = list(dict.fromkeys(existing.symbols + symbols))
            sources_by_location[key] = existing.model_copy(
                update={"symbols": merged_symbols}
            )
        else:
            sources_by_location[key] = ChatSource(
                file_path=file_path,
                symbols=list(dict.fromkeys(symbols)),
                start_line=start_line,
                end_line=end_line,
            )

    for item in built_context.items:
        add_source(
            item.file_path,
            [item.entity_name] if item.entity_name else [],
            item.start_line,
            item.end_line,
        )
    for evidence in built_context.graph_evidence:
        if evidence.file_path:
            add_source(
                evidence.file_path,
                [evidence.entity_name] if evidence.entity_name else [],
                evidence.line_start,
                evidence.line_end,
            )

    existing_files = {
        src.file_path.replace("\\", "/") for src in sources_by_location.values()
    }
    for evidence in built_context.graph_evidence:
        for entity_id in evidence.path.entity_ids:
            if not entity_id or not entity_id.strip():
                continue
            raw_path, sep, raw_symbol = entity_id.partition("::")
            norm_path = raw_path.strip().replace("\\", "/")
            if not norm_path:
                continue
            symbol = raw_symbol.strip() if sep else ""
            if norm_path in existing_files:
                # Only merge symbols into path-only entries (no line range) to avoid misattributing lines.
                path_only_key = (norm_path, 0, 0)
                if symbol and path_only_key in sources_by_location:
                    existing = sources_by_location[path_only_key]
                    merged_symbols = list(dict.fromkeys(existing.symbols + [symbol]))
                    sources_by_location[path_only_key] = existing.model_copy(
                        update={"symbols": merged_symbols}
                    )
                continue
            add_source(
                norm_path,
                [symbol] if symbol else [],
                None,
                None,
            )
            existing_files.add(norm_path)

    return ChatAskResponse(
        answer=answer,
        sources=list(sources_by_location.values()),
        retrieval=ChatRetrievalSummary(
            qdrant_results=len(retrieval.items),
            neo4j_results=len(retrieval.graph_evidence),
        ),
        model=settings.OLLAMA_MODEL,
        complete=generation.complete if generation else True,
        completion_reason=generation.completion_reason if generation else None,
        eval_count=generation.eval_count if generation else None,
    )


@router.post(
    "/sync-docs",
    summary="[Module 3] Trigger documentation sync for a repository",
)
async def sync_docs(repo_url: str) -> JSONResponse:
    return JSONResponse(
        status_code=501,
        content={
            "status": "not_implemented",
            "module": "Module 3 — Active Documentation Sync",
        },
    )
