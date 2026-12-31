from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_hybrid_retrieval_service, get_ollama_provider
from app.api.routes.chat import router as chat_router
from app.core.llm.ollama import OllamaGenerationResult
from app.core.repository_identity import repository_id
from app.core.retrieval.cache import RedisContextCache
from app.core.retrieval.filtering import (
    filter_graph_evidence,
    is_readme_path,
    readme_exclusion_requested,
)
from app.core.retrieval.service import HybridRetrievalService
from app.core.vectors.store import VectorHit
from app.models.retrieval import (
    ContextItem,
    GraphEvidence,
    HybridRetrievalResponse,
    RetrievalGraphPath,
)


def graph_item(entity_id, file_path, name, rank=1):
    return GraphEvidence(
        entity_id=entity_id,
        entity_kind="Function",
        entity_name=name,
        file_path=file_path,
        line_start=1,
        line_end=2,
        rank=rank,
        path=RetrievalGraphPath(
            entity_ids=["src/seed.py::seed", entity_id],
            relationships=["CALLS"],
            directions=["outgoing"],
            depth=1,
        ),
    )


def chunk(
    chunk_id,
    file_path,
    entity_id,
    entity_name,
    text="source evidence",
):
    return ContextItem(
        chunk_id=chunk_id,
        repository_id="repo",
        file_path=file_path,
        entity_id=entity_id,
        entity_name=entity_name,
        entity_type="function",
        language="python",
        start_line=1,
        end_line=2,
        text=text,
        fusion_score=0.1,
        fusion_rank=1,
    )


def hit(point_id, file_path, entity_id, entity_name):
    return VectorHit(
        point_id,
        0.9,
        {
            "file_path": file_path,
            "entity_id": entity_id,
            "entity_name": entity_name,
            "entity_type": "function",
            "language": "python",
            "start_line": 1,
            "end_line": 2,
            "text": f"evidence from {file_path}",
        },
    )


class FakeEmbedding:
    def embed_texts(self, texts):
        return [[1.0, 0.0] for _ in texts]


class ReadmeVectorStore:
    def __init__(self):
        self.seed_ids = None

    def search(self, repository_key, vector, top_k, score_threshold):
        return [
            hit("readme-semantic", "Docs\\README.MD", "Docs/README.MD::intro", "intro"),
            hit("source-semantic", "src/a.py", "src/a.py::start", "start"),
        ]

    def get_chunks_for_entities(self, repository_key, entity_ids, limit):
        self.seed_ids = entity_ids
        return [
            hit("readme-graph", "docs/README.rst", "docs/README.rst::overview", "overview"),
            hit("source-graph", "src/b.py", "src/b.py::called", "called"),
        ]


class ReadmeGraph:
    def __init__(self):
        self.seed_entity_ids = None

    def expand(self, repo_url, seed_entity_ids, depth, limit):
        self.seed_entity_ids = seed_entity_ids
        return [
            graph_item("docs/README.md::overview", "docs/README.md", "overview"),
            graph_item("src/b.py::called", "src/b.py", "called", rank=2),
        ]


def test_readme_instruction_and_paths_are_explicit_and_cross_platform():
    assert readme_exclusion_requested("Explain this without README.")
    assert readme_exclusion_requested("Please EXCLUDE the README files")
    assert readme_exclusion_requested("Do not use\nREADME.md")
    assert not readme_exclusion_requested("What does the README explain?")
    assert is_readme_path("Docs\\README.MD")
    assert is_readme_path("/docs/ReadMe.rst")
    assert is_readme_path("docs/README.en.md::heading")
    assert not is_readme_path("docs/readme-guide.md")


def test_readme_excluded_before_seeding_graph_expansion_and_final_fusion():
    vectors = ReadmeVectorStore()
    graph = ReadmeGraph()
    result = HybridRetrievalService(
        FakeEmbedding(), vectors, graph
    ).search("repo-url", "Explain the architecture without README", top_k=5)

    assert graph.seed_entity_ids == ["src/a.py::start"]
    assert vectors.seed_ids == ["src/b.py::called"]
    assert [item.file_path for item in result.items] == ["src/a.py", "src/b.py"]
    assert [item.file_path for item in result.graph_evidence] == ["src/b.py"]
    assert result.items[0].semantic_rank == 2
    assert all(not is_readme_path(item.file_path) for item in result.items)


