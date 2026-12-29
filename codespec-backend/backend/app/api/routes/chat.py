"""Repository-grounded chat routes."""
from __future__ import annotations

import asyncio
import logging
import re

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
from app.core.llm.prompts import EXECUTION_FLOW_EXPLANATION_SYSTEM_PROMPT
from app.core.retrieval.context import (
    build_rag_context_with_evidence,
    format_execution_flow_report,
    format_verified_execution_flow_explanation,
    validate_execution_flow_explanation,
)
from app.core.retrieval.filtering import _CALLERS_QUERY_RE, is_call_chain_query
from app.core.retrieval.service import (
    CALL_CHAIN_MAX_GRAPH_EVIDENCE,
    HybridRetrievalService,
    RetrievalUnavailable,
)
from app.models.chat import (
    ChatAskRequest,
    ChatAskResponse,
    ChatRetrievalSummary,
    ChatSource,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/chat", tags=["chat"])

_DUPLICATE_REPORT_HEADING_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?\*{0,2}\s*(?:"
    r"EXACT\s+PATH\s+COUNTS|"
    r"HOP\s+1\b|"
    r"HOP\s+2\b|"
    r"HOP\s+3\+(?![0-9A-Za-z_])|"
    r"(?:VERIFIED\s+)?CALLS\s+PATHS\b|"
    r"DISCONNECTED\s+COMPONENT\s+COUNTS\b"
    r")",
    re.IGNORECASE,
)
_EXPLANATION_HEADING_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?\*{0,2}\s*EXECUTION\s+FLOW(?:\s+EXPLANATION)?\b",
    re.IGNORECASE,
)
_DUPLICATE_REPORT_LINE_RE = re.compile(
    r"^(?:[-*•]\s*|\d+[.)]\s*)?[*_`]*\s*(?:"
    r"(?:Hop\s+(?:1|2|3\+)|Total)\s*:\s*\d+\b|"
    r"None\s+found\s+in\s+retrieved\s+evidence\.?|"
    r"Exact\s+retrieved\s+CALLS\s+path\s+counts\b|"
    r"Disconnected\s+component\s+counts\s*:|"
    r"Separately\s+verified\b|"
    r"\[?Graph\s+evidence\s+truncated\b|"
    r"Evidence\s+was\s+truncated\b"
    r")",
    re.IGNORECASE,
)
_PATH_TOKEN = r"[A-Za-z0-9_./\\:-]+::[A-Za-z0-9_.:-]+"
_PATH_LISTING_LINE_RE = re.compile(
    rf"^(?:[-*•]\s*|\d+[.)]\s*)?`?\s*{_PATH_TOKEN}(?:\s*->\s*{_PATH_TOKEN})+\s*`?\.?$",
)


