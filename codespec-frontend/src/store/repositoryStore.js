import { create } from "zustand";
import repositoryApi, { normalizeRepository } from "../services/repositoryApi";
import { getApiErrorMessage } from "../services/api";
import { normalizePipelineTask, resolveRepositoryPipeline } from "./repositoryPipeline";

const TERMINAL_STATUSES = new Set(["SUCCESS", "FAILURE", "REVOKED"]);
const POLL_INTERVAL_MS = 2000;

// Separate timer registries so graph ingestion and semantic indexing polling never interfere.
const ingestionTimers = new Map();
const indexingTimers = new Map();

function clearTimer(timerMap, key) {
    const existing = timerMap.get(key);
    if (existing) {
        clearTimeout(existing);
        timerMap.delete(key);
    }
}

function mapTaskSnapshot(data, fallbackTaskId, fallbackRepoUrl) {
    return {
        ...normalizePipelineTask(data),
        taskId: data?.task_id || fallbackTaskId,
        repoUrl: data?.repo_url || fallbackRepoUrl || null,
        taskName: data?.task_name ?? null,
        failedFileDetails: Array.isArray(data?.failed_file_details)
            ? data.failed_file_details
            : null,
        createdAt: data?.created_at ?? null,
        startedAt: data?.started_at ?? null,
    };
}

function withPipelineTask(repository, stage, task) {
    const pipeline = {
        ...(repository.pipeline || {}),
        [stage]: task,
    };
    const resolved = resolveRepositoryPipeline(pipeline);
    const status =
        resolved.key === "fully_ready"
            ? "Ready"
            : ["cloning", "graph_ingestion", "semantic_indexing"].includes(resolved.key)
            ? "Processing"
            : resolved.label;
    return {
        ...repository,
        pipeline,
        pipelineStatus: resolved.key,
        pipelineLabel: resolved.label,
        status,
        lastIndexed: resolved.label,
    };
}

