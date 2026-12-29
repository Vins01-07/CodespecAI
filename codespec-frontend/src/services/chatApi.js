import api from "./api";

export const chatApi = {
    /**
     * POST /api/v1/chat/ask
     * Body: { repository_url, question, top_k?, graph_depth? }
     * Returns ChatAskResponse:
     * { answer, sources: [{ file_path, symbols, start_line, end_line }], retrieval: { qdrant_results, neo4j_results }, model, complete, completion_reason, eval_count }
     *
     * Explicitly preserves HTTP 501 responses without fabricating LLM answers.
     */
    ask: async ({ repository_url, question, top_k, graph_depth }) => {
        const cleanRepoUrl = String(repository_url || "").trim();
        const cleanQuestion = String(question || "").trim();

        if (!cleanRepoUrl) {
            throw new Error("Please select an ingested repository before asking a question.");
        }
        if (!cleanQuestion) {
            throw new Error("Please enter a question.");
        }

        const payload = {
            repository_url: cleanRepoUrl,
            question: cleanQuestion,
        };
        if (typeof top_k === "number") payload.top_k = top_k;
        if (typeof graph_depth === "number") payload.graph_depth = graph_depth;

        try {
            const response = await api.post("/chat/ask", payload);
            return response.data;
        } catch (error) {
            if (error?.response?.status === 501) {
                const detail = error.response.data;
                return {
                    notImplemented: true,
                    status: 501,
                    module: detail?.module || null,
                    message:
                        detail?.detail ||
                        detail?.message ||
                        (detail?.module
                            ? `${detail.module} is not implemented (HTTP 501).`
                            : "Chat generation endpoint returned HTTP 501 (Not Implemented)."),
                };
            }
            throw error;
        }
    },

    /**
     * POST /api/v1/chat/sync-docs?repo_url=<repoUrl>
     * Currently returns HTTP 501 (Module 3 — Active Documentation Sync).
     */
    syncDocs: async (repoUrl) => {
        const cleanRepoUrl = String(repoUrl || "").trim();
        if (!cleanRepoUrl) {
            throw new Error("A repository URL is required to sync documentation.");
        }

        try {
            const response = await api.post("/chat/sync-docs", null, {
                params: { repo_url: cleanRepoUrl },
            });
            return response.data;
        } catch (error) {
            if (error?.response?.status === 501) {
                const detail = error.response.data;
                return {
                    notImplemented: true,
                    status: detail?.status || "not_implemented",
                    statusCode: 501,
                    module: detail?.module || "Module 3 — Active Documentation Sync",
                    message:
                        detail?.detail ||
                        detail?.message ||
                        `${detail?.module || "Documentation sync"} is not implemented (HTTP 501).`,
                };
            }
            throw error;
        }
    },
};

export default chatApi;
