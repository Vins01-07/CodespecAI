"""Per-file embedding and Qdrant reconciliation coordinator."""

from __future__ import annotations

from app.core.chunking.models import CodeChunk
from app.core.embeddings.service import EmbeddingProvider
from app.core.vectors.store import QdrantVectorStore


def format_chunk_for_embedding(chunk: CodeChunk) -> str:
    """Build embedding text with file path, language, and symbol context.

    Preserves ``chunk.text``, ``content_hash``, and line numbers unchanged.
    """
    parts = [f"File: {chunk.file_path}"]
    if chunk.language:
        parts.append(f"Language: {chunk.language}")
    if chunk.entity_name and chunk.entity_type and chunk.entity_type != "file":
        parts.append(f"{chunk.entity_type.capitalize()}: {chunk.entity_name}")
    header = " | ".join(parts)
    return f"{header}\n{chunk.text}"


class SemanticIndexer:
    def __init__(
        self,
        embedding_provider: EmbeddingProvider,
        vector_store: QdrantVectorStore,
        batch_size: int = 16,
    ) -> None:
        if batch_size < 1:
            raise ValueError("Index batch size must be positive")
        self.embedding_provider = embedding_provider
        self.vector_store = vector_store
        self.batch_size = batch_size

    def index_file(
        self,
        repository_key: str,
        file_path: str,
        file_revision: str,
        chunks: list[CodeChunk],
    ) -> int:
        for chunk in chunks:
            if (
                chunk.repository_id != repository_key
                or chunk.file_path != file_path
                or chunk.file_revision != file_revision
            ):
                raise ValueError("Chunks must match the repository, file, and revision")

        if chunks and self.vector_store.has_file_revision_chunks(
            repository_key, file_path, chunks
        ):
            self.vector_store.delete_stale_file_revision(
                repository_key, file_path, file_revision
            )
            return len(chunks)

        vectors: list[list[float]] = []
        for batch_start in range(0, len(chunks), self.batch_size):
            batch = chunks[batch_start : batch_start + self.batch_size]
            vectors.extend(
                self.embedding_provider.embed_texts(
                    [format_chunk_for_embedding(chunk) for chunk in batch]
                )
            )

        if chunks:
            self.vector_store.upsert(chunks, vectors)
            self.vector_store.delete_stale_file_revision(
                repository_key, file_path, file_revision
            )
        else:
            self.vector_store.delete_file(repository_key, file_path)
        return len(chunks)