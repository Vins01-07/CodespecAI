"""Repository-grounded chat routes."""
from __future__ import annotations

import asyncio
import logging
import re
import time

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse

from app.api.deps import get_hybrid_retrieval_service, get_ollama_provider
from app.config import settings
from app.core.llm.ollama import (
    OllamaChatProvider,
    OllamaGenerationResult,
    OllamaModelUnavailable,
    OllamaResponseError,
    OllamaTimeout,
    OllamaUnavailable,
)
from app.core.llm.prompts import (
    EXECUTION_FLOW_EXPLANATION_SYSTEM_PROMPT,
    SEMANTIC_INDEXING_SYSTEM_PROMPT,
)
from app.core.retrieval.context import (
    build_rag_context_with_evidence,
    format_concise_execution_flow_fallback,
    format_execution_flow_report,
    format_no_calls_evidence_report,
    format_semantic_indexing_execution_report,
    format_verified_execution_flow_explanation,
    is_semantic_indexing_flow_only_query,
    semantic_indexing_flow_source_entity_ids,
    validate_execution_flow_explanation,
)
from app.core.retrieval.filtering import (
    _CALLERS_QUERY_RE,
    detect_execution_flow_scope,
    filter_semantic_indexing_noise_evidence,
    is_call_chain_query,
    is_implementation_detail_query,
)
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
    ChatSourceProvenance,
)

logger = logging.getLogger(__name__)
_SEMANTIC_INDEXING_NO_PATH_RESPONSE = (
    "**Evidence limitations**\n"
    "- No sufficiently connected, verified execution path could be established "
    "from the retrieved CALLS evidence."
)
router = APIRouter(prefix="/chat", tags=["chat"])

