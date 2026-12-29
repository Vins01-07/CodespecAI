import api, { encodeRepoUrl } from "./api";

export const diagramsApi = {
    /**
     * GET /api/v1/diagrams/{repo_url}/architecture
     * Returns ArchitectureResponse:
     * { repository_id, repo_url, repo_name, branch, status, summary, nodes, edges, message }
     */
    getArchitecture: async (repoUrl, { maxNodes = 200, maxEdges = 400 } = {}) => {
        const encodedRepo = encodeRepoUrl(repoUrl);
        const response = await api.get(`/diagrams/${encodedRepo}/architecture`, {
            params: {
                max_nodes: maxNodes,
                max_edges: maxEdges,
            },
        });
        return response.data;
    },

    /**
     * GET /api/v1/diagrams/{repo_url}/mermaid
     * Returns MermaidResponse:
     * { repository_id, repo_url, diagram_type, status, mermaid, node_count, edge_count, truncated, message }
     */
    getMermaid: async (
        repoUrl,
        { diagramType = "architecture", maxNodes = 80, maxEdges = 120 } = {}
    ) => {
        const encodedRepo = encodeRepoUrl(repoUrl);
        const response = await api.get(`/diagrams/${encodedRepo}/mermaid`, {
            params: {
                diagram_type: diagramType,
                max_nodes: maxNodes,
                max_edges: maxEdges,
            },
        });
        return response.data;
    },
};

export default diagramsApi;
