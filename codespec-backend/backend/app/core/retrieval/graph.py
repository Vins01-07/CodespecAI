"""Bounded repository-scoped structural expansion from Neo4j seed entities."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from app.core.graph.neo4j_client import get_session
from app.models.retrieval import GraphEvidence, RetrievalGraphPath

logger = logging.getLogger(__name__)
_RELATIONSHIP_TYPES = ("CALLS", "INSTANTIATES", "USES", "EXTENDS", "IMPORTS")


def _record_priority(record: dict[str, Any]) -> tuple[int, str, str, str]:
    """Order graph neighbors so outgoing CALLS rank ahead of other edges."""
    rel = str(record.get("rel_type") or "")
    direction = str(record.get("direction") or "")
    if rel == "CALLS" and direction == "outgoing":
        tier = 0
    elif rel == "CALLS":
        tier = 1
    elif rel in {"INSTANTIATES", "USES", "EXTENDS"}:
        tier = 2
    else:
        tier = 3
    return (
        tier,
        str(record.get("entity_id") or ""),
        str(record.get("source_id") or ""),
        rel,
    )


class GraphRetrievalError(RuntimeError):
    """Raised when Neo4j cannot provide structural retrieval evidence."""


class Neo4jGraphRetriever:
    def __init__(self, session_factory: Callable[[], Any] = get_session) -> None:
        self._session_factory = session_factory

    def find_entities_by_name(
        self, repo_url: str, entity_names: list[str], limit: int = 50
    ) -> list[str]:
        """Return repository-scoped entity IDs whose symbol name matches any candidate."""
        names = list(dict.fromkeys(name.strip() for name in entity_names if name and name.strip()))
        if not repo_url.strip() or not names:
            return []
        result_limit = min(max(limit, 1), 200)
        query = """
            MATCH (node {repo_url: $repo_url})
            WHERE (node:Function OR node:Class)
              AND node.name IN $entity_names
              AND node.id IS NOT NULL
            RETURN node.id AS entity_id
            ORDER BY CASE WHEN node:Function THEN 0 ELSE 1 END, entity_id
            LIMIT $limit
        """
        try:
            with self._session_factory() as session:
                records = list(
                    session.run(
                        query,
                        repo_url=repo_url,
                        entity_names=names,
                        limit=result_limit,
                    )
                )
        except Exception as exc:
            logger.warning("Graph symbol lookup failed (%s)", type(exc).__name__)
            raise GraphRetrievalError("Graph symbol lookup failed") from exc
        return list(
            dict.fromkeys(
                str(record.get("entity_id"))
                for record in records
                if record.get("entity_id")
            )
        )

    def find_component_function_ids(
        self, repo_url: str, component_name: str
    ) -> list[str]:
        """Return a uniquely resolved component and its repository/file-scoped nested functions."""
        resolve_query = """
            MATCH (component:Function {repo_url: $repo_url, name: $component_name})
            WHERE component.id IS NOT NULL
              AND component.file_path IS NOT NULL
              AND component.id = component.file_path + '::' + component.name
            RETURN component.id AS component_id,
                   component.name AS component_name,
                   component.file_path AS file_path
            ORDER BY component.file_path, component.id
            LIMIT $limit
        """
        members_query = """
            MATCH (component:Function {
                repo_url: $repo_url,
                id: $component_id,
                name: $component_name,
                file_path: $file_path
            })
            MATCH (member:Function {
                repo_url: $repo_url,
                file_path: $file_path
            })
            WHERE member.id = $component_id
               OR member.parent_function = $component_name
               OR member.id STARTS WITH ($component_id + '::')
            RETURN member.id AS entity_id
            ORDER BY member.line_start, member.id
        """
        try:
            with self._session_factory() as session:
                components = list(
                    session.run(
                        resolve_query,
                        repo_url=repo_url,
                        component_name=component_name,
                        limit=2,
                    )
                )
                if len(components) != 1:
                    return []
                component = dict(components[0])
                component_id = str(component.get("component_id") or "")
                resolved_name = str(component.get("component_name") or "")
                file_path = str(component.get("file_path") or "")
                if not component_id or not resolved_name or not file_path:
                    return []
                members = list(
                    session.run(
                        members_query,
                        repo_url=repo_url,
                        component_id=component_id,
                        component_name=resolved_name,
                        file_path=file_path,
                    )
                )
        except Exception as exc:
            logger.warning("Graph component lookup failed (%s)", type(exc).__name__)
            raise GraphRetrievalError("Graph component lookup failed") from exc
        return list(
            dict.fromkeys(
                str(record.get("entity_id"))
                for record in members
                if record.get("entity_id")
            )
        )

    def find_descendant_function_ids(
        self, repo_url: str, entity_ids: list[str], limit: int = 100
    ) -> list[str]:
        """Return repository- and file-scoped nested functions belonging to any parent entity."""
        parents = list(dict.fromkeys(eid.strip() for eid in entity_ids if eid and eid.strip()))
        if not repo_url.strip() or not parents:
            return []
        result_limit = min(max(limit, 1), 200)
        query = """
            MATCH (parent:Function {repo_url: $repo_url})
            WHERE parent.id IN $parent_ids
              AND parent.file_path IS NOT NULL
            MATCH (member:Function {
                repo_url: $repo_url,
                file_path: parent.file_path
            })
            WHERE member.id = parent.id
               OR member.id STARTS WITH (parent.id + '::')
            RETURN DISTINCT member.id AS entity_id,
                            member.line_start AS line_start
            ORDER BY member.line_start, entity_id
            LIMIT $limit
        """
        try:
            with self._session_factory() as session:
                records = list(
                    session.run(
                        query,
                        repo_url=repo_url,
                        parent_ids=parents,
                        limit=result_limit,
                    )
                )
        except Exception as exc:
            logger.warning("Graph descendant lookup failed (%s)", type(exc).__name__)
            raise GraphRetrievalError("Graph descendant lookup failed") from exc
        return list(
            dict.fromkeys(
                str(record.get("entity_id"))
                for record in records
                if record.get("entity_id")
            )
        )

    def get_entity_metadata(
        self, repo_url: str, entity_ids: list[str]
    ) -> list[dict[str, Any]]:
        """Return repository-scoped metadata (range, parent_function) for exact entity IDs."""
        targets = list(dict.fromkeys(eid.strip() for eid in entity_ids if eid and eid.strip()))
        if not repo_url.strip() or not targets:
            return []
        query = """
            MATCH (node {repo_url: $repo_url})
            WHERE (node:Function OR node:Class)
              AND node.id IN $entity_ids
            RETURN node.id AS entity_id,
                   node.name AS entity_name,
                   labels(node)[0] AS entity_kind,
                   node.file_path AS file_path,
                   node.line_start AS line_start,
                   node.line_end AS line_end,
                   node.parent_function AS parent_function
            ORDER BY node.file_path, node.line_start, node.id
        """
        try:
            with self._session_factory() as session:
                records = list(
                    session.run(
                        query,
                        repo_url=repo_url,
                        entity_ids=targets,
                    )
                )
        except Exception as exc:
            logger.warning("Graph entity metadata lookup failed (%s)", type(exc).__name__)
            raise GraphRetrievalError("Graph entity metadata lookup failed") from exc
        return [dict(record) for record in records if record.get("entity_id")]

    def expand(
        self,
        repo_url: str,
        seed_entity_ids: list[str],
        depth: int = 1,
        limit: int = 100,
        relationship_types: tuple[str, ...] | list[str] | None = None,
        direction: str | None = None,
    ) -> list[GraphEvidence]:
        depth_limit = min(max(depth, 0), 6)
        result_limit = min(max(limit, 1), 500)
        if relationship_types is None:
            active_relationship_types = list(_RELATIONSHIP_TYPES)
        else:
            active_relationship_types = list(
                dict.fromkeys(
                    rel for rel in relationship_types if rel in _RELATIONSHIP_TYPES
                )
            )
        active_direction = direction if direction in {"outgoing", "incoming"} else None
        frontier = list(dict.fromkeys(entity_id for entity_id in seed_entity_ids if entity_id))
        seed_set = set(frontier)
        scheduled_entities = set(frontier)
        paths: dict[str, tuple[list[str], list[str], list[str]]] = {
            entity_id: ([entity_id], [], []) for entity_id in frontier
        }
        emitted_paths: set[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = set()
        evidence: list[GraphEvidence] = []
        if not frontier or depth_limit == 0 or not active_relationship_types:
            return evidence

        direction_clause = ""
        if active_direction == "outgoing":
            direction_clause = "\n              AND startNode(rel) = source"
        elif active_direction == "incoming":
            direction_clause = "\n              AND endNode(rel) = source"

        query = f"""
            MATCH (source {{repo_url: $repo_url}})
            WHERE coalesce(source.id, source.path) IN $source_ids
            MATCH (source)-[rel]-(neighbor)
            WHERE type(rel) IN $relationship_types
              AND neighbor.repo_url = $repo_url{direction_clause}
            RETURN coalesce(source.id, source.path) AS source_id,
                   coalesce(neighbor.id, neighbor.path) AS entity_id,
                   labels(neighbor)[0] AS entity_kind,
                   neighbor.name AS entity_name,
                   coalesce(neighbor.file_path, neighbor.path) AS file_path,
                   neighbor.line_start AS line_start,
                   neighbor.line_end AS line_end,
                   type(rel) AS rel_type,
                   CASE WHEN startNode(rel) = source
                        THEN 'outgoing' ELSE 'incoming' END AS direction
              ORDER BY CASE
                         WHEN type(rel) = 'CALLS' AND startNode(rel) = source THEN 0
                         WHEN type(rel) = 'CALLS' THEN 1
                         WHEN type(rel) IN ['INSTANTIATES', 'USES', 'EXTENDS'] THEN 2
                         ELSE 3
                       END,
                       entity_id, source_id, rel_type
              LIMIT $limit
        """
        try:
            with self._session_factory() as session:
                for current_depth in range(1, depth_limit + 1):
                    if not frontier or len(evidence) >= result_limit:
                        break
                    records = list(
                        session.run(
                            query,
                            repo_url=repo_url,
                            source_ids=frontier,
                            relationship_types=active_relationship_types,
                            limit=max(result_limit - len(evidence), 1),
                        )
                    )
                    records.sort(key=_record_priority)
                    next_frontier: list[str] = []
                    for record in records:
                        values = dict(record)
                        edge_direction = str(values.get("direction") or "")
                        if active_direction is not None and edge_direction != active_direction:
                            continue
                        entity_id = str(values.get("entity_id") or "")
                        source_id = str(values.get("source_id") or "")
                        if not entity_id or source_id not in paths:
                            continue
                        parent_entities, parent_relationships, parent_directions = paths[source_id]
                        if entity_id in parent_entities:
                            continue
                        entity_path = parent_entities + [entity_id]
                        relationships = parent_relationships + [str(values["rel_type"])]
                        directions = parent_directions + [edge_direction]
                        path_key = (
                            tuple(entity_path),
                            tuple(relationships),
                            tuple(directions),
                        )
                        if path_key in emitted_paths:
                            continue
                        emitted_paths.add(path_key)
                        if entity_id not in seed_set and entity_id not in scheduled_entities:
                            paths[entity_id] = (entity_path, relationships, directions)
                            scheduled_entities.add(entity_id)
                            next_frontier.append(entity_id)
                        evidence.append(
                            GraphEvidence(
                                entity_id=entity_id,
                                entity_kind=str(values.get("entity_kind") or "Unknown"),
                                entity_name=values.get("entity_name"),
                                file_path=values.get("file_path"),
                                line_start=values.get("line_start"),
                                line_end=values.get("line_end"),
                                rank=len(evidence) + 1,
                                path=RetrievalGraphPath(
                                    entity_ids=entity_path,
                                    relationships=relationships,
                                    directions=directions,
                                    depth=current_depth,
                                ),
                            )
                        )
                        if len(evidence) >= result_limit:
                            break
                    frontier = next_frontier
        except Exception as exc:
            logger.warning("Graph retrieval failed (%s)", type(exc).__name__)
            raise GraphRetrievalError("Graph retrieval failed") from exc
        return evidence