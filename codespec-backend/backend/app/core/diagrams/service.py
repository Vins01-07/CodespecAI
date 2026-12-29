"""Build repository-scoped architecture payloads and Mermaid diagrams from Neo4j."""

from __future__ import annotations

import re
from typing import Any

from app.core.graph.builder import GraphBuilder
from app.core.repository_identity import repository_id
from app.models.diagrams import (
    ArchitectureEdge,
    ArchitectureNode,
    ArchitectureResponse,
    ArchitectureSummary,
    DiagramType,
    MermaidResponse,
)

_MODULE_EDGE_TYPES = frozenset({"IMPORTS"})
_SYMBOL_EDGE_TYPES = frozenset({"CALLS", "EXTENDS", "INSTANTIATES", "USES"})
_ARCH_EDGE_TYPES = frozenset({"IMPORTS", "CALLS", "EXTENDS", "INSTANTIATES", "USES"})
_ARCH_EDGE_ORDER = ("IMPORTS", "CALLS", "EXTENDS", "INSTANTIATES", "USES")
_ARCH_EDGE_PRIORITY = {
    "IMPORTS": 0,
    "CALLS": 1,
    "EXTENDS": 2,
    "INSTANTIATES": 3,
    "USES": 4,
    "DEFINES": 5,
    "HAS_METHOD": 6,
}
_NODE_TYPE_PRIORITY = {
    "File": 0,
    "Function": 1,
    "Class": 2,
}
_NODE_PAGE_SIZE = 1000
_EDGE_PAGE_SIZE = 2000
_MAX_SCAN_NODES = 10000
_MAX_SCAN_EDGES = 25000


class RepositoryNotFoundError(LookupError):
    """Raised when the requested repository is not present in Neo4j."""


