"""Regression tests for Python nested-function extraction and graph ingestion."""

from __future__ import annotations

from unittest.mock import MagicMock

from app.core.graph.builder import GraphBuilder, RepoSymbolTable
from app.core.parser.python_parser import PythonParser
from app.models.parser_models import FileSummary


def _parse_python(code: bytes, file_path: str = "module.py") -> FileSummary:
    parser = PythonParser()
    tree = parser._parser.parse(code)
    return FileSummary(
        path=file_path,
        language="python",
        functions=parser._extract_functions(tree.root_node, code, file_path),
        classes=parser._extract_classes(tree.root_node, code, file_path),
        imports=parser._extract_imports(tree.root_node, code),
    )


def test_top_level_function_unchanged():
    code = b"""
def top_level(x: int) -> int:
    \"\"\"Simple top-level function.\"\"\"
    return helper(x)

def helper(y: int) -> int:
    return y + 1
"""
    summary = _parse_python(code, "pkg/simple.py")

    assert [f.name for f in summary.functions] == ["top_level", "helper"]
    top_fn = summary.functions[0]
    assert top_fn.id == "pkg/simple.py::top_level"
    assert top_fn.class_name is None
    assert top_fn.parent_function is None
    assert top_fn.nested_functions == []
    assert "helper" in top_fn.calls


def test_nested_function_and_imported_alias_not_treated_as_definition():
    code = b"""
from ml.linguistic import predict as predict_linguistic

def analyze_bias(text: str) -> dict:
    raw = predict_linguistic(text)

    def calculate_aggregation(scores: list[float]) -> float:
        \"\"\"Aggregate model scores.\"\"\"
        return sum(scores) / max(len(scores), 1)

    return {"score": calculate_aggregation(raw)}
"""
    summary = _parse_python(code, "services/bias_engine.py")

    # Only top-level definitions belong in summary.functions
    assert [f.name for f in summary.functions] == ["analyze_bias"]
    assert "predict_linguistic" not in [f.name for f in summary.functions]

    analyze = summary.functions[0]
    assert analyze.id == "services/bias_engine.py::analyze_bias"
    assert analyze.parent_function is None
    assert "calculate_aggregation" in analyze.calls
    assert "predict_linguistic" in analyze.calls

    assert [f.name for f in analyze.nested_functions] == ["calculate_aggregation"]
    agg = analyze.nested_functions[0]
    assert agg.id == "services/bias_engine.py::analyze_bias::calculate_aggregation"
    assert agg.parent_function == "analyze_bias"
    assert agg.class_name is None
    assert agg.docstring == "Aggregate model scores."
    assert agg.parameters == ["scores: list[float]"]
    assert agg.return_type == "float"


def test_multiple_nesting_levels_and_block_or_decorated_nested_functions():
    code = b"""
def outer(flag: bool):
    def middle():
        def inner():
            return leaf()

        return inner()

    if flag:
        @staticmethod
        def conditional_helper():
            return 1

    return middle()

def leaf():
    return 42
"""
    summary = _parse_python(code, "nested.py")

    assert [f.name for f in summary.functions] == ["outer", "leaf"]
    outer = summary.functions[0]
    assert [f.name for f in outer.nested_functions] == ["middle", "conditional_helper"]

    middle = outer.nested_functions[0]
    assert middle.id == "nested.py::outer::middle"
    assert middle.parent_function == "outer"
    assert "inner" in middle.calls

    assert [f.name for f in middle.nested_functions] == ["inner"]
    inner = middle.nested_functions[0]
    assert inner.id == "nested.py::outer::middle::inner"
    assert inner.parent_function == "outer::middle"
    assert "leaf" in inner.calls

    cond = outer.nested_functions[1]
    assert cond.id == "nested.py::outer::conditional_helper"
    assert cond.parent_function == "outer"


