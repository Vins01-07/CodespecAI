import { useEffect, useState, useMemo } from "react";
import { Filter } from "lucide-react";
import RepositoryCard from "../components/dashboard/RepositoryCard";
import MetricCard from "../components/dashboard/MetricCard";
import ArchitecturePreview from "../components/dashboard/ArchitecturePreview";
import DocumentationAlerts from "../components/dashboard/DocumentationAlerts";
import SystemEfficiencyCard from "../components/dashboard/SystemEfficiencyCard";
import useRepositoryStore from "../store/repositoryStore";
import useArchitectureStore from "../store/architectureStore";
import { checkHealth } from "../services/api";

function Dashboard() {
    const {
        activeRepository,
        repositories,
        fetchRepositories,
        hasLoaded,
        ingestionTasks,
        indexingTasks,
    } = useRepositoryStore();
    const { graphData, isLoading: isGraphLoading, error: graphError, fetchGraph } =
        useArchitectureStore();

    const [metricScope, setMetricScope] = useState("all"); // all | graph | tasks
    const [backendHealthy, setBackendHealthy] = useState(null);

    useEffect(() => {
        if (!hasLoaded) {
            fetchRepositories();
        }
    }, [hasLoaded, fetchRepositories]);

    useEffect(() => {
        let active = true;
        checkHealth()
            .then((res) => {
                if (active) setBackendHealthy(res?.status === "ok");
            })
            .catch(() => {
                if (active) setBackendHealthy(false);
            });
        return () => {
            active = false;
        };
    }, []);

    useEffect(() => {
        if (activeRepository?.url && activeRepository?.status === "Ready") {
            fetchGraph(activeRepository.url);
        } else {
            fetchGraph(null);
        }
    }, [activeRepository?.url, activeRepository?.status, fetchGraph]);

    const summary = graphData?.summary || null;

    const liveAlerts = useMemo(() => {
        const items = [];
        Object.entries(ingestionTasks || {}).forEach(([repoUrl, task]) => {
            if (task.status === "FAILURE" || task.status === "REVOKED") {
                items.push({
                    id: `ingest-${task.taskId || repoUrl}`,
                    title: "Graph Ingestion Failed",
                    module: repoUrl,
                    detail: task.error || `Task status: ${task.status}`,
                    severity: "danger",
                });
            }
        });
        Object.entries(indexingTasks || {}).forEach(([repoUrl, task]) => {
            if (task.status === "FAILURE" || task.status === "REVOKED") {
                items.push({
                    id: `index-${task.taskId || repoUrl}`,
                    title: "Semantic Indexing Failed",
                    module: repoUrl,
                    detail: task.error || `Task status: ${task.status}`,
                    severity: "danger",
                });
            } else if (task.status === "PENDING" || task.status === "STARTED") {
                items.push({
                    id: `index-${task.taskId || repoUrl}`,
                    title: "Semantic Indexing Active",
                    module: repoUrl,
                    detail: `Task ${task.status}`,
                    severity: "info",
                });
            }
        });
        return items;
    }, [ingestionTasks, indexingTasks]);

    const allMetrics = useMemo(() => {
        const activeCount =
            Object.values(ingestionTasks || {}).filter((t) => t.status === "PENDING" || t.status === "STARTED").length +
            Object.values(indexingTasks || {}).filter((t) => t.status === "PENDING" || t.status === "STARTED").length;

        const fileCount =
            typeof summary?.files === "number"
                ? summary.files
                : typeof activeRepository?.file_count === "number"
                ? activeRepository.file_count
                : null;

        return [
            {
                id: "files",
                scope: "graph",
                label: "Files",
                value: fileCount != null ? fileCount.toLocaleString() : "—",
                trendText: activeRepository ? "In active repo" : "No repo",
                iconType: "files",
            },
            {
                id: "classes",
                scope: "graph",
                label: "Classes",
                value: typeof summary?.classes === "number" ? summary.classes.toLocaleString() : "—",
                trendText: summary ? "From graph" : "Graph unloaded",
                iconType: "services",
            },
            {
                id: "functions",
                scope: "graph",
                label: "Functions",
                value: typeof summary?.functions === "number" ? summary.functions.toLocaleString() : "—",
                trendText: summary ? "From graph" : "Graph unloaded",
                iconType: "functions",
            },
            {
                id: "edges",
                scope: "graph",
                label: "Edges",
                value: typeof summary?.edges === "number" ? summary.edges.toLocaleString() : "—",
                trendText: summary?.truncated ? "Truncated snapshot" : "Dependencies",
                iconType: "dependencies",
            },
            {
                id: "repos",
                scope: "tasks",
                label: "Repositories",
                value: repositories.length.toString(),
                trendValue: activeCount > 0 ? `${activeCount} active` : null,
                trendText: activeCount > 0 ? "tasks running" : "Ingested in Neo4j",
                iconType: "apis",
            },
        ];
    }, [summary, activeRepository, repositories.length, ingestionTasks, indexingTasks]);

    const visibleMetrics =
        metricScope === "all" ? allMetrics : allMetrics.filter((m) => m.scope === metricScope);

    const cycleScope = () => {
        const order = ["all", "graph", "tasks"];
        setMetricScope(order[(order.indexOf(metricScope) + 1) % order.length]);
    };

    const healthScore = useMemo(() => {
        if (backendHealthy === null) return null;
        if (!backendHealthy) return 0;
        if (repositories.length === 0) return 50;
        if (graphData?.nodes?.length > 0) return 100;
        return 75;
    }, [backendHealthy, repositories.length, graphData?.nodes?.length]);

    const healthContext =
        backendHealthy === null
            ? "Checking backend /health..."
            : !backendHealthy
            ? "Backend API unreachable"
            : repositories.length === 0
            ? "API healthy · no ingested repositories yet"
            : graphData?.nodes?.length > 0
            ? `API healthy · ${graphData.nodes.length} nodes loaded`
            : "API healthy · select an ingested repo to load graph";

    return (
        <div className="dashboard-container">
            <div className="dashboard-header-banner">
                <div className="dashboard-header-left">
                    <h1 className="page-header-title">
                        <span className="dash-white">Dash</span>
                        <span className="dash-crimson">board</span>
                    </h1>
                    <span className="page-header-subtitle">
                        Live repository catalog, AST graph topology &amp; backend health
                    </span>
                </div>

                <div className="dashboard-header-right">
                    <button
                        className="filter-pill-btn"
                        type="button"
                        onClick={cycleScope}
                        title="Cycle metric filter scope"
                    >
                        <Filter size={13} />
                        <span>
                            {metricScope === "all"
                                ? "All Metrics"
                                : metricScope === "graph"
                                ? "Graph Only"
                                : "Tasks & Repos"}
                        </span>
                    </button>
                </div>
            </div>

            <RepositoryCard repository={activeRepository} />

            <section className="metrics-grid" aria-label="Codebase Metrics">
                {visibleMetrics.map((metric) => (
                    <MetricCard
                        key={metric.id}
                        label={metric.label}
                        value={metric.value}
                        trendValue={metric.trendValue}
                        trendText={metric.trendText}
                        iconType={metric.iconType}
                    />
                ))}
            </section>

            <section className="dashboard-main-grid" aria-label="Dashboard Architecture and Activity">
                <div className="dashboard-left-col">
                    <ArchitecturePreview
                        nodes={graphData?.nodes || []}
                        edges={graphData?.edges || []}
                        isLoading={isGraphLoading}
                        error={graphError}
                    />
                </div>

                <div className="dashboard-right-col">
                    <SystemEfficiencyCard
                        efficiency={healthScore}
                        label={
                            backendHealthy === null
                                ? "CHECKING"
                                : backendHealthy
                                ? "ONLINE"
                                : "OFFLINE"
                        }
                        context={healthContext}
                    />

                    <DocumentationAlerts alerts={liveAlerts} />
                </div>
            </section>

            <style>{`
                .dashboard-container {
                    display: flex;
                    flex-direction: column;
                    width: 100%;
                    max-width: 1600px;
                    margin: 0 auto;
                }
                .dashboard-header-banner {
                    display: flex;
                    align-items: center;
                    justify-content: space-between;
                    margin-bottom: 14px;
                    flex-wrap: wrap;
                    gap: 12px;
                }
                .dashboard-header-left {
                    display: flex;
                    flex-direction: column;
                    gap: 2px;
                }
                .dash-white {
                    color: #F5F5F7;
                    font-size: inherit;
                    font-weight: 800;
                }
                .dash-crimson {
                    color: #FF3548;
                    font-size: inherit;
                    font-weight: 800;
                    text-shadow: 0 0 16px rgba(255, 53, 72, 0.4);
                }
                .dashboard-header-right {
                    display: flex;
                    align-items: center;
                    gap: 10px;
                }
            `}</style>
        </div>
    );
}

export default Dashboard;
