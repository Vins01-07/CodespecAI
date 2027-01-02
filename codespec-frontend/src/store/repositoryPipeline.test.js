import assert from "node:assert/strict";
import test from "node:test";
import { normalizePipelineTask, resolveRepositoryPipeline } from "./repositoryPipeline.js";

test("pipeline status distinguishes cloning from graph ingestion", () => {
    assert.equal(
        resolveRepositoryPipeline({ graph: { status: "STARTED", files_scanned: 0 } }).label,
        "Cloning"
    );
    assert.equal(
        resolveRepositoryPipeline({ graph: { status: "RETRY", files_scanned: 12 } }).label,
        "Graph ingestion"
    );
    assert.equal(
        resolveRepositoryPipeline({
            graph: { status: "PENDING", task_name: "codespec.ingest_zip_repo" },
        }).label,
        "Graph ingestion"
    );
});

test("graph completion alone never means fully ready", () => {
    assert.equal(resolveRepositoryPipeline({ graph: { status: "SUCCESS" } }).label, "Graph ready");
    assert.equal(
        resolveRepositoryPipeline({
            graph: { status: "SUCCESS" },
            semantic: { status: "PENDING" },
        }).label,
        "Graph ready"
    );
    assert.equal(
        resolveRepositoryPipeline({
            graph: { status: "SUCCESS" },
            semantic: { status: "STARTED" },
        }).label,
        "Semantic indexing"
    );
});

test("semantic failure and partial indexing are not reported as ready", () => {
    assert.equal(
        resolveRepositoryPipeline({
            graph: { status: "SUCCESS" },
            semantic: { status: "FAILURE", error: "embedding unavailable" },
        }).label,
        "Failed"
    );
    assert.equal(
        resolveRepositoryPipeline({
            graph: { status: "SUCCESS" },
            semantic: { status: "SUCCESS", result_status: "partial", failed_files: 1 },
        }).label,
        "Failed"
    );
});

test("both successful phases are required for full readiness", () => {
    const status = resolveRepositoryPipeline({
        graph: { task_id: "graph-id", status: "SUCCESS" },
        semantic: { task_id: "index-id", status: "SUCCESS", result_status: "complete" },
    });

    assert.equal(status.label, "Fully ready");
    assert.equal(status.graph.taskId, "graph-id");
    assert.equal(status.semantic.taskId, "index-id");
});

test("pipeline task snapshots retain retry and failure progress fields", () => {
    const task = normalizePipelineTask({
        task_id: "index-id",
        task_name: "codespec.index_repository",
        status: "RETRY",
        retry_count: 2,
        files_scanned: 10,
        files_indexed: 7,
        error: "temporary embedding outage",
    });

    assert.equal(task.taskId, "index-id");
    assert.equal(task.status, "RETRY");
    assert.equal(task.retryCount, 2);
    assert.equal(task.filesIndexed, 7);
    assert.equal(task.error, "temporary embedding outage");
});
