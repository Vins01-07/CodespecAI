import retrievalApi from "./retrievalApi";

function mapContextItem(item) {
    const filePath = item.file_path || "";
    const modulePath = filePath.includes("/")
        ? filePath.split("/").slice(0, -1).join("/")
        : "(root)";

    return {
        ...item,
        id: item.chunk_id || item.entity_id,
        type: item.entity_type || "symbol",
        name: item.entity_name || item.entity_id,
        file: filePath,
        line: item.start_line ?? null,
        endLine: item.end_line ?? null,
        module: modulePath,
        language: item.language || "text",
        snippet: item.text || "",
        relevance:
            typeof item.semantic_score === "number"
                ? item.semantic_score
                : typeof item.fusion_score === "number"
                ? item.fusion_score
                : null,
    };
}

export const searchApi = {
    /**
     * Hybrid semantic + graph search via POST /api/v1/retrieval/search.
     */
    search: async (query, repoUrl, options = {}) => {
        const trimmedQuery = String(query || "").trim();
        if (!trimmedQuery) {
            return {
                query: "",
                results: [],
                items: [],
                graph_evidence: [],
                truncated: false,
                missing_symbols: [],
                total: 0,
            };
        }

        const data = await retrievalApi.search({
            repo_url: repoUrl,
            query: trimmedQuery,
            top_k: options.top_k,
            graph_depth: options.graph_depth,
            max_context_chars: options.max_context_chars,
        });

        const rawItems = Array.isArray(data?.items) ? data.items : [];
        const results = rawItems.map(mapContextItem);

        return {
            ...data,
            query: trimmedQuery,
            results,
            items: rawItems,
            graph_evidence: Array.isArray(data?.graph_evidence) ? data.graph_evidence : [],
            truncated: Boolean(data?.truncated),
            missing_symbols: Array.isArray(data?.missing_symbols) ? data.missing_symbols : [],
            total: results.length,
        };
    },
};

export default searchApi;
