"""Regression tests for RedisContextCache versioning and repository invalidation."""

from __future__ import annotations

import fnmatch
from pathlib import Path
from unittest.mock import MagicMock

from app.core.indexing.service import RepositoryIndexingService
from app.core.repository_identity import repository_id
from app.core.retrieval.cache import RedisContextCache
from app.models.retrieval import HybridRetrievalResponse


class ScanFakeRedis:
    """In-memory Redis fake supporting SCAN and DELETE while forbidding KEYS."""

    def __init__(self, page_size: int = 2) -> None:
        self.data: dict[str, str] = {}
        self.page_size = page_size
        self.scan_calls: list[tuple[int, str, int]] = []
        self.delete_calls: list[tuple[str, ...]] = []
        self._scan_snapshot: list[str] = []

    def get(self, key: str):
        return self.data.get(key)

    def set(self, key: str, value: str, ex=None):
        self.data[key] = value
        return True

    def keys(self, *_args, **_kwargs):
        raise AssertionError("Blocking KEYS command must not be used for cache invalidation")

    def scan(self, cursor: int = 0, match: str | None = None, count: int = 100):
        self.scan_calls.append((cursor, match or "*", count))
        if cursor == 0:
            self._scan_snapshot = [
                k for k in sorted(self.data.keys()) if match is None or fnmatch.fnmatchcase(k, match)
            ]
        matched = self._scan_snapshot
        if cursor >= len(matched):
            return 0, []
        end = cursor + self.page_size
        batch = [k for k in matched[cursor:end] if k in self.data]
        next_cursor = end if end < len(matched) else 0
        return next_cursor, batch

    def delete(self, *keys: str) -> int:
        self.delete_calls.append(keys)
        removed = 0
        for key in keys:
            if key in self.data:
                del self.data[key]
                removed += 1
        return removed


def _empty_response(repo_id: str, query_id: str) -> HybridRetrievalResponse:
    return HybridRetrievalResponse(
        repository_id=repo_id,
        query_id=query_id,
        items=[],
        graph_evidence=[],
        truncated=False,
    )


def test_key_version_is_v14_and_old_entries_are_not_reused():
    redis = ScanFakeRedis()
    cache = RedisContextCache(enabled=True, client=redis)
    repo_id = repository_id("https://github.com/RajDalvi08/Truthlens.git")
    query = "Who directly and indirectly calls analyze_bias?"

    assert RedisContextCache.KEY_VERSION == "v14"
    v14_key = cache.generate_key(
        repo_id, query, top_k=6, graph_depth=2, max_context_chars=12000
    )
    assert ":v14:" in v14_key

    v12_key = v14_key.replace(":v14:", ":v12:")
    v11_key = v14_key.replace(":v14:", ":v11:")
    v10_key = v14_key.replace(":v14:", ":v10:")
    v9_key = v14_key.replace(":v14:", ":v9:")
    v8_key = v14_key.replace(":v14:", ":v8:")
    v7_key = v14_key.replace(":v14:", ":v7:")
    v2_key = v14_key.replace(":v14:", ":v2:")
    redis.data[v12_key] = _empty_response(repo_id, "stale-v12").model_dump_json()
    redis.data[v11_key] = _empty_response(repo_id, "stale-v11").model_dump_json()
    redis.data[v10_key] = _empty_response(repo_id, "stale-v10").model_dump_json()
    redis.data[v9_key] = _empty_response(repo_id, "stale-v9").model_dump_json()
    redis.data[v8_key] = _empty_response(repo_id, "stale-v8").model_dump_json()
    redis.data[v7_key] = _empty_response(repo_id, "stale-v7").model_dump_json()
    redis.data[v2_key] = _empty_response(repo_id, "stale-v2").model_dump_json()

    # Lookup for v14 key must miss rather than returning stale v12/v11/v10/v9/v8/v7/v2 data
    assert cache.get(v14_key, query=query) is None


def test_cache_keys_distinguish_repo_query_and_parameters():
    repo_a = repository_id("https://example.com/org/repo-a.git")
    repo_b = repository_id("https://example.com/org/repo-b.git")

    base = RedisContextCache.generate_key(
        repo_a, "Who calls foo?", top_k=6, graph_depth=2, max_context_chars=12000
    )
    assert base != RedisContextCache.generate_key(
        repo_b, "Who calls foo?", top_k=6, graph_depth=2, max_context_chars=12000
    )
    assert base != RedisContextCache.generate_key(
        repo_a, "Who calls bar?", top_k=6, graph_depth=2, max_context_chars=12000
    )
    assert base != RedisContextCache.generate_key(
        repo_a, "Who calls foo?", top_k=10, graph_depth=2, max_context_chars=12000
    )
    assert base != RedisContextCache.generate_key(
        repo_a, "Who calls foo?", top_k=6, graph_depth=1, max_context_chars=12000
    )
    assert base != RedisContextCache.generate_key(
        repo_a, "Who calls foo?", top_k=6, graph_depth=2, max_context_chars=10000
    )
    # Whitespace/case normalization stays deterministic
    assert base == RedisContextCache.generate_key(
        repo_a, "  who   calls  FOO?  ", top_k=6, graph_depth=2, max_context_chars=12000
    )


