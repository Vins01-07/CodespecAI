import api from "./api";

function entityLabel(entity) {
    if (!entity) return "Unknown";
    return entity.name || entity.id || "Unknown";
}

/**
 * Normalizes backend ImpactAnalysisResponse:
 * { repository_id, root, direct_dependencies, transitive_dependencies, affected_dependents, max_depth, truncated }
 * into fields consumed cleanly by ImpactResult and ImpactGraph without fabricating fake risk scores.
 */
export function normalizeImpactResponse(data, meta = {}) {
    if (!data || !data.root) {
        return null;
    }

    const root = data.root;
    const directDeps = Array.isArray(data.direct_dependencies) ? data.direct_dependencies : [];
    const transitiveDeps = Array.isArray(data.transitive_dependencies) ? data.transitive_dependencies : [];
    const affectedDependents = Array.isArray(data.affected_dependents) ? data.affected_dependents : [];

    const toAffectedItem = (entry, impactType) => ({
        id: entry.entity?.id,
        name: entityLabel(entry.entity),
        type: entry.entity?.kind || "entity",
        impact_type: impactType,
        depth: entry.depth,
        file: entry.entity?.file_path || null,
        line_start: entry.entity?.line_start ?? null,
        line_end: entry.entity?.line_end ?? null,
        relationship_path: Array.isArray(entry.relationship_path) ? entry.relationship_path : [],
        entity_path: Array.isArray(entry.entity_path) ? entry.entity_path : [],
        reason:
            Array.isArray(entry.relationship_path) && entry.relationship_path.length > 0
                ? `Depth ${entry.depth} via ${entry.relationship_path.join(" → ")}`
                : `Depth ${entry.depth}`,
    });

    const affectedItems = [
        ...affectedDependents.map((entry) => toAffectedItem(entry, "dependent")),
        ...directDeps.map((entry) => toAffectedItem(entry, "direct")),
        ...transitiveDeps.map((entry) => toAffectedItem(entry, "indirect")),
    ];

    const nodesById = new Map();
    nodesById.set(root.id, {
        id: root.id,
        label: entityLabel(root),
        type: root.kind || meta.entity_kind || "entity",
        file: root.file_path || null,
        isTarget: true,
        impact_type: "target",
    });

    const addNodeFromEntry = (entry, impactType) => {
        const entity = entry.entity;
        if (!entity?.id || nodesById.has(entity.id)) return;
        nodesById.set(entity.id, {
            id: entity.id,
            label: entityLabel(entity),
            type: entity.kind || "entity",
            file: entity.file_path || null,
            impact_type: impactType,
            depth: entry.depth,
        });
    };

    directDeps.forEach((entry) => addNodeFromEntry(entry, "direct"));
    transitiveDeps.forEach((entry) => addNodeFromEntry(entry, "indirect"));
    affectedDependents.forEach((entry) => addNodeFromEntry(entry, "dependent"));

    const edgeSet = new Set();
    const edges = [];

    const addEdge = (source, target, label, impactType) => {
        if (!source || !target || source === target) return;
        const key = `${source}->${target}:${label || ""}`;
        if (edgeSet.has(key)) return;
        edgeSet.add(key);
        edges.push({
            id: `e-${edges.length}`,
            source,
            target,
            label: label || null,
            impact_type: impactType,
        });
    };

    const connectPath = (entry, impactType) => {
        const pathIds = Array.isArray(entry.entity_path) ? entry.entity_path : [];
        const rels = Array.isArray(entry.relationship_path) ? entry.relationship_path : [];
        if (pathIds.length >= 2) {
            for (let i = 0; i < pathIds.length - 1; i++) {
                const a = pathIds[i];
                const b = pathIds[i + 1];
                if (nodesById.has(a) && nodesById.has(b)) {
                    const isDependent = impactType === "dependent";
                    addEdge(isDependent ? b : a, isDependent ? a : b, rels[i] || null, impactType);
                }
            }
        } else if (entry.entity?.id) {
            const label = rels[rels.length - 1] || null;
            if (impactType === "dependent") {
                addEdge(entry.entity.id, root.id, label, impactType);
            } else {
                addEdge(root.id, entry.entity.id, label, impactType);
            }
        }
    };

    directDeps.forEach((entry) => connectPath(entry, "direct"));
    transitiveDeps.forEach((entry) => connectPath(entry, "indirect"));
    affectedDependents.forEach((entry) => connectPath(entry, "dependent"));

    return {
        ...data,
        target: root.id,
        entity_kind: root.kind,
        blast_radius: {
            direct_dependencies: directDeps.length,
            transitive_dependencies: transitiveDeps.length,
            affected_dependents: affectedDependents.length,
            max_depth: data.max_depth,
            truncated: Boolean(data.truncated),
        },
        affected_items: affectedItems,
        graph: {
            nodes: Array.from(nodesById.values()),
            edges,
        },
    };
}

export const impactApi = {
    /**
     * POST /api/v1/impact/analyze
     * Body: { repo_url, entity_kind: "function" | "class" | "file", entity_id, max_depth?, limit? }
     */
    analyzeImpact: async ({
        repo_url,
        entity_kind,
        entity_id,
        max_depth,
        limit,
    }) => {
        const cleanRepoUrl = String(repo_url || "").trim();
        const cleanEntityId = String(entity_id || "").trim();
        const cleanKind = String(entity_kind || "function").trim().toLowerCase();

        if (!cleanRepoUrl) {
            throw new Error("A repository URL is required for impact analysis.");
        }
        if (!cleanEntityId) {
            throw new Error("An entity ID is required for impact analysis.");
        }

        const payload = {
            repo_url: cleanRepoUrl,
            entity_kind: cleanKind,
            entity_id: cleanEntityId,
        };
        if (typeof max_depth === "number" && !Number.isNaN(max_depth)) {
            payload.max_depth = max_depth;
        }
        if (typeof limit === "number" && !Number.isNaN(limit)) {
            payload.limit = limit;
        }

        const response = await api.post("/impact/analyze", payload);
        return normalizeImpactResponse(response.data, payload);
    },
};

export default impactApi;
