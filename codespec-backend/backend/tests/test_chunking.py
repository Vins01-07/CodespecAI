from pathlib import Path

from app.core.chunking.service import ChunkingError, CodeChunker
from app.models.parser_models import ClassDef, FileSummary, FunctionDef


def test_source_chunks_have_stable_identity_and_parser_provenance(tmp_path: Path):
    source = "class Worker:\n    def run(self):\n        return 1\n"
    (tmp_path / "worker.py").write_text(source, encoding="utf-8")
    method = FunctionDef(
        name="run", file_path="worker.py", line_start=2, line_end=3, class_name="Worker"
    )
    summary = FileSummary(
        path="worker.py",
        language="python",
        classes=[ClassDef(name="Worker", file_path="worker.py", line_start=1, line_end=3, methods=[method])],
    )
    chunker = CodeChunker(min_chunk_chars=1)

    first = chunker.chunk_source_file("repo-key", tmp_path, summary)
    second = chunker.chunk_source_file("repo-key", tmp_path, summary)

    assert [chunk.chunk_id for chunk in first] == [chunk.chunk_id for chunk in second]
    assert [chunk.entity_type for chunk in first] == ["class", "method"]
    assert first[1].entity_id == method.id
    assert (first[1].start_line, first[1].end_line) == (2, 3)
    assert first[1].language == "python"
    assert first[1].repository_id == second[1].repository_id
    assert "def run" in first[1].text


def test_oversized_code_is_bounded_and_chunk_identity_is_distinct(tmp_path: Path):
    (tmp_path / "large.py").write_text("def run():\n" + "    value = 1\n" * 20, encoding="utf-8")
    function = FunctionDef(name="run", file_path="large.py", line_start=1, line_end=21)
    summary = FileSummary(path="large.py", language="python", functions=[function])
    chunks = CodeChunker(max_chunk_chars=32, overlap_lines=1, min_chunk_chars=1).chunk_source_file(
        "repo-key", tmp_path, summary
    )

    assert len(chunks) > 1
    assert all(len(chunk.text) <= 32 for chunk in chunks)
    assert len({chunk.chunk_id for chunk in chunks}) == len(chunks)


def test_markdown_chunks_keep_heading_ancestry_and_line_ranges(tmp_path: Path):
    (tmp_path / "guide.md").write_text(
        "# Guide\nintroductory paragraph\n## Setup\ninstall details\n## Usage\nusage details\n",
        encoding="utf-8",
    )
    chunks = CodeChunker(min_chunk_chars=1).chunk_markdown_file("repo-key", tmp_path, "guide.md")

    setup = next(chunk for chunk in chunks if chunk.entity_name == "Setup")
    assert "# Guide" in setup.text
    assert "## Setup" in setup.text
    assert setup.entity_type == "doc_section"
    assert setup.language == "markdown"
    assert setup.start_line == 3
    assert setup.end_line == 4


def test_chunker_rejects_paths_outside_repository(tmp_path: Path):
    outside = tmp_path.parent / "outside.py"
    outside.write_text("def outside(): pass", encoding="utf-8")
    summary = FileSummary(path="../outside.py", language="python")

    try:
        CodeChunker().chunk_source_file("repo-key", tmp_path, summary)
    except ChunkingError:
        pass
    else:
        raise AssertionError("Expected repository escape path to be rejected")


