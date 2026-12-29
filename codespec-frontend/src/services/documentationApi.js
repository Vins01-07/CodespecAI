import chatApi from "./chatApi";

/**
 * Documentation service aligned with verified backend routes.
 * Note: Only POST /api/v1/chat/sync-docs exists (currently HTTP 501 — Module 3).
 * No /api/v1/documentation/* or /api/v1/graph/export routes exist in the backend.
 */
export const documentationApi = {
    getDocumentation: async () => ({
        items: [],
        total: 0,
        notImplemented: true,
        message: "Documentation index endpoints are not implemented in the backend.",
    }),

    getDocumentationById: async () => null,

    getDocumentationAlerts: async () => ({
        alerts: [],
        total: 0,
        notImplemented: true,
        message: "Documentation drift alert endpoints are not implemented in the backend.",
    }),

    getUpdateSuggestions: async () => ({
        suggestions: [],
        total: 0,
        notImplemented: true,
        message: "Documentation update suggestion endpoints are not implemented in the backend.",
    }),

    /**
     * Trigger documentation sync via POST /api/v1/chat/sync-docs.
     * Surfaces HTTP 501 explicitly without simulating success.
     */
    syncDocumentation: async (repoUrl) => {
        if (!repoUrl) {
            return {
                notImplemented: true,
                status: "missing_repo",
                message: "Select an ingested repository before triggering documentation sync.",
            };
        }
        return chatApi.syncDocs(repoUrl);
    },
};

export default documentationApi;