export const useRepositoryStore = create((set, get) => ({
    activeRepository: null,
    repositories: [],
    isLoading: false,
    error: null,
    hasLoaded: false,

    // Independent task maps keyed by repository URL (or pending upload key for ZIP before canonical URL exists)
    ingestionTasks: {},
    indexingTasks: {},

    setActiveRepository: (repo) => set({ activeRepository: repo }),

    fetchRepositories: async () => {
        set({ isLoading: true, error: null });
        try {
            const rawRepos = await repositoryApi.getRepositories();
            const normalized = rawRepos.map(normalizeRepository).filter(Boolean);

            set((state) => {
                // Preserve in-flight pending/processing local placeholders not yet persisted in Neo4j
                const remoteUrls = new Set(normalized.map((r) => r.url));
                const inFlightLocal = state.repositories.filter((r) => {
                    if (remoteUrls.has(r.url)) return false;
                    const task = state.ingestionTasks[r.url];
                    return task && !TERMINAL_STATUSES.has(task.status);
                });
                const combined = [...inFlightLocal, ...normalized];

                const prevActive = state.activeRepository;
                let nextActive = null;
                if (prevActive) {
                    nextActive =
                        combined.find((r) => r.url === prevActive.url || r.id === prevActive.id) ||
                        null;
                }
                if (!nextActive && normalized.length > 0) {
                    nextActive = normalized[0];
                } else if (!nextActive && combined.length > 0) {
                    nextActive = combined[0];
                }

                return {
                    repositories: combined,
                    activeRepository: nextActive,
                    isLoading: false,
                    hasLoaded: true,
                    error: null,
                };
            });

            normalized.forEach((repository) => {
                const graphTask = repository.pipeline?.graph;
                const semanticTask = repository.pipeline?.semantic;
                if (graphTask?.taskId && !TERMINAL_STATUSES.has(graphTask.status)) {
                    get().startIngestionPolling(graphTask.taskId, repository.url);
                }
                if (
                    semanticTask?.taskId &&
                    !TERMINAL_STATUSES.has(semanticTask.status)
                ) {
                    get().startIndexingPolling(semanticTask.taskId, repository.url);
                }
            });
            return normalized;
        } catch (err) {
            set({
                isLoading: false,
                hasLoaded: true,
                error: getApiErrorMessage(err, "Failed to load repositories from backend."),
            });
            return [];
        }
    },

    addRepository: (newRepo) =>
        set((state) => ({
            repositories: [
                newRepo,
                ...state.repositories.filter((r) => r.url !== newRepo.url),
            ],
            activeRepository:
                newRepo.status === "Ready" || !state.activeRepository
                    ? newRepo
                    : state.activeRepository,
        })),

    stopIngestionPolling: (repoKey) => {
        clearTimer(ingestionTimers, repoKey);
    },

    stopIndexingPolling: (repoKey) => {
        clearTimer(indexingTimers, repoKey);
    },

    startIngestionPolling: (taskId, repoKey) => {
        if (!taskId || !repoKey) return;
        clearTimer(ingestionTimers, repoKey);

        set((state) => ({
            ingestionTasks: {
                ...state.ingestionTasks,
                [repoKey]: mapTaskSnapshot(
                    { task_id: taskId, status: "PENDING", repo_url: repoKey },
                    taskId,
                    repoKey
                ),
            },
        }));

        const poll = async () => {
            try {
                const data = await repositoryApi.getTaskStatus(taskId);
                const snapshot = mapTaskSnapshot(data, taskId, repoKey);

                set((state) => {
                    const nextTasks = {
                        ...state.ingestionTasks,
                        [repoKey]: snapshot,
                    };

                    let nextActivity = `Ingestion task ${snapshot.status}`;
                    const nextRepos = state.repositories.map((repository) => {
                        if (repository.id !== repoKey && repository.url !== repoKey) {
                            return repository;
                        }
                        const pipeline = {
                            ...(repository.pipeline || {}),
                            graph: snapshot,
                        };
                        const childTaskId = snapshot.result?.semantic_index_task_id;
                        if (childTaskId) {
                            pipeline.semantic = normalizePipelineTask({
                                task_id: childTaskId,
                                status: "PENDING",
                            });
                        } else if (snapshot.result?.semantic_index_error) {
                            pipeline.semanticError = snapshot.result.semantic_index_error;
                        }
                        const resolved = resolveRepositoryPipeline(pipeline);
                        nextActivity = resolved.label;
                        const repositoryStatus =
                            resolved.key === "fully_ready"
                                ? "Ready"
                                : ["cloning", "graph_ingestion", "semantic_indexing"].includes(
                                      resolved.key
                                  )
                                ? "Processing"
                                : resolved.label;
                        return {
                            ...repository,
                            pipeline,
                            pipelineStatus: resolved.key,
                            pipelineLabel: resolved.label,
                            status: repositoryStatus,
                            lastIndexed: nextActivity,
                        };
                    });

                    const nextActive = nextRepos.find(
                        (repository) =>
                            repository.id === state.activeRepository?.id ||
                            repository.url === state.activeRepository?.url
                    ) || state.activeRepository;

                    return {
                        ingestionTasks: nextTasks,
                        repositories: nextRepos,
                        activeRepository: nextActive,
                    };
                });

                if (TERMINAL_STATUSES.has(snapshot.status)) {
                    clearTimer(ingestionTimers, repoKey);
                    if (snapshot.status === "SUCCESS") {
                        const semanticTaskId = snapshot.result?.semantic_index_task_id;
                        if (semanticTaskId) {
                            get().startIndexingPolling(semanticTaskId, repoKey);
                        }
                        get().fetchRepositories();
                    }
                    return;
                }
            } catch (err) {
                const message = getApiErrorMessage(err, "Unable to poll ingestion task status.");
                set((state) => ({
                    ingestionTasks: {
                        ...state.ingestionTasks,
                        [repoKey]: {
                            ...(state.ingestionTasks[repoKey] || { taskId, repoUrl: repoKey }),
                            pollError: message,
                        },
                    },
                }));
            }

            const timer = setTimeout(poll, POLL_INTERVAL_MS);
            ingestionTimers.set(repoKey, timer);
        };

        const timer = setTimeout(poll, 400);
        ingestionTimers.set(repoKey, timer);
    },

    startIndexingPolling: (taskId, repoKey) => {
        if (!taskId || !repoKey) return;
        clearTimer(indexingTimers, repoKey);

        const initialSnapshot = mapTaskSnapshot(
            { task_id: taskId, status: "PENDING", repo_url: repoKey },
            taskId,
            repoKey
        );
        set((state) => {
            const repositories = state.repositories.map((repository) =>
                repository.id === repoKey || repository.url === repoKey
                    ? withPipelineTask(repository, "semantic", initialSnapshot)
                    : repository
            );
            const activeRepository =
                repositories.find(
                    (repository) =>
                        repository.id === state.activeRepository?.id ||
                        repository.url === state.activeRepository?.url
                ) || state.activeRepository;
            return {
                indexingTasks: {
                    ...state.indexingTasks,
                    [repoKey]: initialSnapshot,
                },
                repositories,
                activeRepository,
            };
        });

        const poll = async () => {
            try {
                const data = await repositoryApi.getTaskStatus(taskId);
                const snapshot = mapTaskSnapshot(data, taskId, repoKey);

                set((state) => {
                    const repositories = state.repositories.map((repository) =>
                        repository.id === repoKey || repository.url === repoKey
                            ? withPipelineTask(repository, "semantic", snapshot)
                            : repository
                    );
                    const activeRepository =
                        repositories.find(
                            (repository) =>
                                repository.id === state.activeRepository?.id ||
                                repository.url === state.activeRepository?.url
                        ) || state.activeRepository;
                    return {
                        indexingTasks: {
                            ...state.indexingTasks,
                            [repoKey]: snapshot,
                        },
                        repositories,
                        activeRepository,
                    };
                });

                if (TERMINAL_STATUSES.has(snapshot.status)) {
                    clearTimer(indexingTimers, repoKey);
                    return;
                }
            } catch (err) {
                const message = getApiErrorMessage(err, "Unable to poll indexing task status.");
                set((state) => ({
                    indexingTasks: {
                        ...state.indexingTasks,
                        [repoKey]: {
                            ...(state.indexingTasks[repoKey] || { taskId, repoUrl: repoKey }),
                            pollError: message,
                        },
                    },
                }));
            }

            const timer = setTimeout(poll, POLL_INTERVAL_MS);
            indexingTimers.set(repoKey, timer);
        };

        const timer = setTimeout(poll, 400);
        indexingTimers.set(repoKey, timer);
    },

    triggerSemanticIndexing: async (repoUrl) => {
        const cleanUrl = String(repoUrl || "").trim();
        if (!cleanUrl) {
            throw new Error("A repository URL is required to start semantic indexing.");
        }

        const taskResponse = await repositoryApi.indexRepository(cleanUrl);
        if (taskResponse?.task_id) {
            get().startIndexingPolling(taskResponse.task_id, cleanUrl);
        }
        return taskResponse;
    },

    setLoading: (isLoading) => set({ isLoading }),
    setError: (error) => set({ error }),
}));

export default useRepositoryStore;
