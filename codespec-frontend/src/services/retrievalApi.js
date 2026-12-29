import api from "./api";

export const retrievalApi = {
    /**
     * POST /api/v1/retrieval/search
     * Body: { repo_url, query, top_k?, graph_depth?, max_context_chars? }
     * Returns HybridRetrievalResponse:
     * { repository_id, query_id, items, graph_evidence, truncated, missing_symbols }
     */
    search: async ({ repo_url, query, top_k, graph_depth, max_context_chars }) => {
        const cleanRepoUrl = String(repo_url || "").trim();
        const cleanQuery = String(query || "").trim();

        if (!cleanRepoUrl) {
            throw new Error("A repository URL is required for retrieval search.");
        }
        if (!cleanQuery) {
            return {
                repository_id: "",
                query_id: "",
                items: [],
                graph_evidence: [],
                truncated: false,
                missing_symbols: [],
            };
        }

        const payload = {
            repo_url: cleanRepoUrl,
            query: cleanQuery,
        };
        if (typeof top_k === "number") payload.top_k = top_k;
        if (typeof graph_depth === "number") payload.graph_depth = graph_depth;
        if (typeof max_context_chars === "number") payload.max_context_chars = max_context_chars;

        const response = await api.post("/retrieval/search", payload);
        return response.data;
    },
};

export default retrievalApi;
