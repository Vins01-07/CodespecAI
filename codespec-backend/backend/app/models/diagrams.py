"""Response contracts for architecture and Mermaid diagram endpoints."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


DiagramType = Literal["architecture", "module_dependencies", "symbols"]


class ArchitectureNode(BaseModel):
    id: str
    label: str
    node_type: str
    file_path: str | None = None
    language: str | None = None
    line_start: int | None = None
    line_end: int | None = None


class ArchitectureEdge(BaseModel):
    id: str
    source: str
    target: str
    relationship: str


class ArchitectureSummary(BaseModel):
    files: int = Field(ge=0)
    classes: int = Field(ge=0)
    functions: int = Field(ge=0)
    modules: list[str] = Field(default_factory=list)
    edges: int = Field(ge=0)
    truncated: bool = False


class ArchitectureResponse(BaseModel):
    repository_id: str
    repo_url: str
    repo_name: str
    branch: str | None = None
    status: Literal["ok", "empty"]
    summary: ArchitectureSummary
    nodes: list[ArchitectureNode] = Field(default_factory=list)
    edges: list[ArchitectureEdge] = Field(default_factory=list)
    message: str | None = None


class MermaidResponse(BaseModel):
    repository_id: str
    repo_url: str
    diagram_type: DiagramType
    status: Literal["ok", "insufficient_data"]
    mermaid: str
    node_count: int = Field(ge=0)
    edge_count: int = Field(ge=0)
    truncated: bool = False
    message: str | None = None
