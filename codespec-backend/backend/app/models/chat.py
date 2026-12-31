from typing import Literal

from pydantic import BaseModel, Field


class ChatAskRequest(BaseModel):
    repository_url: str = Field(..., min_length=1, max_length=2048)
    question: str = Field(..., min_length=1, max_length=4000)
    top_k: int = Field(default=6, ge=1, le=20)
    graph_depth: int = Field(default=1, ge=0, le=4)


class ChatSourceProvenance(BaseModel):
    origin: Literal["qdrant", "neo4j"]
    entity_id: str | None = None
    score: float | None = None
    rank: int | None = None


class ChatSource(BaseModel):
    file_path: str
    symbols: list[str] = Field(default_factory=list)
    start_line: int | None = None
    end_line: int | None = None
    origins: list[Literal["qdrant", "neo4j"]] = Field(default_factory=list)
    entity_id: str | None = None
    score: float | None = None
    rank: int | None = None
    provenance: list[ChatSourceProvenance] = Field(default_factory=list)


class ChatRetrievalSummary(BaseModel):
    qdrant_results: int
    neo4j_results: int


class ChatAskResponse(BaseModel):
    answer: str
    sources: list[ChatSource]
    retrieval: ChatRetrievalSummary
    model: str
    complete: bool | None = True
    completion_reason: str | None = None
    eval_count: int | None = None
