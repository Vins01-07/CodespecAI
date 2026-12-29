import diagramsApi from "./diagramsApi";
import graphApi from "./graphApi";

function mapNodeType(rawType) {
    const normalized = String(rawType || "file").toLowerCase();
    if (["file", "class", "function", "frontend", "service", "database", "cache", "external"].includes(normalized)) {
        return normalized;
    }
    return "service";
}

/**
 * Normalizes backend ArchitectureResponse (or raw { nodes, edges })
 * into the shape expected by ArchitectureGraph and Dependencies views.
 */
export function normalizeGraphData(rawData) {
    if (!rawData) return { nodes: [], edges: [], summary: null, status: "empty", message: null };

    const rawNodes = Array.isArray(rawData.nodes) ? rawData.nodes : [];
    const rawEdges = Array.isArray(rawData.edges) ? rawData.edges : [];

    const nodes = rawNodes.map((node, idx) => {
        const nodeType = node.node_type || node.type || "File";
        const filePath = node.file_path ?? node.file ?? null;
        return {
            ...node,
            id: String(node.id ?? filePath ?? `node-${idx}`),
            label: node.label ?? node.name ?? node.id ?? `Node ${idx + 1}`,
            type: mapNodeType(nodeType),
            node_type: nodeType,
            file: filePath,
            file_path: filePath,
            language: node.language ?? null,
            line_start: node.line_start ?? null,
            line_end: node.line_end ?? null,
            module: filePath ? filePath.split("/").slice(0, -1).join("/") || "(root)" : null,
            metrics:
                node.line_start != null && node.line_end != null
                    ? { lines: `${node.line_start}-${node.line_end}` }
                    : null,
        };
    });

    const edges = rawEdges.map((edge, idx) => ({
        ...edge,
        id: String(edge.id ?? `e-${idx}`),
        source: String(edge.source ?? edge.from_id),
        target: String(edge.target ?? edge.to_id),
        label: edge.relationship ?? edge.label ?? null,
        relationship: edge.relationship ?? edge.label ?? null,
    }));

    return {
        repository_id: rawData.repository_id ?? null,
        repo_url: rawData.repo_url ?? null,
        repo_name: rawData.repo_name ?? null,
        branch: rawData.branch ?? null,
        status: rawData.status ?? (nodes.length > 0 ? "ok" : "empty"),
        summary: rawData.summary ?? null,
        message: rawData.message ?? null,
        nodes,
        edges,
    };
}

export const architectureApi = {
    /**
     * Fetch repository architecture graph via GET /api/v1/diagrams/{repo_url}/architecture.
     */
    getGraph: async (repoUrl, options = {}) => {
        if (!repoUrl) {
            return normalizeGraphData(null);
        }
        const data = await diagramsApi.getArchitecture(repoUrl, options);
        return normalizeGraphData(data);
    },

    /**
     * Fetch file-scoped subgraph via GET /api/v1/graph/{repo_url}/file/{file_path}.
     * Used when inspecting a node that carries a file_path (no /graph/node/:id route exists).
     */
    getNodeDetails: async (nodeOrId, repoUrl) => {
        const node = typeof nodeOrId === "object" && nodeOrId !== null ? nodeOrId : null;
        const filePath = node?.file_path || node?.file;
        if (!repoUrl || !filePath) {
            return node || null;
        }
        const subgraph = await graphApi.getFileSubgraph(repoUrl, filePath);
        return {
            ...node,
            fileSubgraph: subgraph,
        };
    },

    /**
     * Fetch raw graph nodes via GET /api/v1/graph/{repo_url}/nodes.
     */
    getNodes: (repoUrl, options) => graphApi.getNodes(repoUrl, options),

    /**
     * Fetch raw graph edges via GET /api/v1/graph/{repo_url}/edges.
     */
    getEdges: (repoUrl, options) => graphApi.getEdges(repoUrl, options),

    /**
     * Fetch Mermaid diagram via GET /api/v1/diagrams/{repo_url}/mermaid.
     */
    getDiagrams: (repoUrl, options) => diagramsApi.getMermaid(repoUrl, options),
};

export default architectureApi;
