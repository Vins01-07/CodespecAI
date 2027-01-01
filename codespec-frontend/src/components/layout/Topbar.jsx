import { useState, useEffect, useRef, useCallback } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import {
    Menu,
    Search,
    Bell,
    CircleHelp,
    Settings,
    ChevronDown,
    User,
    RefreshCw,
    CheckCircle2,
    AlertTriangle,
    FolderGit2,
    MessageSquare,
    FileText,
} from "lucide-react";
import { API_V1_BASE_URL, checkHealth, rootApi } from "../../services/api";
import useRepositoryStore from "../../store/repositoryStore";

function Topbar({ onMenuToggle }) {
    const location = useLocation();
    const navigate = useNavigate();
    const isDashboard = location.pathname === "/" || location.pathname === "/dashboard";

    const [searchText, setSearchText] = useState("");
    const [openMenu, setOpenMenu] = useState(null); // null | "notifications" | "settings" | "profile"
    const [healthState, setHealthState] = useState({
        status: "checking", // checking | ok | error
        app: null,
        version: null,
        error: null,
    });

    const { ingestionTasks, indexingTasks, activeRepository } = useRepositoryStore();
    const headerRef = useRef(null);

    const runHealthCheck = useCallback(async () => {
        setHealthState((prev) => ({ ...prev, status: "checking", error: null }));
        try {
            const data = await checkHealth();
            setHealthState({
                status: data?.status === "ok" ? "ok" : "error",
                app: data?.app || "CodeSpec AI",
                version: data?.version || null,
                error: null,
            });
        } catch (err) {
            setHealthState({
                status: "error",
                app: null,
                version: null,
                error: err?.message || "Backend unreachable",
            });
        }
    }, []);

    useEffect(() => {
        runHealthCheck();
    }, [runHealthCheck]);

    useEffect(() => {
        const handleOutsideClick = (event) => {
            if (headerRef.current && !headerRef.current.contains(event.target)) {
                setOpenMenu(null);
            }
        };
        document.addEventListener("mousedown", handleOutsideClick);
        return () => document.removeEventListener("mousedown", handleOutsideClick);
    }, []);

    const handleSearchSubmit = (e) => {
        e.preventDefault();
        const trimmed = searchText.trim();
        if (!trimmed) {
            navigate("/knowledge-search");
            return;
        }
        navigate(`/knowledge-search?q=${encodeURIComponent(trimmed)}`);
    };

    const toggleMenu = (name) => {
        setOpenMenu((prev) => (prev === name ? null : name));
    };

    const notificationItems = [
        ...Object.entries(ingestionTasks || {}).map(([repoUrl, task]) => ({
            id: `ingest-${task.taskId || repoUrl}`,
            kind: "Ingestion",
            title: repoUrl,
            status: task.status,
            detail: task.error || task.updatedAt || "Graph ingestion task",
        })),
        ...Object.entries(indexingTasks || {}).map(([repoUrl, task]) => ({
            id: `index-${task.taskId || repoUrl}`,
            kind: "Indexing",
            title: repoUrl,
            status: task.status,
            detail:
                task.error ||
                (task.chunksIndexed != null
                    ? `${task.chunksIndexed} chunks indexed`
                    : task.updatedAt || "Semantic indexing task"),
        })),
    ];

    const healthDotColor =
        healthState.status === "ok"
            ? "#10B981"
            : healthState.status === "error"
            ? "#FF3548"
            : "#F59E0B";

    return (
        <header className="topbar" ref={headerRef}>
            <div className="topbar-left">
                <button
                    className="menu-button"
                    type="button"
                    onClick={onMenuToggle}
                    aria-label="Toggle menu"
                >
                    <Menu size={18} />
                </button>

                {isDashboard && (
                    <form className="search-box" onSubmit={handleSearchSubmit}>
                        <Search size={14} strokeWidth={2.2} className="search-icon" />

                        <input
                            type="text"
                            value={searchText}
                            onChange={(e) => setSearchText(e.target.value)}
                            placeholder="Search anything in your codebase..."
                            aria-label="Search"
                        />

                        <button type="submit" className="search-submit-kbd font-mono" title="Run search">
                            &#8629;
                        </button>
                    </form>
                )}
            </div>

            <div className="topbar-right">
                <button
                    className="topbar-health-pill font-mono"
                    type="button"
                    onClick={() => toggleMenu("settings")}
                    title={`Backend status: ${healthState.status} (${rootApi.defaults.baseURL})`}
                >
                    <span className="health-dot" style={{ backgroundColor: healthDotColor }} />
                    <span>
                        {healthState.status === "ok"
                            ? "API OK"
                            : healthState.status === "error"
                            ? "API Down"
                            : "API..."}
                    </span>
                </button>

                <button
                    className="topbar-icon"
                    type="button"
                    aria-label="Help & Documentation"
                    title="Documentation"
                    onClick={() => {
                        setOpenMenu(null);
                        navigate("/documentation");
                    }}
                >
                    <CircleHelp size={18} strokeWidth={1.8} />
                </button>

                <div className="topbar-popover-anchor">
                    <button
                        className="topbar-icon"
                        type="button"
                        aria-label="Notifications"
                        title="Notifications"
                        onClick={() => toggleMenu("notifications")}
                    >
                        <Bell size={18} strokeWidth={1.8} />
                        {notificationItems.length > 0 && <span className="notification-dot" />}
                    </button>

                    {openMenu === "notifications" && (
                        <div className="topbar-popover">
                            <div className="topbar-popover-header">
                                <span>Task Notifications</span>
                                <span className="font-mono">{notificationItems.length}</span>
                            </div>
                            {notificationItems.length === 0 ? (
                                <div className="topbar-popover-empty">
                                    No active ingestion or indexing tasks.
                                </div>
                            ) : (
                                <div className="topbar-popover-list">
                                    {notificationItems.map((item) => (
                                        <button
                                            key={item.id}
                                            type="button"
                                            className="topbar-popover-row"
                                            onClick={() => {
                                                setOpenMenu(null);
                                                navigate("/ingestion");
                                            }}
                                        >
                                            <div className="topbar-popover-row-top">
                                                <span className="topbar-badge font-mono">{item.kind}</span>
                                                <span className="topbar-status font-mono">{item.status}</span>
                                            </div>
                                            <span className="topbar-row-title font-mono">{item.title}</span>
                                            <span className="topbar-row-detail">{item.detail}</span>
                                        </button>
                                    ))}
                                </div>
                            )}
                        </div>
                    )}
                </div>

                <div className="topbar-popover-anchor">
                    <button
                        className="topbar-icon"
                        type="button"
                        aria-label="Settings"
                        title="Settings"
                        onClick={() => toggleMenu("settings")}
                    >
                        <Settings size={18} strokeWidth={1.8} />
                    </button>

                    {openMenu === "settings" && (
                        <div className="topbar-popover">
                            <div className="topbar-popover-header">
                                <span>Backend Connection</span>
                                <button
                                    type="button"
                                    className="topbar-inline-btn"
                                    onClick={runHealthCheck}
                                    disabled={healthState.status === "checking"}
                                    title="Recheck backend health"
                                >
                                    <RefreshCw
                                        size={12}
                                        className={healthState.status === "checking" ? "spin-icon" : ""}
                                    />
                                    <span>Check</span>
                                </button>
                            </div>

                            <div className="topbar-settings-body">
                                <div className="topbar-kv">
                                    <span className="topbar-k">Status</span>
                                    <span className="topbar-v font-mono" style={{ color: healthDotColor }}>
                                        {healthState.status === "ok" ? (
                                            <>
                                                <CheckCircle2 size={12} /> Healthy
                                            </>
                                        ) : healthState.status === "error" ? (
                                            <>
                                                <AlertTriangle size={12} /> Unreachable
                                            </>
                                        ) : (
                                            "Checking..."
                                        )}
                                    </span>
                                </div>
                                <div className="topbar-kv">
                                    <span className="topbar-k">API Base</span>
                                    <span className="topbar-v font-mono" title={API_V1_BASE_URL}>
                                        {API_V1_BASE_URL}
                                    </span>
                                </div>
                                <div className="topbar-kv">
                                    <span className="topbar-k">Health Endpoint</span>
                                    <span className="topbar-v font-mono">
                                        {rootApi.defaults.baseURL}/health
                                    </span>
                                </div>
                                {healthState.version && (
                                    <div className="topbar-kv">
                                        <span className="topbar-k">Version</span>
                                        <span className="topbar-v font-mono">{healthState.version}</span>
                                    </div>
                                )}
                                {healthState.error && (
                                    <div className="topbar-error-note">{healthState.error}</div>
                                )}
                            </div>
                        </div>
                    )}
                </div>

                <div className="topbar-popover-anchor">
                    <div
                        className="profile"
                        role="button"
                        tabIndex={0}
                        onClick={() => toggleMenu("profile")}
                        onKeyDown={(e) => {
                            if (e.key === "Enter" || e.key === " ") {
                                e.preventDefault();
                                toggleMenu("profile");
                            }
                        }}
                    >
                        <div className="profile-avatar">
                            <User size={15} />
                        </div>

                        <div className="profile-meta">
                            <span className="profile-name">Workspace</span>
                            <span className="profile-role font-mono">
                                {activeRepository?.name ? activeRepository.name : "No repo"}
                            </span>
                        </div>

                        <ChevronDown size={13} className="profile-chevron" />
                    </div>

                    {openMenu === "profile" && (
                        <div className="topbar-popover topbar-popover-compact">
                            <div className="topbar-popover-header">
                                <span>Quick Navigation</span>
                            </div>
                            <button
                                type="button"
                                className="topbar-menu-item"
                                onClick={() => {
                                    setOpenMenu(null);
                                    navigate("/repository");
                                }}
                            >
                                <FolderGit2 size={14} />
                                <span>Repositories</span>
                            </button>
                            <button
                                type="button"
                                className="topbar-menu-item"
                                onClick={() => {
                                    setOpenMenu(null);
                                    navigate("/system-qa");
                                }}
                            >
                                <MessageSquare size={14} />
                                <span>System Q&amp;A</span>
                            </button>
                            <button
                                type="button"
                                className="topbar-menu-item"
                                onClick={() => {
                                    setOpenMenu(null);
                                    navigate("/documentation");
                                }}
                            >
                                <FileText size={14} />
                                <span>Documentation</span>
                            </button>
                        </div>
                    )}
                </div>
            </div>

            <style>{`
                .menu-button {
                    display: none;
                    align-items: center;
                    justify-content: center;
                    width: 32px;
                    height: 32px;
                    border-radius: 8px;
                    background: #15161B;
                    border: 1px solid rgba(255, 255, 255, 0.08);
                    color: var(--secondary-text);
                    cursor: pointer;
                }
                @media (max-width: 860px) {
                    .menu-button {
                        display: flex;
                    }
                }
                .search-icon {
                    color: var(--secondary-text);
                    flex-shrink: 0;
                }
                .search-submit-kbd {
                    background: rgba(255, 255, 255, 0.06);
                    border: 1px solid rgba(255, 255, 255, 0.1);
                    border-radius: 5px;
                    color: var(--secondary-text);
                    font-size: 11px;
                    padding: 1px 6px;
                    cursor: pointer;
                }
                .search-submit-kbd:hover {
                    color: #FFFFFF;
                    border-color: rgba(255, 53, 72, 0.45);
                }
                .topbar-health-pill {
                    display: inline-flex;
                    align-items: center;
                    gap: 6px;
                    height: 30px;
                    padding: 0 10px;
                    border-radius: 9999px;
                    background: #101115;
                    border: 1px solid rgba(255, 255, 255, 0.08);
                    color: #F5F5F7;
                    font-size: 10.5px;
                    font-weight: 700;
                    cursor: pointer;
                }
                .topbar-health-pill:hover {
                    border-color: rgba(255, 255, 255, 0.2);
                }
                .health-dot {
                    width: 7px;
                    height: 7px;
                    border-radius: 50%;
                    flex-shrink: 0;
                }
                .topbar-popover-anchor {
                    position: relative;
                }
                .topbar-popover {
                    position: absolute;
                    top: calc(100% + 10px);
                    right: 0;
                    width: 300px;
                    background: #15161B;
                    border: 1px solid rgba(255, 255, 255, 0.12);
                    border-radius: 12px;
                    box-shadow: 0 16px 40px rgba(0, 0, 0, 0.6);
                    z-index: 120;
                    overflow: hidden;
                }
                .topbar-popover-compact {
                    width: 210px;
                }
                .topbar-popover-header {
                    display: flex;
                    align-items: center;
                    justify-content: space-between;
                    padding: 10px 12px;
                    font-size: 11.5px;
                    font-weight: 700;
                    color: #F5F5F7;
                    border-bottom: 1px solid rgba(255, 255, 255, 0.08);
                }
                .topbar-popover-empty {
                    padding: 14px 12px;
                    font-size: 11.5px;
                    color: var(--secondary-text);
                }
                .topbar-popover-list {
                    display: flex;
                    flex-direction: column;
                    max-height: 260px;
                    overflow-y: auto;
                }
                .topbar-popover-row {
                    display: flex;
                    flex-direction: column;
                    align-items: flex-start;
                    gap: 3px;
                    padding: 10px 12px;
                    background: transparent;
                    border: none;
                    border-bottom: 1px solid rgba(255, 255, 255, 0.05);
                    text-align: left;
                    cursor: pointer;
                    color: #F5F5F7;
                }
                .topbar-popover-row:hover {
                    background: rgba(255, 255, 255, 0.04);
                }
                .topbar-popover-row-top {
                    width: 100%;
                    display: flex;
                    align-items: center;
                    justify-content: space-between;
                    gap: 8px;
                }
                .topbar-badge {
                    font-size: 9.5px;
                    font-weight: 700;
                    color: var(--bright-red);
                    text-transform: uppercase;
                }
                .topbar-status {
                    font-size: 9.5px;
                    color: var(--secondary-text);
                }
                .topbar-row-title {
                    font-size: 11px;
                    color: #F5F5F7;
                    max-width: 100%;
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                }
                .topbar-row-detail {
                    font-size: 10.5px;
                    color: var(--secondary-text);
                }
                .topbar-inline-btn {
                    display: inline-flex;
                    align-items: center;
                    gap: 4px;
                    background: rgba(255, 255, 255, 0.06);
                    border: 1px solid rgba(255, 255, 255, 0.1);
                    border-radius: 6px;
                    color: #F5F5F7;
                    font-size: 10.5px;
                    padding: 3px 8px;
                    cursor: pointer;
                }
                .topbar-settings-body {
                    display: flex;
                    flex-direction: column;
                    gap: 8px;
                    padding: 12px;
                }
                .topbar-kv {
                    display: flex;
                    flex-direction: column;
                    gap: 2px;
                }
                .topbar-k {
                    font-size: 10px;
                    text-transform: uppercase;
                    letter-spacing: 0.04em;
                    color: var(--secondary-text);
                }
                .topbar-v {
                    display: inline-flex;
                    align-items: center;
                    gap: 5px;
                    font-size: 11px;
                    color: #F5F5F7;
                    word-break: break-all;
                }
                .topbar-error-note {
                    font-size: 11px;
                    color: var(--bright-red);
                    background: rgba(255, 53, 72, 0.08);
                    border: 1px solid rgba(255, 53, 72, 0.25);
                    border-radius: 6px;
                    padding: 6px 8px;
                }
                .topbar-menu-item {
                    width: 100%;
                    display: flex;
                    align-items: center;
                    gap: 8px;
                    padding: 9px 12px;
                    background: transparent;
                    border: none;
                    color: #F5F5F7;
                    font-size: 12px;
                    text-align: left;
                    cursor: pointer;
                }
                .topbar-menu-item:hover {
                    background: rgba(255, 255, 255, 0.05);
                }
                .profile-chevron {
                    color: var(--secondary-text);
                    margin-left: 2px;
                }
                .spin-icon {
                    animation: spin 1s linear infinite;
                }
            `}</style>
        </header>
    );
}

export default Topbar;
