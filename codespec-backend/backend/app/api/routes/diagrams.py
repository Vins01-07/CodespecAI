"""Architecture and Mermaid diagram routes backed by the Neo4j repository graph."""

from __future__ import annotations

import logging
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.deps import get_graph_builder
from app.core.diagrams.service import DiagramService, RepositoryNotFoundError
from app.core.graph.builder import GraphBuilder
from app.models.diagrams import ArchitectureResponse, DiagramType, MermaidResponse

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/diagrams", tags=["diagrams"])


def _decode(raw: str) -> str:
    return unquote(raw)


@router.get(
    "/{repo_url:path}/architecture",
    response_model=ArchitectureResponse,
    summary="Generate repository architecture diagram data",
)
async def get_architecture_diagram(
    repo_url: str,
    max_nodes: int = Query(200, ge=1, le=500, description="Maximum number of nodes"),
    max_edges: int = Query(400, ge=1, le=1000, description="Maximum number of edges"),
    builder: GraphBuilder = Depends(get_graph_builder),
) -> ArchitectureResponse:
    service = DiagramService(builder)
    try:
        return service.build_architecture(
            _decode(repo_url),
            max_nodes=max_nodes,
            max_edges=max_edges,
        )
    except RepositoryNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Repository not found",
        ) from exc
    except Exception as exc:
        logger.exception("Failed to build architecture diagram")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Graph database is temporarily unavailable",
        ) from exc


@router.get(
    "/{repo_url:path}/mermaid",
    response_model=MermaidResponse,
    summary="Export repository architecture as Mermaid diagram",
)
async def get_mermaid_diagram(
    repo_url: str,
    diagram_type: DiagramType = Query(
        "architecture",
        description="Diagram view: architecture, module_dependencies, or symbols",
    ),
    max_nodes: int = Query(80, ge=1, le=300, description="Maximum number of nodes"),
    max_edges: int = Query(120, ge=1, le=600, description="Maximum number of edges"),
    builder: GraphBuilder = Depends(get_graph_builder),
) -> MermaidResponse:
    service = DiagramService(builder)
    try:
        return service.build_mermaid(
            _decode(repo_url),
            diagram_type=diagram_type,
            max_nodes=max_nodes,
            max_edges=max_edges,
        )
    except RepositoryNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Repository not found",
        ) from exc
    except Exception as exc:
        logger.exception("Failed to build Mermaid diagram")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Graph database is temporarily unavailable",
        ) from exc