def _strip_duplicate_execution_flow_sections(text: str) -> str:
    """Remove duplicate deterministic count/hop sections if the LLM echoes them."""
    lines = text.splitlines()
    kept: list[str] = []
    skipping = False
    for line in lines:
        stripped = line.strip()
        if _DUPLICATE_REPORT_HEADING_RE.match(line):
            skipping = True
            continue
        if _EXPLANATION_HEADING_RE.match(line):
            skipping = False
            continue
        if skipping:
            if (
                not stripped
                or _DUPLICATE_REPORT_LINE_RE.match(stripped)
                or _PATH_LISTING_LINE_RE.match(stripped)
                or (
                    stripped.startswith(("-", "*", "•"))
                    and "->" in stripped
                )
            ):
                continue
            skipping = False
        if _DUPLICATE_REPORT_LINE_RE.match(stripped) or _PATH_LISTING_LINE_RE.match(stripped):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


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

    is_forward_execution_flow = (
        is_call_chain_query(body.question) and not _CALLERS_QUERY_RE.search(body.question)
    )
    built_context = build_rag_context_with_evidence(
        retrieval,
        body.question,
        settings.AI_MAX_CONTEXT_CHARS,
        compact_execution_flow=is_forward_execution_flow,
    )
    max_graph_cap = getattr(
        retrieval_service,
        "call_chain_max_graph_evidence",
        CALL_CHAIN_MAX_GRAPH_EVIDENCE,
    )
    graph_evidence_truncated = (
        (is_forward_execution_flow and len(retrieval.graph_evidence) >= max_graph_cap)
        or "omitted to fit the context limit" in built_context.text
        or "CALLS graph summary truncated" in built_context.text
        or "[Graph evidence truncated" in built_context.text
    )
    source_chunks_truncated = (
        bool(getattr(retrieval, "truncated", False))
        or "[Snippet truncated" in built_context.text
        or "[Retrieved snippet truncated]" in built_context.text
    )
    execution_flow_report = format_execution_flow_report(
        body.question,
        retrieval.graph_evidence,
        truncated=graph_evidence_truncated,
    )
    generation = None
    if not built_context.items and not built_context.graph_evidence and not execution_flow_report:
        answer = (
            "Information is insufficient: no relevant source or graph evidence "
            "was available within the context limit for this repository and question."
        )
    else:
        llm_system_prompt = (
            EXECUTION_FLOW_EXPLANATION_SYSTEM_PROMPT
            if execution_flow_report
            else settings.OLLAMA_SYSTEM_PROMPT
        )
        llm_prompt = built_context.text
        if execution_flow_report:
            truncation_notes: list[str] = []
            if graph_evidence_truncated:
                truncation_notes.append(
                    "Graph evidence is truncated, so explicitly state that this execution flow is partial."
                )
            elif source_chunks_truncated:
                truncation_notes.append(
                    "Some source snippets were omitted or truncated, so do not describe unretrieved function bodies."
                )
            truncation_note = (" " + " ".join(truncation_notes)) if truncation_notes else ""
            llm_prompt = (
                f"{built_context.text}\n\n"
                "Instruction: The exact CALLS path counts and full hop-grouped path listing "
                "are already rendered deterministically by the backend. Do NOT repeat the "
                "path list, hop headings, counts, or information already present in the "
                "deterministic report. Provide only a concise execution-flow explanation "
                "of approximately 100–150 words using at most 5 concise bullet points, "
                "grounded strictly in the retrieved CALLS paths and source snippets. "
                "Never reverse caller/callee direction, never infer sequential execution "
                "order from unordered paths, distinguish direct (hop 1) from second-level "
                "(hop 2) calls, preserve exact file paths and function names, do not invent "
                "missing stages, and avoid unsupported descriptions of internal function "
                f"behavior.{truncation_note}"
            )
        try:
            generation = await ollama.generate_result(
                llm_system_prompt,
                llm_prompt,
            )
            if execution_flow_report:
                explanation = _strip_duplicate_execution_flow_sections(generation.answer)
                is_valid, violations = validate_execution_flow_explanation(
                    explanation,
                    retrieval.graph_evidence,
                    built_context.items,
                )
                if not is_valid:
                    logger.warning(
                        "Replacing ungrounded LLM execution-flow explanation (violations=%s)",
                        violations,
                    )
                    explanation = format_verified_execution_flow_explanation(
                        body.question,
                        retrieval.graph_evidence,
                        truncated=graph_evidence_truncated,
                    )
                if generation.complete is False:
                    reason_label = generation.completion_reason or "incomplete"
                    count_suffix = (
                        f", eval_count={generation.eval_count}"
                        if generation.eval_count is not None
                        else ""
                    )
                    truncation_banner = (
                        f"_Note: The generated explanation was truncated before completion "
                        f"(reason: {reason_label}{count_suffix})._"
                    )
                    explanation = (
                        f"{explanation}\n\n{truncation_banner}"
                        if explanation
                        else truncation_banner
                    )
                answer = (
                    f"{execution_flow_report}\n\n"
                    f"**EXECUTION FLOW EXPLANATION**\n{explanation}"
                    if explanation
                    else execution_flow_report
                )
            else:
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