def test_class_method_containing_nested_functions():
    code = b"""
class BiasService:
    def run(self, items):
        def normalize(val):
            def clamp(x):
                return max(0.0, min(1.0, x))
            return clamp(val)

        return [normalize(i) for i in items]
"""
    summary = _parse_python(code, "svc/bias.py")

    assert summary.functions == []
    assert len(summary.classes) == 1
    cls = summary.classes[0]
    assert [m.name for m in cls.methods] == ["run"]

    run_method = cls.methods[0]
    assert run_method.id == "svc/bias.py::BiasService::run"
    assert run_method.class_name == "BiasService"
    assert run_method.parent_function is None

    assert [f.name for f in run_method.nested_functions] == ["normalize"]
    normalize = run_method.nested_functions[0]
    assert normalize.id == "svc/bias.py::BiasService::run::normalize"
    assert normalize.class_name == "BiasService"
    assert normalize.parent_function == "run"

    assert [f.name for f in normalize.nested_functions] == ["clamp"]
    clamp = normalize.nested_functions[0]
    assert clamp.id == "svc/bias.py::BiasService::run::normalize::clamp"
    assert clamp.class_name == "BiasService"
    assert clamp.parent_function == "run::normalize"


def test_same_name_nested_functions_do_not_collide_or_leak_globally():
    code_a = b"""
def outer_one():
    def helper():
        return 1
    return helper()

def outer_two():
    def helper():
        return 2
    return helper()
"""
    code_other = b"""
def caller():
    return helper()
"""
    s_a = _parse_python(code_a, "a.py")
    s_other = _parse_python(code_other, "other.py")

    h1 = s_a.functions[0].nested_functions[0]
    h2 = s_a.functions[1].nested_functions[0]
    assert h1.id == "a.py::outer_one::helper"
    assert h2.id == "a.py::outer_two::helper"
    assert h1.id != h2.id

    table = RepoSymbolTable([s_a, s_other])
    assert "helper" not in table.top_level_funcs_by_file["a.py"]
    assert "helper" not in table.funcs_by_name

    # Outer functions resolve to their own nested helper
    assert table.resolve_function(s_a.functions[0], "helper") is h1
    assert table.resolve_function(s_a.functions[1], "helper") is h2
    # Unrelated file does NOT falsely resolve to a nested function
    assert table.resolve_function(s_other.functions[0], "helper") is None


def test_graph_builder_ingests_nested_functions_and_distinguishes_them(monkeypatch):
    executed_queries: list[tuple[str, dict]] = []

    class MockSession:
        def run(self, query: str, **kwargs):
            executed_queries.append((query.strip(), kwargs))
            return MagicMock()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            pass

    monkeypatch.setattr("app.core.graph.builder.get_session", lambda: MockSession())

    code = b"""
def analyze_bias(values):
    def calculate_aggregation(scores):
        def clamp(v):
            return max(0, v)
        return sum(clamp(s) for s in scores)
    return calculate_aggregation(values)
"""
    summary = _parse_python(code, "services/bias_engine.py")

    stats = GraphBuilder().ingest_full_repo(
        repo_url="https://example.test/truthlens",
        repo_name="truthlens",
        branch="main",
        summaries=[summary],
    )

    # 1 top-level + 2 nested functions
    assert stats["functions"] == 3
    # Strictly: analyze_bias -> calculate_aggregation, calculate_aggregation -> clamp
    assert stats["calls_linked"] == 2

    merged_funcs = {
        params["id"]: params
        for query, params in executed_queries
        if "MERGE (fn:Function" in query
    }
    assert set(merged_funcs) == {
        "services/bias_engine.py::analyze_bias",
        "services/bias_engine.py::analyze_bias::calculate_aggregation",
        "services/bias_engine.py::analyze_bias::calculate_aggregation::clamp",
    }
    assert merged_funcs["services/bias_engine.py::analyze_bias"]["is_nested"] is False
    assert merged_funcs["services/bias_engine.py::analyze_bias"]["parent_function"] is None

    agg = merged_funcs["services/bias_engine.py::analyze_bias::calculate_aggregation"]
    assert agg["is_nested"] is True
    assert agg["parent_function"] == "analyze_bias"

    clamp = merged_funcs["services/bias_engine.py::analyze_bias::calculate_aggregation::clamp"]
    assert clamp["is_nested"] is True
    assert clamp["parent_function"] == "analyze_bias::calculate_aggregation"

    nested_edges = [
        (params["parent_id"], params["nested_id"])
        for query, params in executed_queries
        if "[:DEFINES_NESTED]" in query
    ]
    assert nested_edges == [
        (
            "services/bias_engine.py::analyze_bias",
            "services/bias_engine.py::analyze_bias::calculate_aggregation",
        ),
        (
            "services/bias_engine.py::analyze_bias::calculate_aggregation",
            "services/bias_engine.py::analyze_bias::calculate_aggregation::clamp",
        ),
    ]

    call_edges = {
        (params["caller_id"], params["callee_id"])
        for query, params in executed_queries
        if "[:CALLS]" in query
    }
    assert (
        "services/bias_engine.py::analyze_bias",
        "services/bias_engine.py::analyze_bias::calculate_aggregation",
    ) in call_edges
    assert (
        "services/bias_engine.py::analyze_bias::calculate_aggregation",
        "services/bias_engine.py::analyze_bias::calculate_aggregation::clamp",
    ) in call_edges
    assert (
        "services/bias_engine.py::analyze_bias",
        "services/bias_engine.py::analyze_bias::calculate_aggregation::clamp",
    ) not in call_edges


