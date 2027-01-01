import { useState, useMemo } from "react";
import { Link } from "react-router-dom";
import { Network, ArrowUpRight, Layers, Filter } from "lucide-react";
import Card from "../common/Card";
import Badge from "../common/Badge";
import EmptyState from "../common/EmptyState";

const categoryConfig = {
    file: { color: "#38BDF8", label: "File" },
    class: { color: "#F59E0B", label: "Class" },
    function: { color: "#FF3548", label: "Function" },
    frontend: { color: "#FF5A6E", label: "Frontend" },
    service: { color: "#FF3548", label: "Service" },
    database: { color: "#10B981", label: "Database" },
    cache: { color: "#F59E0B", label: "Cache" },
    external: { color: "#94A3B8", label: "External" },
};

function ArchitecturePreview({ nodes = [], edges = [], isLoading = false, error = null }) {
    const [hoveredNode, setHoveredNode] = useState(null);
    const [typeFilter, setTypeFilter] = useState("all");

    const availableTypes = useMemo(() => {
        const types = new Set(nodes.map((n) => String(n.type || n.node_type || "file").toLowerCase()));
        return ["all", ...Array.from(types).sort()];
    }, [nodes]);

    const cycleFilter = () => {
        if (availableTypes.length <= 1) return;
        const idx = availableTypes.indexOf(typeFilter);
        setTypeFilter(availableTypes[(idx + 1) % availableTypes.length]);
    };

    const { laidOutNodes, visibleEdges } = useMemo(() => {
        const filtered =
            typeFilter === "all"
                ? nodes
                : nodes.filter((n) => String(n.type || n.node_type || "file").toLowerCase() === typeFilter);
        const capped = filtered.slice(0, 12);
        const ids = new Set(capped.map((n) => n.id));

        const cols = 3;
        const placed = capped.map((node, index) => {
            const col = index % cols;
            const row = Math.floor(index / cols);
            return {
                ...node,
                normType: String(node.type || node.node_type || "file").toLowerCase(),
                x: 40 + col * 265,
                y: 28 + row * 68,
            };
        });

        const matchedEdges = edges.filter((e) => ids.has(e.source) && ids.has(e.target)).slice(0, 20);
        return { laidOutNodes: placed, visibleEdges: matchedEdges };
    }, [nodes, edges, typeFilter]);

    const NODE_WIDTH = 210;
    const NODE_HEIGHT = 48;
    const displayNodeCount = nodes.length;
    const displayEdgeCount = edges.length;

    return (
        <Card className="arch-preview-card">
            <div className="arch-header">
                <div className="arch-header-left">
                    <div className="arch-title-group">
                        <div style={{ display: "flex", alignItems: "center", gap: "9px" }}>
                            <div className="icon-accent">
                                <Network size={16} strokeWidth={2.2} />
                            </div>
                            <span className="arch-title">Architecture Preview</span>
                        </div>
                        <Badge variant="primary" className="arch-badge font-mono">
                            {displayNodeCount} NODES · {displayEdgeCount} EDGES
                        </Badge>
                    </div>
                    <span className="arch-subtitle">
                        Live Neo4j graph topology for the active repository
                    </span>
                </div>

                <div className="arch-header-right">
                    <button
                        className="filter-pill-btn"
                        type="button"
                        onClick={cycleFilter}
                        disabled={availableTypes.length <= 1}
                        title="Cycle node type filter"
                    >
                        <Filter size={12} />
                        <span>{typeFilter === "all" ? "All Types" : typeFilter}</span>
                    </button>

                    <Link to="/architecture" className="open-arch-btn">
                        <span>Open in Workspace</span>
                        <ArrowUpRight size={13} />
                    </Link>
                </div>
            </div>

            <div className="arch-canvas-container">
                {isLoading ? (
                    <div className="arch-empty-wrap">Loading architecture graph…</div>
                ) : error ? (
                    <div className="arch-empty-wrap">{error}</div>
                ) : laidOutNodes.length === 0 ? (
                    <div className="arch-empty-wrap">
                        <EmptyState
                            icon={Network}
                            title="No Architecture Graph Loaded"
                            description="Ingest a repository and select it to preview live nodes and edges."
                        />
                    </div>
                ) : (
                    <svg
                        className="arch-svg-canvas"
                        viewBox="0 0 850 310"
                        preserveAspectRatio="xMidYMid meet"
                    >
                        <defs>
                            <pattern id="preview-grid" width="24" height="24" patternUnits="userSpaceOnUse">
                                <circle cx="2" cy="2" r="1" fill="rgba(255, 255, 255, 0.05)" />
                            </pattern>
                            <marker
                                id="arrowhead"
                                markerWidth="6"
                                markerHeight="6"
                                refX="5"
                                refY="3"
                                orient="auto"
                            >
                                <polygon points="0 0, 6 3, 0 6" fill="#FF3548" />
                            </marker>
                        </defs>

                        <rect width="100%" height="100%" fill="#090A0D" />
                        <rect width="100%" height="100%" fill="url(#preview-grid)" />

                        {visibleEdges.map((edge, idx) => {
                            const source = laidOutNodes.find((n) => n.id === edge.source);
                            const target = laidOutNodes.find((n) => n.id === edge.target);
                            if (!source || !target) return null;

                            const isHighlighted =
                                hoveredNode === source.id || hoveredNode === target.id;
                            const x1 = source.x + NODE_WIDTH;
                            const y1 = source.y + NODE_HEIGHT / 2;
                            const x2 = target.x;
                            const y2 = target.y + NODE_HEIGHT / 2;
                            const midX = (x1 + x2) / 2;

                            return (
                                <path
                                    key={edge.id || `edge-${idx}`}
                                    d={`M ${x1} ${y1} C ${midX} ${y1}, ${midX} ${y2}, ${x2} ${y2}`}
                                    fill="none"
                                    stroke={isHighlighted ? "#FF3548" : "rgba(255, 255, 255, 0.16)"}
                                    strokeWidth={isHighlighted ? 2 : 1.2}
                                    markerEnd="url(#arrowhead)"
                                />
                            );
                        })}

                        {laidOutNodes.map((node) => {
                            const config = categoryConfig[node.normType] || categoryConfig.file;
                            const isHovered = hoveredNode === node.id;
                            const title = String(node.label || node.id);
                            const sub = String(node.file_path || node.language || node.normType);

                            return (
                                <g
                                    key={node.id}
                                    transform={`translate(${node.x}, ${node.y})`}
                                    onMouseEnter={() => setHoveredNode(node.id)}
                                    onMouseLeave={() => setHoveredNode(null)}
                                    style={{ cursor: "pointer" }}
                                >
                                    <rect
                                        width={NODE_WIDTH}
                                        height={NODE_HEIGHT}
                                        rx="8"
                                        fill={isHovered ? "#1B1B22" : "#15161B"}
                                        stroke={isHovered ? "#FF3548" : "rgba(255, 255, 255, 0.08)"}
                                        strokeWidth={isHovered ? 1.5 : 1}
                                    />
                                    <rect
                                        x="0"
                                        y="4"
                                        width="3"
                                        height={NODE_HEIGHT - 8}
                                        rx="1.5"
                                        fill={config.color}
                                    />
                                    <text
                                        x="12"
                                        y="19"
                                        fill="#F5F5F7"
                                        fontSize="11"
                                        fontWeight="700"
                                        fontFamily="inherit"
                                    >
                                        {title.length > 22 ? `${title.slice(0, 22)}…` : title}
                                    </text>
                                    <text
                                        x="12"
                                        y="35"
                                        fill="#A1A1AC"
                                        fontSize="9"
                                        fontFamily="JetBrains Mono, monospace"
                                    >
                                        {sub.length > 28 ? `…${sub.slice(-27)}` : sub}
                                    </text>
                                    <text
                                        x={NODE_WIDTH - 10}
                                        y="18"
                                        fill={config.color}
                                        fontSize="7.5"
                                        fontWeight="700"
                                        textAnchor="end"
                                        fontFamily="JetBrains Mono, monospace"
                                    >
                                        {config.label.toUpperCase()}
                                    </text>
                                </g>
                            );
                        })}
                    </svg>
                )}
            </div>

            <div className="arch-legend-row">
                <div className="legend-label-wrap">
                    <Layers size={12} className="legend-icon" />
                    <span className="font-mono">TYPES:</span>
                </div>
                <div className="legend-items">
                    {["file", "class", "function"].map((key) => {
                        const item = categoryConfig[key];
                        return (
                            <div key={key} className="legend-item">
                                <span
                                    className="legend-color-dot"
                                    style={{ backgroundColor: item.color }}
                                />
                                <span className="legend-item-text">{item.label}</span>
                            </div>
                        );
                    })}
                </div>
            </div>

            <style>{`
                .arch-preview-card {
                    padding: 16px 18px;
                    display: flex;
                    flex-direction: column;
                    gap: 12px;
                    height: 100%;
                    border-radius: var(--border-radius);
                }
                .arch-header {
                    display: flex;
                    align-items: flex-start;
                    justify-content: space-between;
                    flex-wrap: wrap;
                    gap: 10px;
                }
                .arch-header-left {
                    display: flex;
                    flex-direction: column;
                    gap: 4px;
                }
                .arch-header-right {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                }
                .arch-canvas-container {
                    flex: 1;
                    min-height: 260px;
                    display: flex;
                    flex-direction: column;
                }
                .arch-empty-wrap {
                    flex: 1;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    background: #090A0D;
                    border-radius: 12px;
                    padding: 20px;
                    color: var(--secondary-text);
                    font-size: 12px;
                }
                .arch-svg-canvas {
                    width: 100%;
                    height: 100%;
                    min-height: 280px;
                    display: block;
                    border-radius: 12px;
                }
                .arch-legend-row {
                    display: flex;
                    align-items: center;
                    justify-content: space-between;
                    flex-wrap: wrap;
                    gap: 10px;
                    padding-top: 8px;
                    border-top: 1px solid rgba(255, 255, 255, 0.06);
                    font-size: 11px;
                }
                .legend-label-wrap {
                    display: flex;
                    align-items: center;
                    gap: 5px;
                    color: var(--secondary-text);
                    font-weight: 700;
                }
                .legend-icon {
                    color: var(--secondary-text);
                }
                .legend-items {
                    display: flex;
                    align-items: center;
                    gap: 14px;
                    flex-wrap: wrap;
                }
                .legend-item {
                    display: flex;
                    align-items: center;
                    gap: 5px;
                }
                .legend-color-dot {
                    width: 6px;
                    height: 6px;
                    border-radius: 50%;
                }
                .legend-item-text {
                    color: var(--secondary-text);
                    font-size: 11px;
                }
            `}</style>
        </Card>
    );
}

export default ArchitecturePreview;