def test_nested_functions_produce_independent_chunks_without_duplicating_outer(tmp_path: Path):
    source = (
        "class Service:\n"
        "    def analyze_bias(self, scores):\n"
        "        def calculate_aggregation(vals):\n"
        "            return sum(vals) / max(len(vals), 1)\n"
        "        return calculate_aggregation(scores)\n"
    )
    (tmp_path / "bias_engine.py").write_text(source, encoding="utf-8")

    nested = FunctionDef(
        name="calculate_aggregation",
        file_path="bias_engine.py",
        line_start=3,
        line_end=4,
        class_name="Service",
        parent_function="analyze_bias",
    )
    method = FunctionDef(
        name="analyze_bias",
        file_path="bias_engine.py",
        line_start=2,
        line_end=5,
        class_name="Service",
        nested_functions=[nested],
    )
    summary = FileSummary(
        path="bias_engine.py",
        language="python",
        classes=[
            ClassDef(
                name="Service",
                file_path="bias_engine.py",
                line_start=1,
                line_end=5,
                methods=[method],
            )
        ],
    )

    chunker = CodeChunker(min_chunk_chars=1)
    chunks = chunker.chunk_source_file("https://example.test/repo", tmp_path, summary)

    # 1 class overview + 1 method + 1 nested function
    assert [c.entity_id for c in chunks] == [
        "bias_engine.py::Service",
        "bias_engine.py::Service::analyze_bias",
        "bias_engine.py::Service::analyze_bias::calculate_aggregation",
    ]
    assert len({c.chunk_id for c in chunks}) == 3

    method_chunk = chunks[1]
    assert method_chunk.entity_type == "method"
    assert (method_chunk.start_line, method_chunk.end_line) == (2, 5)

    nested_chunk = chunks[2]
    assert nested_chunk.entity_type == "function"
    assert nested_chunk.entity_name == "calculate_aggregation"
    assert (nested_chunk.start_line, nested_chunk.end_line) == (3, 4)
    assert nested_chunk.text.lstrip().startswith("def calculate_aggregation(")

    # Baseline method chunk ID matches what it would be without nested_functions
    baseline_method = FunctionDef(
        name="analyze_bias",
        file_path="bias_engine.py",
        line_start=2,
        line_end=5,
        class_name="Service",
    )
    baseline_summary = FileSummary(
        path="bias_engine.py",
        language="python",
        classes=[
            ClassDef(
                name="Service",
                file_path="bias_engine.py",
                line_start=1,
                line_end=5,
                methods=[baseline_method],
            )
        ],
    )
    baseline_chunks = chunker.chunk_source_file("https://example.test/repo", tmp_path, baseline_summary)
    assert method_chunk.chunk_id == baseline_chunks[1].chunk_id
    assert method_chunk.text == baseline_chunks[1].text


def test_nested_function_retrieved_independently_by_symbol_name(tmp_path: Path):
    from app.core.retrieval.service import HybridRetrievalService
    from app.core.vectors.store import VectorHit

    source = (
        "def analyze_bias(scores):\n"
        "    def calculate_aggregation(vals):\n"
        "        return sum(vals) / max(len(vals), 1)\n"
        "    return calculate_aggregation(scores)\n"
    )
    (tmp_path / "bias_engine.py").write_text(source, encoding="utf-8")

    nested = FunctionDef(
        name="calculate_aggregation",
        file_path="bias_engine.py",
        line_start=2,
        line_end=3,
        parent_function="analyze_bias",
    )
    outer = FunctionDef(
        name="analyze_bias",
        file_path="bias_engine.py",
        line_start=1,
        line_end=4,
        nested_functions=[nested],
    )
    repo_url = "https://example.test/repo"
    summary = FileSummary(path="bias_engine.py", language="python", functions=[outer])
    chunks = CodeChunker(min_chunk_chars=1).chunk_source_file(repo_url, tmp_path, summary)
    hits = [
        VectorHit(
            point_id=chunk.chunk_id,
            score=0.5,
            payload={
                "repository_id": chunk.repository_id,
                "file_path": chunk.file_path,
                "entity_id": chunk.entity_id,
                "entity_name": chunk.entity_name,
                "entity_type": chunk.entity_type,
                "language": chunk.language,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "text": chunk.text,
            },
        )
        for chunk in chunks
    ]

    class _FakeEmbed:
        def embed_texts(self, texts):
            return [[1.0, 0.0] for _ in texts]

    class _FakeStore:
        def search(self, repo_key, vector, top_k, score_threshold):
            return []

        def get_chunks_for_entity_names(self, repo_key, entity_names, limit=100):
            return [h for h in hits if h.payload["entity_name"] in set(entity_names)][:limit]

        def get_chunks_for_entities(self, repo_key, entity_ids, limit=500):
            return [h for h in hits if h.payload["entity_id"] in set(entity_ids)][:limit]

    class _FakeGraph:
        def find_entities_by_name(self, repo_url, entity_names, limit=50):
            return [
                h.payload["entity_id"]
                for h in hits
                if h.payload["entity_name"] in set(entity_names)
            ][:limit]

        def expand(self, repo_url, seed_entity_ids, depth=1, limit=100):
            return []

    service = HybridRetrievalService(_FakeEmbed(), _FakeStore(), _FakeGraph())
    res = service.search(repo_url, "Explain calculate_aggregation", top_k=5, graph_depth=1)

    assert res.missing_symbols == []
    assert [item.entity_id for item in res.items] == [
        "bias_engine.py::analyze_bias::calculate_aggregation"
    ]
    assert res.items[0].entity_name == "calculate_aggregation"
    assert (res.items[0].start_line, res.items[0].end_line) == (2, 3)