def test_invalidate_repository_uses_scan_and_isolates_repositories():
    redis = ScanFakeRedis(page_size=2)
    cache = RedisContextCache(enabled=True, client=redis)
    repo_a = "repo_abc"
    repo_a_prefix_collision = "repo_abcdef"
    repo_b = "repo_xyz"

    for idx in range(3):
        key = cache.generate_key(repo_a, f"query {idx}", 6, 2, 12000)
        cache.set(key, _empty_response(repo_a, f"a-{idx}"))
    other_collision_key = cache.generate_key(repo_a_prefix_collision, "query 0", 6, 2, 12000)
    other_repo_key = cache.generate_key(repo_b, "query 0", 6, 2, 12000)
    cache.set(other_collision_key, _empty_response(repo_a_prefix_collision, "collision"))
    cache.set(other_repo_key, _empty_response(repo_b, "b-0"))

    deleted = cache.invalidate_repository(repo_a)

    assert deleted == 3
    assert redis.scan_calls
    assert all(match == f"codespec:context:{repo_a}:*" for _, match, _ in redis.scan_calls)
    assert set(redis.data.keys()) == {other_collision_key, other_repo_key}


def test_indexing_invalidates_cache_only_on_complete_success(tmp_path: Path):
    src = tmp_path / "app.py"
    src.write_text("def run():\n    return 1\n", encoding="utf-8")
    repo_url = "https://example.com/org/cache-test.git"
    repo_id = repository_id(repo_url)

    redis = ScanFakeRedis()
    cache = RedisContextCache(enabled=True, client=redis)
    cached_key = cache.generate_key(repo_id, "Who calls run?", 6, 2, 12000)
    cache.set(cached_key, _empty_response(repo_id, "cached"))

    scanner = MagicMock()
    scanner.scan.return_value = [src]
    parser_registry = MagicMock()
    parser_registry.parse_file.return_value = object()
    chunker = MagicMock()
    chunker.chunk_source_file.return_value = []
    indexer = MagicMock()
    indexer.index_file.return_value = 1
    vector_store = MagicMock()

    service = RepositoryIndexingService(
        scanner=scanner,
        parser_registry=parser_registry,
        chunker=chunker,
        indexer=indexer,
        vector_store=vector_store,
        max_file_bytes=100_000,
        cache_invalidator=cache.invalidate_repository,
    )

    # 1. Partial/failed indexing must NOT invalidate cache
    indexer.index_file.side_effect = RuntimeError("transient embedding failure")
    partial_result = service.index_repository(tmp_path, repo_url)
    assert partial_result["status"] == "partial"
    assert cached_key in redis.data

    # 2. Successful complete indexing MUST invalidate cache for this repository
    indexer.index_file.side_effect = None
    indexer.index_file.return_value = 1
    complete_result = service.index_repository(tmp_path, repo_url)
    assert complete_result["status"] == "complete"
    assert cached_key not in redis.data


def test_indexing_succeeds_even_if_cache_invalidation_raises(tmp_path: Path):
    src = tmp_path / "app.py"
    src.write_text("def run():\n    return 1\n", encoding="utf-8")
    repo_url = "https://example.com/org/cache-err.git"

    scanner = MagicMock()
    scanner.scan.return_value = [src]
    parser_registry = MagicMock()
    parser_registry.parse_file.return_value = object()
    chunker = MagicMock()
    chunker.chunk_source_file.return_value = []
    indexer = MagicMock()
    indexer.index_file.return_value = 1
    vector_store = MagicMock()

    def failing_invalidator(_repo_id: str) -> None:
        raise RuntimeError("Redis down")

    service = RepositoryIndexingService(
        scanner=scanner,
        parser_registry=parser_registry,
        chunker=chunker,
        indexer=indexer,
        vector_store=vector_store,
        max_file_bytes=100_000,
        cache_invalidator=failing_invalidator,
    )

    result = service.index_repository(tmp_path, repo_url)
    assert result["status"] == "complete"
