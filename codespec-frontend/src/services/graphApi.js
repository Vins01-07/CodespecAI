import api, { encodePathSegment, encodeRepoUrl } from "./api";

export const graphApi = {
    /**
     * GET /api/v1/graph/{repo_url}/nodes
     * Returns Array<{ file_path, language, node_type, id, name, line_start, line_end, docstring }>
     */
    getNodes: async (repoUrl, { skip = 0, limit = 500 } = {}) => {
        const encodedRepo = encodeRepoUrl(repoUrl);
        const response = await api.get(`/graph/${encodedRepo}/nodes`, {
            params: { skip, limit },
        });
        return Array.isArray(response.data) ? response.data : [];
    },

    /**
     * GET /api/v1/graph/{repo_url}/edges
     * Returns Array<{ from_type, from_id, from_name, from_path, relationship, to_type, to_id, to_name, to_path }>
     */
    getEdges: async (repoUrl, { skip = 0, limit = 1000 } = {}) => {
        const encodedRepo = encodeRepoUrl(repoUrl);
        const response = await api.get(`/graph/${encodedRepo}/edges`, {
            params: { skip, limit },
        });
        return Array.isArray(response.data) ? response.data : [];
    },

    /**
     * GET /api/v1/graph/{repo_url}/file/{file_path}
     * Returns { nodes: Array<{ type, id, name, line_start, line_end, docstring }>, edges: Array<{ from_id, from_name, relationship, to_id, to_name }> }
     */
    getFileSubgraph: async (repoUrl, filePath) => {
        const encodedRepo = encodeRepoUrl(repoUrl);
        const encodedFile = encodePathSegment(filePath, "file path");
        const response = await api.get(`/graph/${encodedRepo}/file/${encodedFile}`);
        return response.data;
    },
};

export default graphApi;
