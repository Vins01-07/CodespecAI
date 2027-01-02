"""Regression tests for nested JavaScript and JSX function extraction."""

from __future__ import annotations

from unittest.mock import MagicMock

from app.core.graph.builder import GraphBuilder, RepoSymbolTable
from app.core.parser.javascript_parser import JavaScriptParser
from app.models.parser_models import FileSummary, FunctionDef


def _parse_javascript(code: bytes) -> FileSummary:
    parser = JavaScriptParser()
    tree = parser._parser.parse(code)
    file_path = "src/Clock.jsx"
    return FileSummary(
        path=file_path,
        language="javascript",
        functions=parser._extract_functions(tree.root_node, code, file_path),
        classes=parser._extract_classes(tree.root_node, code, file_path),
        imports=parser._extract_imports(tree.root_node, code),
    )


def _nested_function(parent: FunctionDef, name: str) -> FunctionDef:
    return next(fn for fn in parent.nested_functions if fn.name == name)


def test_jsx_component_extracts_and_resolves_nested_functions(monkeypatch):
    code = b"""function Clock() {
  function updateClock() {
    return navigateTo("clock");
  }
  const navigateTo = function (destination) {
    return setVisible(destination);
  };
  const setVisible = (visible) => {
    return visible;
  };
  return (
    <button onClick={() => setVisible(false)}>
      {updateClock()}
    </button>
  );
}
"""
    summary = _parse_javascript(code)
    clock = summary.functions[0]
    update_clock = _nested_function(clock, "updateClock")
    navigate_to = _nested_function(clock, "navigateTo")
    set_visible = _nested_function(clock, "setVisible")
    on_click = next(
        fn for fn in clock.nested_functions if fn.name.startswith("<anonymous@")
    )

    assert [fn.name for fn in summary.functions] == ["Clock"]
    assert [fn.name for fn in clock.nested_functions] == [
        "updateClock",
        "navigateTo",
        "setVisible",
        on_click.name,
    ]
    assert clock.id == "src/Clock.jsx::Clock"
    assert update_clock.id == "src/Clock.jsx::Clock::updateClock"
    assert navigate_to.id == "src/Clock.jsx::Clock::navigateTo"
    assert set_visible.id == "src/Clock.jsx::Clock::setVisible"
    assert on_click.id == f"src/Clock.jsx::Clock::{on_click.name}"
    assert all(fn.parent_function == "Clock" for fn in clock.nested_functions)

    assert (update_clock.line_start, update_clock.line_end) == (2, 4)
    assert (navigate_to.line_start, navigate_to.line_end) == (5, 7)
    assert (set_visible.line_start, set_visible.line_end) == (8, 10)
    assert (on_click.line_start, on_click.line_end) == (12, 12)

    assert clock.calls == ["updateClock"]
    assert update_clock.calls == ["navigateTo"]
    assert navigate_to.calls == ["setVisible"]
    assert on_click.calls == ["setVisible"]

    symbol_table = RepoSymbolTable([summary])
    assert symbol_table.resolve_function(clock, "updateClock") is update_clock
    assert symbol_table.resolve_function(update_clock, "navigateTo") is navigate_to
    assert symbol_table.resolve_function(navigate_to, "setVisible") is set_visible
    assert symbol_table.resolve_function(on_click, "setVisible") is set_visible

    graph_queries: list[tuple[str, dict]] = []

    class MockSession:
        def run(self, query: str, **kwargs):
            graph_queries.append((query.strip(), kwargs))
            return MagicMock()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            return None

    monkeypatch.setattr("app.core.graph.builder.get_session", lambda: MockSession())
    stats = GraphBuilder().ingest_full_repo(
        repo_url="https://example.test/clock",
        repo_name="clock",
        branch="main",
        summaries=[summary],
    )

    call_edges = [
        (params["caller_id"], params["callee_id"])
        for query, params in graph_queries
        if "[:CALLS]" in query
    ]
    assert stats["functions"] == 5
    assert stats["calls_linked"] == 4
    assert call_edges == [
        (clock.id, update_clock.id),
        (update_clock.id, navigate_to.id),
        (navigate_to.id, set_visible.id),
        (on_click.id, set_visible.id),
    ]