def test_nested_call_ownership_does_not_leak_to_enclosing_function():
    code = b"""
def outer(x):
    def middle(y):
        @make_decorator()
        def inner(z):
            return deep_helper(z)
        return inner(y)
    return middle(x)

def make_decorator():
    return lambda fn: fn

def deep_helper(v):
    return v + 1
"""
    summary = _parse_python(code, "ownership.py")
    outer = summary.functions[0]
    middle = outer.nested_functions[0]
    inner = middle.nested_functions[0]

    assert "middle" in outer.calls
    assert "inner" not in outer.calls
    assert "deep_helper" not in outer.calls
    assert "make_decorator" not in outer.calls

    assert "inner" in middle.calls
    # Decorator executes in middle's scope when `def inner` runs
    assert "make_decorator" in middle.calls
    assert "deep_helper" not in middle.calls

    assert "deep_helper" in inner.calls
    assert "make_decorator" not in inner.calls


def test_nested_instantiations_and_uses_do_not_leak_to_enclosing_function():
    code = b"""
class InnerModel:
    pass

class OuterResult:
    pass

def outer() -> OuterResult:
    def inner(item: InnerModel) -> InnerModel:
        return InnerModel()

    inner(InnerModel())
    return OuterResult()
"""
    summary = _parse_python(code, "types.py")
    outer = summary.functions[0]
    inner = outer.nested_functions[0]

    assert "OuterResult" in outer.instantiations
    assert "OuterResult" in outer.uses
    # Outer's own call `inner(InnerModel())` legitimately instantiates InnerModel.
    assert "InnerModel" in inner.instantiations
    assert "InnerModel" in inner.uses

    # Verify nested-only type annotations and instantiations stay on inner
    code_isolated = b"""
class InnerOnlyModel:
    pass

class InnerOnlyDep:
    pass

def outer_clean():
    def inner_only(dep: InnerOnlyDep):
        return InnerOnlyModel()
    return inner_only
"""
    summary_clean = _parse_python(code_isolated, "types_clean.py")
    outer_clean = summary_clean.functions[0]
    inner_only = outer_clean.nested_functions[0]

    assert "InnerOnlyModel" not in outer_clean.instantiations
    assert "InnerOnlyModel" not in outer_clean.uses
    assert "InnerOnlyDep" not in outer_clean.uses

    assert "InnerOnlyModel" in inner_only.instantiations
    assert "InnerOnlyModel" in inner_only.uses
    assert "InnerOnlyDep" in inner_only.uses
