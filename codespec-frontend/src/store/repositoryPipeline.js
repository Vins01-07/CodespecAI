const ACTIVE_TASK_STATUSES = new Set(["PENDING", "STARTED", "RETRY"]);
const RUNNING_TASK_STATUSES = new Set(["STARTED", "RETRY"]);

export function normalizePipelineTask(task) {
    if (!task) return null;
    return {
        taskId: task.task_id || task.taskId || null,
        taskName: task.task_name || task.taskName || null,
        status: (task.status || "PENDING").toUpperCase(),
        result: task.result ?? null,
        resultStatus: task.result_status ?? task.resultStatus ?? task.result?.status ?? null,
        error: task.error ?? null,
        retryCount: task.retry_count ?? task.retryCount ?? null,
        filesScanned: task.files_scanned ?? task.filesScanned ?? null,
        filesIndexed: task.files_indexed ?? task.filesIndexed ?? null,
        chunksIndexed: task.chunks_indexed ?? task.chunksIndexed ?? null,
        failedFiles: task.failed_files ?? task.failedFiles ?? null,
        updatedAt: task.updated_at ?? task.updatedAt ?? null,
        completedAt: task.completed_at ?? task.completedAt ?? null,
    };
}

export function resolveRepositoryPipeline(pipeline) {
    const graph = normalizePipelineTask(pipeline?.graph);
    const semantic = normalizePipelineTask(pipeline?.semantic);

    if (
        ["FAILURE", "REVOKED"].includes(graph?.status) ||
        ["FAILURE", "REVOKED"].includes(semantic?.status) ||
        pipeline?.semantic_error ||
        pipeline?.semanticError ||
        (semantic?.status === "SUCCESS" &&
            (semantic.failedFiles > 0 || semantic.resultStatus === "partial"))
    ) {
        return { key: "failed", label: "Failed", graph, semantic };
    }

    if (graph && ACTIVE_TASK_STATUSES.has(graph.status)) {
        return graph.filesScanned > 0 || graph.taskName === "codespec.ingest_zip_repo"
            ? { key: "graph_ingestion", label: "Graph ingestion", graph, semantic }
            : { key: "cloning", label: "Cloning", graph, semantic };
    }

    if (graph?.status === "SUCCESS" && semantic?.status === "SUCCESS") {
        return { key: "fully_ready", label: "Fully ready", graph, semantic };
    }

    if (semantic && RUNNING_TASK_STATUSES.has(semantic.status)) {
        return { key: "semantic_indexing", label: "Semantic indexing", graph, semantic };
    }

    return { key: "graph_ready", label: "Graph ready", graph, semantic };
}