def test_readme_is_still_available_for_documentation_questions():
    result = HybridRetrievalService(
        FakeEmbedding(), ReadmeVectorStore(), ReadmeGraph()
    ).search("repo-url", "What does the README say?", top_k=5)

    assert any(is_readme_path(item.file_path) for item in result.items)
    assert any(is_readme_path(item.file_path) for item in result.graph_evidence)


def test_graph_path_through_readme_is_excluded():
    evidence = graph_item("src/target.py::run", "src/target.py", "run")
    evidence = evidence.model_copy(
        update={
            "path": evidence.path.model_copy(
                update={
                    "entity_ids": [
                        "src/seed.py::start",
                        "docs/README.md::example",
                        "src/target.py::run",
                    ]
                }
            )
        }
    )

    assert filter_graph_evidence([evidence], "Do not use README") == []


class FakeRedis:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None):
        self.data[key] = value
        return True


def test_old_cached_response_is_filtered_and_new_keys_are_versioned():
    redis = FakeRedis()
    cache = RedisContextCache(enabled=True, client=redis)
    query = "Describe the system without README"
    key = cache.generate_key(
        repository_id("repo-url"), query, top_k=6, graph_depth=1, max_context_chars=10000
    )
    redis.data[key] = HybridRetrievalResponse(
        repository_id="repo",
        query_id="old-query",
        items=[
            chunk("readme", "README.md", "README.md::intro", "intro"),
            chunk("source", "src/a.py", "src/a.py::run", "run"),
        ],
        graph_evidence=[
            graph_item("README.md::intro", "README.md", "intro"),
            graph_item("src/a.py::run", "src/a.py", "run"),
        ],
        truncated=False,
    ).model_dump_json()

    cached = cache.get(key, query=query)

    assert f":{RedisContextCache.KEY_VERSION}:" in key
    assert cached is not None
    assert [item.file_path for item in cached.items] == ["src/a.py"]
    assert [item.file_path for item in cached.graph_evidence] == ["src/a.py"]


def test_context_and_chat_sources_only_include_evidence_sent_to_model():
    retrieval = HybridRetrievalResponse(
        repository_id="repo",
        query_id="q",
        items=[
            chunk("readme", "docs/README.md", "docs/README.md::intro", "intro"),
            chunk("source", "src/a.py", "src/a.py::run", "run", "def run(): pass"),
            chunk(
                "source-2",
                "src/a.py",
                "src/a.py::another",
                "another",
                "def another(): pass",
            ),
        ],
        graph_evidence=[
            graph_item("docs/README.md::intro", "docs/README.md", "intro"),
            graph_item("src/a.py::run", "src/a.py", "run"),
        ],
        truncated=False,
    )
    captured = {}

    class FakeRetrievalService:
        def search(self, *args, **kwargs):
            return retrieval

    class FakeOllama:
        async def generate_result(self, system_prompt, user_prompt):
            captured["prompt"] = user_prompt
            return OllamaGenerationResult("Partial answer", False, "length", 1024)

    app = FastAPI()
    app.include_router(chat_router, prefix="/api/v1")
    app.dependency_overrides[get_hybrid_retrieval_service] = lambda: FakeRetrievalService()
    app.dependency_overrides[get_ollama_provider] = lambda: FakeOllama()
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/chat/ask",
            json={
                "repository_url": "https://example.test/repo",
                "question": "Explain run without README",
            },
        )
    app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["answer"] == "Partial answer"
    assert response.json()["complete"] is False
    assert response.json()["completion_reason"] == "length"
    assert response.json()["eval_count"] == 1024
    assert "docs/README.md" not in captured["prompt"]
    sources = response.json()["sources"]
    assert [source["file_path"] for source in sources] == [
        "src/a.py",
        "src/a.py",
        "src/seed.py",
    ]
    assert {
        source["entity_id"]
        for source in sources
        if source["file_path"] == "src/a.py"
    } == {"src/a.py::run", "src/a.py::another"}
