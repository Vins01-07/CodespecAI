import { create } from "zustand";
import repositoryApi, { normalizeRepository } from "../services/repositoryApi";
import { getApiErrorMessage } from "../services/api";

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
        taskId: data?.task_id || fallbackTaskId,
        status: (data?.status || "PENDING").toUpperCase(),
        result: data?.result ?? null,
        error: data?.error ?? null,
        taskName: data?.task_name ?? null,
        repoUrl: data?.repo_url || fallbackRepoUrl || null,
        filesScanned: data?.files_scanned ?? null,
        filesIndexed: data?.files_indexed ?? null,
        chunksIndexed: data?.chunks_indexed ?? null,
        failedFiles: data?.failed_files ?? null,
        failedFileDetails: Array.isArray(data?.failed_file_details)
            ? data.failed_file_details
            : null,
        retryCount: data?.retry_count ?? null,
        createdAt: data?.created_at ?? null,
        startedAt: data?.started_at ?? null,
        updatedAt: data?.updated_at ?? null,
        completedAt: data?.completed_at ?? null,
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

    setRepositories: (repos) => set({ repositories: repos }),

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

    removeRepository: (id) => {
        clearTimer(ingestionTimers, id);
        clearTimer(indexingTimers, id);
        set((state) => {
            const filtered = state.repositories.filter((r) => r.id !== id && r.url !== id);
            return {
                repositories: filtered,
                activeRepository:
                    state.activeRepository?.id === id || state.activeRepository?.url === id
                        ? filtered[0] || null
                        : state.activeRepository,
            };
        });
    },

    updateRepositoryStatus: (id, status, lastIndexed) =>
        set((state) => ({
            repositories: state.repositories.map((r) =>
                r.id === id || r.url === id
                    ? { ...r, status, lastIndexed: lastIndexed || r.lastIndexed }
                    : r
            ),
            activeRepository:
                state.activeRepository?.id === id || state.activeRepository?.url === id
                    ? {
                          ...state.activeRepository,
                          status,
                          lastIndexed: lastIndexed || state.activeRepository.lastIndexed,
                      }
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

                    let nextStatus = "Processing";
                    let nextActivity = `Ingestion task ${snapshot.status}`;
                    if (snapshot.status === "SUCCESS") {
                        nextStatus = "Ready";
                        nextActivity = "Ingestion completed";
                    } else if (snapshot.status === "FAILURE" || snapshot.status === "REVOKED") {
                        nextStatus = "Failed";
                        nextActivity = snapshot.error || "Ingestion failed";
                    } else if (snapshot.status === "PENDING") {
                        nextStatus = "Pending";
                        nextActivity = "Queued for graph ingestion";
                    }

                    const nextRepos = state.repositories.map((r) =>
                        r.id === repoKey || r.url === repoKey
                            ? {
                                  ...r,
                                  status: nextStatus,
                                  lastIndexed: nextActivity,
                              }
                            : r
                    );

                    const nextActive =
                        state.activeRepository &&
                        (state.activeRepository.id === repoKey ||
                            state.activeRepository.url === repoKey)
                            ? {
                                  ...state.activeRepository,
                                  status: nextStatus,
                                  lastIndexed: nextActivity,
                              }
                            : state.activeRepository;

                    return {
                        ingestionTasks: nextTasks,
                        repositories: nextRepos,
                        activeRepository: nextActive,
                    };
                });

                if (TERMINAL_STATUSES.has(snapshot.status)) {
                    clearTimer(ingestionTimers, repoKey);
                    if (snapshot.status === "SUCCESS") {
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

        set((state) => ({
            indexingTasks: {
                ...state.indexingTasks,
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

                set((state) => ({
                    indexingTasks: {
                        ...state.indexingTasks,
                        [repoKey]: snapshot,
                    },
                }));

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
