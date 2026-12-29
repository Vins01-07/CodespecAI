import api from "./api";

export const ragApi = {
    /**
     * POST /api/v1/rag/context
     * Body: { repo_url, query, top_k?, graph_depth?, max_context_chars? }
     * Returns HybridRetrievalResponse (structured grounded context, no LLM generation).
     */
    buildContext: async ({ repo_url, query, top_k, graph_depth, max_context_chars }) => {
        const cleanRepoUrl = String(repo_url || "").trim();
        const cleanQuery = String(query || "").trim();

        if (!cleanRepoUrl) {
            throw new Error("A repository URL is required to build grounded context.");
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

        const response = await api.post("/rag/context", payload);
        return response.data;
    },
};

export default ragApi;