def _escape_mermaid_label(text: str) -> str:
    """Escape characters that can break quoted Mermaid node/edge labels."""
    cleaned = str(text).replace("\r", " ").replace("\n", " ").replace("\\", "/")
    cleaned = cleaned.replace('"', "'")
    cleaned = cleaned.replace("`", "'")
    cleaned = cleaned.replace("<", "&lt;").replace(">", "&gt;")
    cleaned = re.sub(r"[\[\]{}|]", " ", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned or "node"


def _module_of(file_path: str | None) -> str:
    if not file_path:
        return ""
    norm = str(file_path).replace("\\", "/").strip("/")
    if "/" not in norm:
        return "(root)"
    return norm.rsplit("/", 1)[0]


def _edge_id(source: str, relationship: str, target: str) -> str:
    return f"{source}--{relationship}-->{target}"


class DiagramService:
    """Generates bounded, deduplicated architecture and Mermaid outputs from GraphBuilder."""

    def __init__(self, builder: GraphBuilder) -> None:
        self._builder = builder

    def _require_repository(self, repo_url: str) -> dict[str, Any]:
        for repo in self._builder.list_repositories():
            if repo.get("url") == repo_url:
                return repo
        raise RepositoryNotFoundError(f"Repository not found: {repo_url}")

    def _fetch_all_nodes(self, repo_url: str) -> tuple[dict[str, ArchitectureNode], bool]:
        nodes_by_id: dict[str, ArchitectureNode] = {}
        skip = 0
        scanned_rows = 0
        scan_truncated = False

        while True:
            remaining = _MAX_SCAN_NODES - scanned_rows
            if remaining <= 0:
                probe = self._builder.get_repo_nodes(repo_url, skip=skip, limit=1)
                scan_truncated = bool(probe)
                break
            page_limit = min(_NODE_PAGE_SIZE, remaining + 1)
            page = self._builder.get_repo_nodes(repo_url, skip=skip, limit=page_limit)
            if not page:
                break

            rows_to_process = page
            if len(page) > remaining:
                rows_to_process = page[:remaining]
                scan_truncated = True

            for row in rows_to_process:
                node_id = str(row.get("id") or row.get("file_path") or "").strip()
                if not node_id or node_id in nodes_by_id:
                    continue
                node_type = str(row.get("node_type") or "Unknown")
                label = str(row.get("name") or node_id)
                nodes_by_id[node_id] = ArchitectureNode(
                    id=node_id,
                    label=label,
                    node_type=node_type,
                    file_path=row.get("file_path"),
                    language=row.get("language"),
                    line_start=row.get("line_start"),
                    line_end=row.get("line_end"),
                )

            scanned_rows += len(rows_to_process)
            if scan_truncated or len(page) < page_limit:
                break
            skip += len(page)

        return nodes_by_id, scan_truncated

    def _fetch_all_edges(
        self, repo_url: str, valid_node_ids: set[str]
    ) -> tuple[list[ArchitectureEdge], bool]:
        seen_edges: set[tuple[str, str, str]] = set()
        deduped_edges: list[ArchitectureEdge] = []
        skip = 0
        scanned_rows = 0
        scan_truncated = False

        if not valid_node_ids:
            return deduped_edges, scan_truncated

        while True:
            remaining = _MAX_SCAN_EDGES - scanned_rows
            if remaining <= 0:
                probe = self._builder.get_repo_edges(repo_url, skip=skip, limit=1)
                scan_truncated = bool(probe)
                break
            page_limit = min(_EDGE_PAGE_SIZE, remaining + 1)
            page = self._builder.get_repo_edges(repo_url, skip=skip, limit=page_limit)
            if not page:
                break

            rows_to_process = page
            if len(page) > remaining:
                rows_to_process = page[:remaining]
                scan_truncated = True

            for row in rows_to_process:
                src = str(row.get("from_id") or row.get("from_path") or "").strip()
                dst = str(row.get("to_id") or row.get("to_path") or "").strip()
                rel = str(row.get("relationship") or "").strip()
                if not src or not dst or not rel:
                    continue
                if src not in valid_node_ids or dst not in valid_node_ids:
                    continue
                key = (src, rel, dst)
                if key in seen_edges:
                    continue
                seen_edges.add(key)
                deduped_edges.append(
                    ArchitectureEdge(
                        id=_edge_id(src, rel, dst),
                        source=src,
                        target=dst,
                        relationship=rel,
                    )
                )

            scanned_rows += len(rows_to_process)
            if scan_truncated or len(page) < page_limit:
                break
            skip += len(page)

        return deduped_edges, scan_truncated

    @staticmethod
    def _allowed_for_diagram(
        diagram_type: DiagramType,
    ) -> tuple[frozenset[str] | None, frozenset[str], tuple[str, ...]]:
        if diagram_type == "module_dependencies":
            return frozenset({"File"}), _MODULE_EDGE_TYPES, ("IMPORTS",)
        if diagram_type == "symbols":
            return (
                frozenset({"Class", "Function"}),
                _SYMBOL_EDGE_TYPES,
                ("CALLS", "EXTENDS", "INSTANTIATES", "USES"),
            )
        return None, _ARCH_EDGE_TYPES, _ARCH_EDGE_ORDER

    def _select_subgraph(
        self,
        nodes_by_id: dict[str, ArchitectureNode],
        all_edges: list[ArchitectureEdge],
        diagram_type: DiagramType,
        max_nodes: int,
        max_edges: int,
        scan_truncated: bool,
    ) -> tuple[list[ArchitectureNode], list[ArchitectureEdge], bool]:
        allowed_node_types, allowed_rels, rel_order = self._allowed_for_diagram(diagram_type)

        candidate_nodes = {
            nid: node
            for nid, node in nodes_by_id.items()
            if allowed_node_types is None or node.node_type in allowed_node_types
        }
        if not candidate_nodes or max_nodes <= 0:
            truncated = scan_truncated or bool(candidate_nodes)
            return [], [], truncated

        candidate_edges = [
            edge
            for edge in all_edges
            if edge.relationship in allowed_rels
            and edge.source in candidate_nodes
            and edge.target in candidate_nodes
        ]

        degree: dict[str, int] = {nid: 0 for nid in candidate_nodes}
        for edge in candidate_edges:
            degree[edge.source] += 1
            if edge.target != edge.source:
                degree[edge.target] += 1

        buckets: dict[str, list[ArchitectureEdge]] = {rel: [] for rel in rel_order}
        for edge in candidate_edges:
            buckets.setdefault(edge.relationship, []).append(edge)

        for rel in buckets:
            buckets[rel].sort(
                key=lambda e: (
                    -(degree[e.source] + degree[e.target]),
                    e.source,
                    e.target,
                )
            )

        selected_ids: set[str] = set()
        # Seed connected nodes deterministically across relationship buckets so diagrams
        # prioritize meaningful relationships and avoid selecting only a single node type.
        bucket_iters = [iter(buckets[rel]) for rel in rel_order if buckets.get(rel)]
        while bucket_iters and len(selected_ids) < max_nodes:
            next_iters = []
            for it in bucket_iters:
                if len(selected_ids) >= max_nodes:
                    break
                placed = False
                for edge in it:
                    needed = 0
                    if edge.source not in selected_ids:
                        needed += 1
                    if edge.target != edge.source and edge.target not in selected_ids:
                        needed += 1
                    if needed == 0:
                        continue
                    if len(selected_ids) + needed <= max_nodes:
                        selected_ids.add(edge.source)
                        selected_ids.add(edge.target)
                        placed = True
                        break
                if placed:
                    next_iters.append(it)
            bucket_iters = next_iters

        # Fill remaining capacity with unselected candidate nodes (handles disconnected
        # graphs and graphs with no edges).
        if len(selected_ids) < max_nodes:
            remaining_nodes = sorted(
                (n for nid, n in candidate_nodes.items() if nid not in selected_ids),
                key=lambda n: (
                    _NODE_TYPE_PRIORITY.get(n.node_type, 9),
                    -degree[n.id],
                    n.file_path or "",
                    n.id,
                ),
            )
            for node in remaining_nodes:
                if len(selected_ids) >= max_nodes:
                    break
                selected_ids.add(node.id)

        selected_nodes = sorted(
            (candidate_nodes[nid] for nid in selected_ids),
            key=lambda n: (
                _NODE_TYPE_PRIORITY.get(n.node_type, 9),
                n.file_path or "",
                n.id,
            ),
        )

        eligible_edges = [
            edge
            for edge in candidate_edges
            if edge.source in selected_ids and edge.target in selected_ids
        ]
        eligible_edges.sort(
            key=lambda e: (_ARCH_EDGE_PRIORITY.get(e.relationship, 99), e.source, e.target)
        )
        edges_truncated = len(eligible_edges) > max_edges
        selected_edges = eligible_edges[:max_edges] if max_edges > 0 else []

        truncated = (
            scan_truncated
            or len(candidate_nodes) > len(selected_nodes)
            or edges_truncated
        )
        return selected_nodes, selected_edges, truncated

    def _load_graph(
        self,
        repo_url: str,
        max_nodes: int,
        max_edges: int,
        diagram_type: DiagramType = "architecture",
    ) -> tuple[dict[str, Any], list[ArchitectureNode], list[ArchitectureEdge], bool]:
        repo = self._require_repository(repo_url)
        nodes_by_id, nodes_truncated = self._fetch_all_nodes(repo_url)
        all_edges, edges_truncated = self._fetch_all_edges(repo_url, set(nodes_by_id))
        selected_nodes, selected_edges, truncated = self._select_subgraph(
            nodes_by_id=nodes_by_id,
            all_edges=all_edges,
            diagram_type=diagram_type,
            max_nodes=max_nodes,
            max_edges=max_edges,
            scan_truncated=nodes_truncated or edges_truncated,
        )
        return repo, selected_nodes, selected_edges, truncated

    def build_architecture(
        self,
        repo_url: str,
        max_nodes: int = 200,
        max_edges: int = 400,
    ) -> ArchitectureResponse:
        repo, nodes, edges, truncated = self._load_graph(
            repo_url, max_nodes, max_edges, diagram_type="architecture"
        )
        repo_id = repository_id(repo_url)
        repo_name = str(repo.get("name") or repo_url)
        branch = repo.get("branch")

        files = sum(1 for n in nodes if n.node_type == "File")
        classes = sum(1 for n in nodes if n.node_type == "Class")
        functions = sum(1 for n in nodes if n.node_type == "Function")
        modules = sorted({_module_of(n.file_path) for n in nodes if n.file_path})

        if not nodes:
            return ArchitectureResponse(
                repository_id=repo_id,
                repo_url=repo_url,
                repo_name=repo_name,
                branch=branch,
                status="empty",
                summary=ArchitectureSummary(
                    files=0, classes=0, functions=0, modules=[], edges=0, truncated=False
                ),
                nodes=[],
                edges=[],
                message="Repository exists in the graph but has no indexed nodes yet.",
            )

        return ArchitectureResponse(
            repository_id=repo_id,
            repo_url=repo_url,
            repo_name=repo_name,
            branch=branch,
            status="ok",
            summary=ArchitectureSummary(
                files=files,
                classes=classes,
                functions=functions,
                modules=modules,
                edges=len(edges),
                truncated=truncated,
            ),
            nodes=nodes,
            edges=edges,
        )

    def build_mermaid(
        self,
        repo_url: str,
        diagram_type: DiagramType = "architecture",
        max_nodes: int = 80,
        max_edges: int = 120,
    ) -> MermaidResponse:
        _repo, nodes, edges, truncated = self._load_graph(
            repo_url, max_nodes, max_edges, diagram_type=diagram_type
        )
        repo_id = repository_id(repo_url)

        if diagram_type == "module_dependencies":
            selected_nodes = [n for n in nodes if n.node_type == "File"]
            node_ids = {n.id for n in selected_nodes}
            selected_edges = [
                e
                for e in edges
                if e.relationship == "IMPORTS" and e.source in node_ids and e.target in node_ids
            ]
        elif diagram_type == "symbols":
            selected_nodes = [n for n in nodes if n.node_type in ("Class", "Function")]
            node_ids = {n.id for n in selected_nodes}
            selected_edges = [
                e
                for e in edges
                if e.relationship in _SYMBOL_EDGE_TYPES
                and e.source in node_ids
                and e.target in node_ids
            ]
        else:
            selected_edges = [
                e for e in edges if e.relationship in _ARCH_EDGE_TYPES
            ]
            connected_ids = {e.source for e in selected_edges} | {e.target for e in selected_edges}
            selected_nodes = (
                [n for n in nodes if n.id in connected_ids]
                if connected_ids
                else [n for n in nodes if n.node_type == "File"]
            )

        if not selected_nodes:
            return MermaidResponse(
                repository_id=repo_id,
                repo_url=repo_url,
                diagram_type=diagram_type,
                status="insufficient_data",
                mermaid="",
                node_count=0,
                edge_count=0,
                truncated=truncated,
                message=f"Insufficient graph data to generate '{diagram_type}' Mermaid diagram.",
            )

        alias_by_id: dict[str, str] = {}
        lines = ["flowchart LR"]
        for idx, node in enumerate(selected_nodes):
            alias = f"n{idx}"
            alias_by_id[node.id] = alias
            safe_label = _escape_mermaid_label(node.label)
            if node.node_type == "File":
                lines.append(f'    {alias}["{safe_label}"]')
            elif node.node_type == "Class":
                lines.append(f'    {alias}[["{safe_label}"]]')
            else:
                lines.append(f'    {alias}("{safe_label}")')

        emitted_edges: set[tuple[str, str, str]] = set()
        for edge in selected_edges:
            src_alias = alias_by_id.get(edge.source)
            dst_alias = alias_by_id.get(edge.target)
            if not src_alias or not dst_alias:
                continue
            key = (src_alias, edge.relationship, dst_alias)
            if key in emitted_edges:
                continue
            emitted_edges.add(key)
            rel_label = _escape_mermaid_label(edge.relationship)
            lines.append(f"    {src_alias} -->|{rel_label}| {dst_alias}")

        return MermaidResponse(
            repository_id=repo_id,
            repo_url=repo_url,
            diagram_type=diagram_type,
            status="ok",
            mermaid="\n".join(lines),
            node_count=len(selected_nodes),
            edge_count=len(emitted_edges),
            truncated=truncated,
        )