_DUPLICATE_REPORT_HEADING_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?\*{0,2}\s*(?:[AB]\.\s*)?(?:"
    r"EXACT\s+PATH\s+COUNTS|"
    r"HOP\s+1\b|"
    r"HOP\s+2\b|"
    r"HOP\s+3\+(?![0-9A-Za-z_])|"
    r"(?:VERIFIED\s+)?CALLS\s+PATHS\b|"
    r"RELEVANT\s+CALLS\s+EVIDENCE\b|"
    r"STAGE[- ]BY[- ]STAGE\s+CALLS\s+EVIDENCE\b|"
    r"VERIFIED\s+EXECUTION\s+(?:SEQUENCE|FLOW)\b|"
    r"PATH\s+CLASSIFICATION\b|"
    r"CORE\s+EXECUTION\b|"
    r"SUPPORTING\s+LIFECYCLE\b|"
    r"SETUP\s*/\s*INITIALIZATION\b|"
    r"CLEANUP\s*/\s*MAINTENANCE\b|"
    r"STAGE\s+COVERAGE\b|"
    r"DISCONNECTED\s+COMPONENT\s+COUNTS\b"
    r")",
    re.IGNORECASE,
)
_EXPLANATION_HEADING_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?\*{0,2}\s*(?:[CD]\.\s*)?(?:"
    r"EXECUTION\s+FLOW(?:\s+EXPLANATION)?|"
    r"OVERVIEW|"
    r"IMPLEMENTATION\s+(?:DETAILS|EVIDENCE)|"
    r"EVIDENCE\s+LIMITATIONS|"
    r"UNAVAILABLE\s+EVIDENCE"
    r")\b",
    re.IGNORECASE,
)
_DUPLICATE_REPORT_LINE_RE = re.compile(
    r"^(?:[-*•]\s*|\d+[.)]\s*)?[*_`]*\s*(?:"
    r"(?:Hop\s+(?:1|2|3\+)|Total|Core\s+execution|Supporting\s+lifecycle/observability|Setup/initialization|Cleanup/maintenance)\s*:\s*\d+\b|"
    r"None\s+found\s+in\s+retrieved\s+evidence\.?|"
    r"Exact\s+retrieved\s+CALLS\s+path\s+counts\b|"
    r"Showing\s+\d+\s+(?:separate\s+)?representative\s+(?:sample\s+)?path|"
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


def _consolidate_source_ranges(sources: list[ChatSource]) -> list[ChatSource]:
    """Merge overlapping or adjacent ranges for the same file and entity."""
    grouped: dict[tuple[str, str], list[tuple[int, int, int, ChatSource]]] = {}
    output: list[tuple[int, ChatSource]] = []

    def normalized_entity_id(entity_id: str) -> str:
        path, separator, symbol = entity_id.strip().partition("::")
        normalized_path = path.replace("\\", "/")
        return f"{normalized_path}::{symbol.strip()}" if separator else normalized_path

    for index, source in enumerate(sources):
        source_id = source.entity_id or (
            f"{source.file_path}::{source.symbols[0]}" if source.symbols else ""
        )
        identity = normalized_entity_id(source_id) if source_id else ""
        start = source.start_line
        end = source.end_line
        if not identity or start is None or end is None or start < 1 or end < start:
            output.append((index, source))
            continue

        file_path = source.file_path.strip().replace("\\", "/")
        grouped.setdefault((file_path, identity), []).append((index, start, end, source))

    def merge_cluster(cluster: list[tuple[int, int, int, ChatSource]]) -> ChatSource:
        ordered = [
            source
            for _, _, _, source in sorted(cluster, key=lambda entry: entry[0])
        ]
        first = ordered[0]
        origins: list[str] = []
        provenance: list[ChatSourceProvenance] = []
        symbols: list[str] = []
        for source in ordered:
            for origin in source.origins:
                if origin not in origins:
                    origins.append(origin)
            for item in source.provenance:
                if item not in provenance:
                    provenance.append(item)
            for symbol in source.symbols:
                if symbol not in symbols:
                    symbols.append(symbol)

        return first.model_copy(
            update={
                "symbols": symbols,
                "start_line": min(start for _, start, _, _ in cluster),
                "end_line": max(end for _, _, end, _ in cluster),
                "origins": origins,
                "entity_id": next(
                    (source.entity_id for source in ordered if source.entity_id), None
                ),
                "score": next(
                    (source.score for source in ordered if source.score is not None),
                    None,
                ),
                "rank": next(
                    (source.rank for source in ordered if source.rank is not None),
                    None,
                ),
                "provenance": provenance,
            }
        )

    for entries in grouped.values():
        entries.sort(key=lambda entry: (entry[1], entry[2], entry[0]))
        cluster: list[tuple[int, int, int, ChatSource]] = []
        cluster_end = 0
        for entry in entries:
            index, start, end, _ = entry
            if cluster and start > cluster_end + 1:
                output.append((min(item[0] for item in cluster), merge_cluster(cluster)))
                cluster = []
            if not cluster:
                cluster_end = end
            else:
                cluster_end = max(cluster_end, end)
            cluster.append(entry)
        if cluster:
            output.append((min(item[0] for item in cluster), merge_cluster(cluster)))

    output.sort(key=lambda entry: entry[0])
    return [source for _, source in output]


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
    execution_scope = detect_execution_flow_scope(body.question)
    effective_graph_evidence = (
        filter_semantic_indexing_noise_evidence(retrieval.graph_evidence, body.question)
        if execution_scope == "semantic_indexing"
        else retrieval.graph_evidence
    )
    if effective_graph_evidence is not retrieval.graph_evidence:
        retrieval = retrieval.model_copy(update={"graph_evidence": effective_graph_evidence})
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
    use_semantic_impl_report = (
        execution_scope == "semantic_indexing"
        and is_implementation_detail_query(body.question)
    )
    use_semantic_indexing_flow_only = is_semantic_indexing_flow_only_query(
        body.question
    )
    use_semantic_edge_first_report = (
        use_semantic_impl_report or use_semantic_indexing_flow_only
    )
    if use_semantic_edge_first_report:
        execution_flow_report = format_semantic_indexing_execution_report(
            body.question,
            retrieval.graph_evidence,
            built_context.items,
            truncated=graph_evidence_truncated,
            source_truncated=source_chunks_truncated,
            include_implementation_details=use_semantic_impl_report,
        )
    else:
        execution_flow_report = format_execution_flow_report(
            body.question,
            retrieval.graph_evidence,
            truncated=graph_evidence_truncated,
            include_classification=False,
        )
        if (
            not execution_flow_report
            and is_call_chain_query(body.question)
            and built_context.items
        ):
            execution_flow_report = format_no_calls_evidence_report(
                body.question,
                built_context.items,
            )
    generation = None
    if use_semantic_edge_first_report:
        answer = execution_flow_report or _SEMANTIC_INDEXING_NO_PATH_RESPONSE
    elif not built_context.items and not built_context.graph_evidence and not execution_flow_report:
        answer = (
            "Information is insufficient: no relevant source or graph evidence "
            "was available within the context limit for this repository and question."
        )
    else:
        if use_semantic_impl_report and execution_flow_report:
            llm_system_prompt = SEMANTIC_INDEXING_SYSTEM_PROMPT
        elif execution_flow_report:
            llm_system_prompt = EXECUTION_FLOW_EXPLANATION_SYSTEM_PROMPT
        else:
            llm_system_prompt = settings.OLLAMA_SYSTEM_PROMPT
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
            if use_semantic_impl_report:
                llm_prompt = (
                    f"{built_context.text}\n\n"
                    "Instruction: Produce ONLY a concise edge-first answer grounded strictly in the retrieved evidence.\n"
                    "Use ASCII ` - ` or `: ` separators only (never em-dash characters).\n"
                    "Use this exact structure:\n\n"
                    "**Verified execution path**\n"
                    "1. `caller` -> `callee` - connected outgoing CALLS edges only; stop at the first branch point.\n\n"
                    "**Other verified outgoing calls (execution order not established)**\n"
                    "- List each verified caller -> callee edge once as a separate bullet; do not imply order between edges from the same caller.\n"
                    "- Keep task and orchestrator branches outside the numbered path unless each transition is verified. Do not imply `chunk_source_file` calls `index_file`.\n"
                    "- Keep `index_file` -> `EmbeddingProvider::embed_texts` and `index_file` -> `QdrantVectorStore::upsert` as separate edges.\n\n"
                    "**Implementation details**\n"
                    "- One concise bullet per distinct retrieved Qdrant snippet (never repeat a function or `/embed` explanation).\n"
                    "- Label a snippet as snippet-only when no retrieved CALLS edge targets it; a separate TEI edge does not verify protocol dispatch.\n\n"
                    "**Evidence limitations**\n"
                    "- Explicitly state when CALLS does not verify the protocol-to-concrete TEI transition, even if a separate concrete implementation edge is present.\n"
                    "- Include only important missing or incomplete evidence (missing transitions, truncated snippets, or truncated graph evidence).\n"
                    "- Omit this section if there are no meaningful limitations.\n\n"
                    "Do NOT output A/B/C/D sections, `EXACT PATH COUNTS`, hop counts (`Hop 1`, `Hop 2`, `Hop 3+`), "
                    "representative path samples, repeated explanations, or generic intro/outro paragraphs."
                    f"{truncation_note}"
                )
            else:
                llm_prompt = (
                    f"{built_context.text}\n\n"
                    "Instruction: The authoritative CALLS execution-flow report (exact path counts "
                    "and hop-grouped caller -> callee paths) is already rendered deterministically "
                    "once by the backend. Do NOT repeat the path list, hop headings, graph counts, "
                    "or information already present in the deterministic report. "
                    "Keep the explanation concise (approximately 100–150 words using at most 5 concise bullet points when summarizing execution flow) using only:\n"
                    "1. **Overview**: brief summary grounded strictly in retrieved evidence.\n"
                    "2. **Implementation details**: explain HOW the retrieved source snippets work "
                    "(do not merely list symbol names — describe concrete behavior visible in each "
                    "snippet such as provider selection, HTTP `/embed` request/response normalization, "
                    "chunk metadata/IDs, batch embedding, `PointStruct`/payload construction, and "
                    "collection setup/upsert). Clearly keep source snippets distinct from Neo4j CALLS "
                    "relationships; a source snippet proves what code does, not a caller relationship.\n"
                    "3. **Evidence limitations**: explicitly list any missing graph or source evidence "
                    "(never use placeholders like 'unretrieved deeper logic').\n"
                    "Never reverse caller/callee direction, never infer sequential execution order "
                    "from unordered paths, preserve exact file paths and function names, do not invent "
                    "missing stages or unretrieved function calls. Do not claim that a JSX event handler "
                    "is bound to or invokes a function unless the retrieved source snippet shows that "
                    "specific event attribute and handler expression. A CALLS edge alone does not "
                    "establish a JSX binding. Avoid unsupported descriptions "
                    f"of internal function behavior.{truncation_note}"
                )
        generation_started = time.perf_counter()
        try:
            generation = await ollama.generate_result(
                llm_system_prompt,
                llm_prompt,
            )
            generation_duration_ms = round(
                (time.perf_counter() - generation_started) * 1000
            )
            logger.info(
                "Ollama generation completed system_chars=%d context_chars=%d "
                "prompt_chars=%d source_items=%d graph_evidence=%d eval_count=%s "
                "prompt_eval_count=%s duration_ms=%d timeout_reason=none "
                "retry_reason=not_applicable",
                len(llm_system_prompt),
                len(built_context.text),
                len(llm_prompt),
                len(built_context.items),
                len(built_context.graph_evidence),
                generation.eval_count,
                generation.prompt_eval_count,
                generation_duration_ms,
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
                    if execution_scope == "semantic_indexing":
                        explanation = format_concise_execution_flow_fallback(
                            body.question,
                            retrieval.graph_evidence,
                            built_context.items,
                            truncated=graph_evidence_truncated,
                            source_truncated=source_chunks_truncated,
                        )
                    else:
                        explanation = format_verified_execution_flow_explanation(
                            body.question,
                            retrieval.graph_evidence,
                            truncated=graph_evidence_truncated,
                        )
            else:
                answer = generation.answer
                explanation = ""
            if generation.complete is False and execution_flow_report:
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
            if execution_flow_report:
                structure_lines: list[str] = []
                if any(
                    getattr(item, "parent_function", None) is not None
                    or getattr(item, "entity_start_line", None) is not None
                    for item in built_context.items
                ) and "**STRUCTURE AND OWNERSHIP**" not in execution_flow_report:
                    seen_struct_ids: set[str] = set()
                    for item in built_context.items:
                        eid = item.entity_id or f"{item.file_path}::{item.entity_name}"
                        if eid in seen_struct_ids:
                            continue
                        seen_struct_ids.add(eid)
                        full_start = getattr(item, "entity_start_line", None)
                        full_end = getattr(item, "entity_end_line", None)
                        parent_fn = getattr(item, "parent_function", None)
                        owner = f", parent_function: `{parent_fn}`" if parent_fn else ""
                        if (
                            full_start is not None
                            and full_end is not None
                            and (full_start < item.start_line or full_end > item.end_line)
                        ):
                            range_desc = (
                                f"retrieved chunk lines {item.start_line}-{item.end_line} "
                                f"of full entity lines {full_start}-{full_end}"
                            )
                        else:
                            range_desc = f"lines {item.start_line}-{item.end_line}"
                        structure_lines.append(f"- `{eid}` ({range_desc}{owner})")
                report_block = (
                    "**STRUCTURE AND OWNERSHIP**\n"
                    + "\n".join(structure_lines)
                    + "\n\n"
                    + execution_flow_report
                    if structure_lines
                    else execution_flow_report
                )
                answer = (
                    f"{report_block}\n\n"
                    f"**EXECUTION FLOW EXPLANATION**\n{explanation}"
                    if explanation
                    else report_block
                )
        except OllamaModelUnavailable as exc:
            logger.warning(
                "Ollama generation failed system_chars=%d context_chars=%d "
                "prompt_chars=%d duration_ms=%d timeout_reason=none "
                "retry_reason=not_configured failure_reason=model_unavailable",
                len(llm_system_prompt),
                len(built_context.text),
                len(llm_prompt),
                round((time.perf_counter() - generation_started) * 1000),
            )
            logger.exception("Configured Ollama model is unavailable")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Configured LLM model is unavailable",
            ) from exc
        except OllamaTimeout as exc:
            timeout_reason = exc.reason or type(exc.__cause__ or exc).__name__
            logger.warning(
                "Ollama generation timed out system_chars=%d context_chars=%d "
                "prompt_chars=%d source_items=%d graph_evidence=%d eval_count=unavailable "
                "duration_ms=%d timeout_reason=%s retry_reason=not_configured",
                len(llm_system_prompt),
                len(built_context.text),
                len(llm_prompt),
                len(built_context.items),
                len(built_context.graph_evidence),
                round((time.perf_counter() - generation_started) * 1000),
                timeout_reason,
            )
            logger.exception("Ollama generation timed out")
            if execution_flow_report:
                generation = OllamaGenerationResult(
                    answer="",
                    complete=False,
                    completion_reason="timeout",
                )
                answer = (
                    f"{execution_flow_report}\n\n"
                    "**EXECUTION FLOW EXPLANATION**\n"
                    "LLM explanation unavailable because generation timed out; "
                    "the deterministic CALLS report is provided."
                )
            else:
                raise HTTPException(
                    status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                    detail="LLM generation timed out",
                ) from exc
        except (OllamaUnavailable, OllamaResponseError) as exc:
            logger.warning(
                "Ollama generation failed system_chars=%d context_chars=%d "
                "prompt_chars=%d duration_ms=%d timeout_reason=none "
                "retry_reason=not_configured failure_reason=%s",
                len(llm_system_prompt),
                len(built_context.text),
                len(llm_prompt),
                round((time.perf_counter() - generation_started) * 1000),
                type(exc).__name__,
            )
            logger.exception("Ollama service error")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="LLM service is temporarily unavailable",
            ) from exc

    sources_by_location: dict[tuple[str, int, int, str], ChatSource] = {}

    def normalized_entity_id(entity_id: str | None) -> str:
        if not entity_id:
            return ""
        path, separator, symbol = entity_id.strip().partition("::")
        normalized_path = path.replace("\\", "/")
        return f"{normalized_path}::{symbol.strip()}" if separator else normalized_path

    flow_source_entity_ids = (
        {
            normalized_entity_id(entity_id)
            for entity_id in semantic_indexing_flow_source_entity_ids(
                body.question, retrieval.graph_evidence
            )
        }
        if use_semantic_indexing_flow_only
        else None
    )

    def should_include_source(
        entity_id: str | None,
        file_path: str,
        symbol: str | None,
    ) -> bool:
        if flow_source_entity_ids is None:
            return True
        source_id = entity_id or (
            f"{file_path}::{symbol}" if symbol else ""
        )
        return normalized_entity_id(source_id) in flow_source_entity_ids

    def add_source(
        file_path: str,
        symbols: list[str],
        start_line: int | None,
        end_line: int | None,
        *,
        origin: str,
        entity_id: str | None = None,
        score: float | None = None,
        rank: int | None = None,
    ) -> None:
        normalized_path = file_path.replace("\\", "/")
        identity = normalized_entity_id(entity_id)
        if not identity and symbols:
            identity = f"{normalized_path}::{symbols[0]}"
        key = (
            normalized_path,
            start_line or 0,
            end_line or start_line or 0,
            identity,
        )
        provenance = ChatSourceProvenance(
            origin=origin,
            entity_id=entity_id,
            score=score,
            rank=rank,
        )
        existing = sources_by_location.get(key)
        if existing:
            merged_symbols = list(dict.fromkeys(existing.symbols + symbols))
            merged_origins = list(dict.fromkeys([*existing.origins, origin]))
            merged_provenance = list(existing.provenance)
            if provenance not in merged_provenance:
                merged_provenance.append(provenance)
            sources_by_location[key] = existing.model_copy(
                update={
                    "symbols": merged_symbols,
                    "origins": merged_origins,
                    "entity_id": existing.entity_id or entity_id,
                    "score": existing.score if existing.score is not None else score,
                    "rank": existing.rank if existing.rank is not None else rank,
                    "provenance": merged_provenance,
                }
            )
        else:
            sources_by_location[key] = ChatSource(
                file_path=file_path,
                symbols=list(dict.fromkeys(symbols)),
                start_line=start_line,
                end_line=end_line,
                origins=[origin],
                entity_id=entity_id,
                score=score,
                rank=rank,
                provenance=[provenance],
            )

    for item in built_context.items:
        if not should_include_source(
            item.entity_id or None,
            item.file_path,
            item.entity_name,
        ):
            continue
        add_source(
            item.file_path,
            [item.entity_name] if item.entity_name else [],
            item.start_line,
            item.end_line,
            origin="qdrant",
            entity_id=item.entity_id or None,
            score=item.semantic_score,
            rank=item.fusion_rank,
        )
    for evidence in built_context.graph_evidence:
        if evidence.file_path:
            if not should_include_source(
                evidence.entity_id or None,
                evidence.file_path,
                evidence.entity_name,
            ):
                continue
            add_source(
                evidence.file_path,
                [evidence.entity_name] if evidence.entity_name else [],
                evidence.line_start,
                evidence.line_end,
                origin="neo4j",
                entity_id=evidence.entity_id or None,
                score=None,
                rank=evidence.rank,
            )

    for evidence in built_context.graph_evidence:
        for entity_id in evidence.path.entity_ids:
            if not entity_id or not entity_id.strip():
                continue
            raw_path, sep, raw_symbol = entity_id.partition("::")
            norm_path = raw_path.strip().replace("\\", "/")
            if not norm_path:
                continue
            symbol = raw_symbol.strip() if sep else ""
            graph_entity_id = entity_id.strip()
            if flow_source_entity_ids is not None and (
                normalized_entity_id(graph_entity_id) not in flow_source_entity_ids
            ):
                continue
            graph_identity = normalized_entity_id(graph_entity_id)
            matching_keys = [
                key
                for key, source in sources_by_location.items()
                if normalized_entity_id(source.entity_id) == graph_identity
            ]
            provenance = ChatSourceProvenance(
                origin="neo4j",
                entity_id=graph_entity_id,
                score=None,
                rank=evidence.rank,
            )
            if matching_keys:
                for key in matching_keys:
                    existing = sources_by_location[key]
                    merged_origins = list(dict.fromkeys([*existing.origins, "neo4j"]))
                    merged_provenance = list(existing.provenance)
                    if provenance not in merged_provenance:
                        merged_provenance.append(provenance)
                    sources_by_location[key] = existing.model_copy(
                        update={
                            "symbols": list(dict.fromkeys(existing.symbols + ([symbol] if symbol else []))),
                            "origins": merged_origins,
                            "rank": existing.rank if existing.rank is not None else evidence.rank,
                            "provenance": merged_provenance,
                        }
                    )
                continue
            add_source(
                norm_path,
                [symbol] if symbol else [],
                None,
                None,
                origin="neo4j",
                entity_id=graph_entity_id or None,
                score=None,
                rank=evidence.rank,
            )

    return ChatAskResponse(
        answer=answer,
        sources=_consolidate_source_ranges(list(sources_by_location.values())),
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
