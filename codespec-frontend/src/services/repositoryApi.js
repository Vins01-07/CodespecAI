import api, { encodePathSegment } from "./api";
import { normalizePipelineTask, resolveRepositoryPipeline } from "../store/repositoryPipeline";

export function normalizeRepository(raw) {
    if (!raw || !raw.url) return null;
    const isZip = raw.url.startsWith("zip://") || raw.url.startsWith("local://");
    const fileCount = typeof raw.file_count === "number" ? raw.file_count : 0;
    const pipeline = raw.pipeline
        ? {
              graph: normalizePipelineTask(raw.pipeline.graph),
              semantic: normalizePipelineTask(raw.pipeline.semantic),
              semanticTaskId: raw.pipeline.semantic_task_id || null,
              semanticError: raw.pipeline.semantic_error || null,
          }
        : null;
    const pipelineStatus = resolveRepositoryPipeline(pipeline);
    const status =
        pipelineStatus.key === "fully_ready"
            ? "Ready"
            : ["cloning", "graph_ingestion", "semantic_indexing"].includes(pipelineStatus.key)
            ? "Processing"
            : pipelineStatus.label;

    return {
        id: raw.url,
        url: raw.url,
        name: raw.name || raw.url,
        branch: raw.branch || "main",
        file_count: fileCount,
        provider: isZip ? "zip" : "github",
        pipeline,
        pipelineStatus: pipelineStatus.key,
        pipelineLabel: pipelineStatus.label,
        status,
        lastIndexed: raw.lastIndexed || pipelineStatus.label,
        metrics: {
            files: fileCount,
            services: null,
            apis: null,
            functions: null,
            dependencies: null,
        },
    };
}

export const repositoryApi = {
    /**
     * GET /api/v1/repos/
     * Returns list of { url, name, branch, file_count } from Neo4j.
     */
    getRepositories: async () => {
        const response = await api.get("/repos/");
        return Array.isArray(response.data) ? response.data : [];
    },

    /**
     * POST /api/v1/repos/ingest/git
     * Body: { repo_url, branch? } -> IngestTaskResponse { task_id, status, message? }
     */
    ingestGitRepository: async ({ repo_url, branch = "main" }) => {
        const payload = { repo_url: String(repo_url || "").trim() };
        if (branch && String(branch).trim()) {
            payload.branch = String(branch).trim();
        }
        const response = await api.post("/repos/ingest/git", payload);
        return response.data;
    },

    /**
     * POST /api/v1/repos/ingest/zip?repo_name=<name>
     * Multipart form field: file -> IngestTaskResponse { task_id, status, message? }
     */
    ingestZipRepository: async ({ repoName, file }) => {
        const formData = new FormData();
        formData.append("file", file);

        const response = await api.post("/repos/ingest/zip", formData, {
            params: { repo_name: repoName },
            headers: {
                "Content-Type": "multipart/form-data",
            },
        });
        return response.data;
    },

    /**
     * POST /api/v1/repos/index (HTTP 202)
     * Body: { repo_url } -> IngestTaskResponse { task_id, status, message? }
     */
    indexRepository: async (repoUrl) => {
        const response = await api.post("/repos/index", {
            repo_url: String(repoUrl || "").trim(),
        });
        return response.data;
    },

    /**
     * GET /api/v1/repos/task/{task_id}
     * Returns TaskStatusResponse.
     */
    getTaskStatus: async (taskId) => {
        const encodedTaskId = encodePathSegment(taskId, "task ID");
        const response = await api.get(`/repos/task/${encodedTaskId}`);
        return response.data;
    },
};

export default repositoryApi;
