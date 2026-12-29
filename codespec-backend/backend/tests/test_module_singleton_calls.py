"""Regression tests for module-level singleton receiver CALLS resolution."""

from __future__ import annotations

from pathlib import Path

from app.core.graph.builder import RepoSymbolTable
from app.core.parser.python_parser import PythonParser


def _parse_files(tmp_path: Path, files: dict[str, str]):
    parser = PythonParser()
    summaries = []
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        summaries.append(parser.parse(path, base_dir=tmp_path))
    return summaries, RepoSymbolTable(summaries)


def test_graph_builder_and_sibling_singleton_calls_resolve(tmp_path: Path):
    files = {
        "app/core/graph/builder.py": (
            "class GraphBuilder:\n"
            "    def ingest_full_repo(self, url, name, branch, summaries):\n"
            "        return {}\n"
        ),
        "app/core/ingestion/scanner.py": (
            "class RepoScanner:\n"
            "    def scan(self, repo_dir):\n"
            "        return []\n"
        ),
        "app/core/parser/registry.py": (
            "class ParserRegistry:\n"
            "    def parse_files(self, paths, base_dir):\n"
            "        return []\n"
        ),
        "app/core/task_history.py": (
            "class TaskHistoryRepository:\n"
            "    def record_progress(self, task_id):\n"
            "        return None\n"
        ),
        "app/workers/tasks.py": (
            "from app.core.graph.builder import GraphBuilder\n"
            "from app.core.ingestion.scanner import RepoScanner\n"
            "from app.core.parser.registry import ParserRegistry\n"
            "from app.core.task_history import TaskHistoryRepository\n\n"
            "_scanner = RepoScanner()\n"
            "_registry = ParserRegistry()\n"
            "_builder = GraphBuilder()\n"
            "_task_history = TaskHistoryRepository()\n\n"
            "def _run_pipeline(repo_dir, repo_url, repo_name, branch='main', task_id=None):\n"
            "    files = _scanner.scan(repo_dir)\n"
            "    summaries = _registry.parse_files(files, base_dir=repo_dir)\n"
            "    _task_history.record_progress(task_id)\n"
            "    return _builder.ingest_full_repo(repo_url, repo_name, branch, summaries)\n"
        ),
    }

    _, table = _parse_files(tmp_path, files)
    run_pipeline = table.top_level_funcs_by_file["app/workers/tasks.py"]["_run_pipeline"]

    assert table.resolve_function(run_pipeline, "_builder.ingest_full_repo").id == (
        "app/core/graph/builder.py::GraphBuilder::ingest_full_repo"
    )
    assert table.resolve_function(run_pipeline, "_scanner.scan").id == (
        "app/core/ingestion/scanner.py::RepoScanner::scan"
    )
    assert table.resolve_function(run_pipeline, "_registry.parse_files").id == (
        "app/core/parser/registry.py::ParserRegistry::parse_files"
    )
    assert table.resolve_function(run_pipeline, "_task_history.record_progress").id == (
        "app/core/task_history.py::TaskHistoryRepository::record_progress"
    )


def test_unrelated_class_singleton_does_not_false_positive(tmp_path: Path):
    files = {
        "app/core/graph/builder.py": (
            "class GraphBuilder:\n"
            "    def ingest_full_repo(self):\n"
            "        return {}\n"
        ),
        "app/core/other.py": (
            "class OtherClass:\n"
            "    def run(self):\n"
            "        return None\n"
        ),
        "app/workers/job.py": (
            "from app.core.graph.builder import GraphBuilder\n"
            "from app.core.other import OtherClass\n\n"
            "_other = OtherClass()\n\n"
            "def execute(gb: GraphBuilder):\n"
            "    return _other.ingest_full_repo()\n"
        ),
    }

    _, table = _parse_files(tmp_path, files)
    execute = table.top_level_funcs_by_file["app/workers/job.py"]["execute"]
    # Even though GraphBuilder is in execute.uses, _other is bound to OtherClass.
    assert table.resolve_function(execute, "_other.ingest_full_repo") is None


def test_module_bindings_excludes_locals_lowercase_factories_and_constants(tmp_path: Path):
    files = {
        "app/sample.py": (
            "from app.core.graph.builder import GraphBuilder\n\n"
            "_CONST = frozenset({'a', 'b'})\n"
            "_LIMIT = 10\n"
            "_NAME = 'codespec'\n"
            "_factory = make_builder()\n"
            "_builder = GraphBuilder()\n"
            "_typed: GraphBuilder = make_builder()\n\n"
            "def helper():\n"
            "    _local = GraphBuilder()\n"
            "    return _local\n"
        ),
    }

    summaries, _ = _parse_files(tmp_path, files)
    bindings = summaries[0].module_bindings

    assert bindings == {"_builder": "GraphBuilder", "_typed": "GraphBuilder"}
    assert "_CONST" not in bindings
    assert "_LIMIT" not in bindings
    assert "_NAME" not in bindings
    assert "_factory" not in bindings
    assert "_local" not in bindings


def test_module_singleton_bindings_are_isolated_per_file(tmp_path: Path):
    files = {
        "app/core/graph/builder.py": (
            "class GraphBuilder:\n"
            "    def ingest_full_repo(self):\n"
            "        return {}\n"
        ),
        "app/workers/tasks.py": (
            "from app.core.graph.builder import GraphBuilder\n\n"
            "_builder = GraphBuilder()\n\n"
            "def run_a():\n"
            "    return _builder.ingest_full_repo()\n"
        ),
        "app/workers/other.py": (
            "def run_b():\n"
            "    return _builder.ingest_full_repo()\n"
        ),
    }

    _, table = _parse_files(tmp_path, files)
    run_a = table.top_level_funcs_by_file["app/workers/tasks.py"]["run_a"]
    run_b = table.top_level_funcs_by_file["app/workers/other.py"]["run_b"]

    assert table.resolve_function(run_a, "_builder.ingest_full_repo") is not None
    assert table.resolve_function(run_b, "_builder.ingest_full_repo") is None
