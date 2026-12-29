import { useState } from "react";
import {
    Layers,
    Activity,
    ArrowUpRight,
    ArrowDownLeft,
    FileCode,
    GitBranch,
} from "lucide-react";
import Card from "../common/Card";
import Badge from "../common/Badge";

export function ImpactResult({ result }) {
    const [filterType, setFilterType] = useState("all"); // "all" | "dependent" | "direct" | "indirect"

    if (!result) return null;

    const {
        root,
        blast_radius = {},
        affected_items = [],
        max_depth,
        truncated = false,
    } = result;

    const directCount = blast_radius.direct_dependencies ?? 0;
    const transitiveCount = blast_radius.transitive_dependencies ?? 0;
    const dependentsCount = blast_radius.affected_dependents ?? 0;

    const filteredItems = affected_items.filter((item) => {
        if (filterType === "dependent") return item.impact_type === "dependent";
        if (filterType === "direct") return item.impact_type === "direct";
        if (filterType === "indirect") return item.impact_type === "indirect";
        return true;
    });

    const badgeVariantForType = (impactType) => {
        if (impactType === "dependent") return "danger";
        if (impactType === "direct") return "warning";
        return "secondary";
    };

    const labelForType = (impactType) => {
        if (impactType === "dependent") return "Dependent";
        if (impactType === "direct") return "Direct Dep";
        return "Transitive Dep";
    };

    return (
        <div style={{ display: "flex", flexDirection: "column", gap: "16px" }}>
            {/* Summary Metrics from ImpactAnalysisResponse */}
            <div
                style={{
                    display: "grid",
                    gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))",
                    gap: "12px",
                }}
            >
                <Card className="cs-card cs-card--rose" style={{ padding: "16px 18px" }}>
                    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                        <span style={{ fontSize: "11px", color: "var(--text-muted)", textTransform: "uppercase", letterSpacing: "0.5px", fontWeight: 600 }}>
                            Affected Dependents
                        </span>
                        <div className="icon-accent icon-accent--rose" style={{ width: "24px", height: "24px", borderRadius: "6px" }}>
                            <ArrowDownLeft size={12} strokeWidth={2.2} />
                        </div>
                    </div>
                    <div style={{ fontSize: "24px", fontWeight: 800, color: "var(--text-primary)", marginTop: "6px", letterSpacing: "-0.5px" }}>
                        {dependentsCount}
                    </div>
                </Card>

                <Card className="cs-card cs-card--violet" style={{ padding: "16px 18px" }}>
                    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                        <span style={{ fontSize: "11px", color: "var(--text-muted)", textTransform: "uppercase", letterSpacing: "0.5px", fontWeight: 600 }}>
                            Direct Dependencies
                        </span>
                        <div className="icon-accent icon-accent--violet" style={{ width: "24px", height: "24px", borderRadius: "6px" }}>
                            <ArrowUpRight size={12} strokeWidth={2.2} />
                        </div>
                    </div>
                    <div style={{ fontSize: "24px", fontWeight: 800, color: "var(--text-primary)", marginTop: "6px", letterSpacing: "-0.5px" }}>
                        {directCount}
                    </div>
                </Card>

                <Card className="cs-card cs-card--blue" style={{ padding: "16px 18px" }}>
                    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                        <span style={{ fontSize: "11px", color: "var(--text-muted)", textTransform: "uppercase", letterSpacing: "0.5px", fontWeight: 600 }}>
                            Transitive Dependencies
                        </span>
                        <div className="icon-accent icon-accent--blue" style={{ width: "24px", height: "24px", borderRadius: "6px" }}>
                            <Activity size={12} strokeWidth={2.2} />
                        </div>
                    </div>
                    <div style={{ fontSize: "24px", fontWeight: 800, color: "var(--text-primary)", marginTop: "6px", letterSpacing: "-0.5px" }}>
                        {transitiveCount}
                    </div>
                </Card>

                <Card className="cs-card cs-card--teal" style={{ padding: "16px 18px" }}>
                    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                        <span style={{ fontSize: "11px", color: "var(--text-muted)", textTransform: "uppercase", letterSpacing: "0.5px", fontWeight: 600 }}>
                            Max Depth
                        </span>
                        <div className="icon-accent icon-accent--teal" style={{ width: "24px", height: "24px", borderRadius: "6px" }}>
                            <GitBranch size={12} strokeWidth={2.2} />
                        </div>
                    </div>
                    <div style={{ fontSize: "24px", fontWeight: 800, color: "var(--text-primary)", marginTop: "6px", letterSpacing: "-0.5px" }}>
                        {max_depth ?? "—"}
                    </div>
                </Card>
            </div>

            {/* Root Entity Banner */}
            {root && (
                <Card className="cs-card cs-card--indigo" style={{ padding: "14px 16px" }}>
                    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: "8px" }}>
                        <div style={{ display: "flex", flexDirection: "column", gap: "3px" }}>
                            <span style={{ fontSize: "11px", color: "var(--text-muted)", textTransform: "uppercase", letterSpacing: "0.5px", fontWeight: 600 }}>
                                Root Entity
                            </span>
                            <span className="font-mono" style={{ fontSize: "13px", fontWeight: 700, color: "var(--text-primary)" }}>
                                {root.name || root.id}
                            </span>
                            {root.file_path && (
                                <span className="font-mono" style={{ fontSize: "11px", color: "var(--text-secondary)" }}>
                                    {root.file_path}
                                    {root.line_start != null
                                        ? root.line_end != null && root.line_end !== root.line_start
                                            ? `:${root.line_start}-${root.line_end}`
                                            : `:${root.line_start}`
                                        : ""}
                                </span>
                            )}
                        </div>
                        <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                            <Badge variant="primary">{root.kind}</Badge>
                            {truncated && <Badge variant="warning">TRUNCATED</Badge>}
                        </div>
                    </div>
                </Card>
            )}

            {/* Affected Entities Table */}
            <Card style={{ padding: "14px 16px" }}>
                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: "10px", marginBottom: "12px" }}>
                    <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                        <Layers size={14} color="var(--primary)" />
                        <span style={{ fontSize: "12.5px", fontWeight: 600, color: "var(--text-primary)" }}>
                            Graph Impact Entries ({filteredItems.length})
                        </span>
                    </div>

                    <div style={{ display: "flex", gap: "6px", flexWrap: "wrap" }}>
                        {[
                            { id: "all", label: "All" },
                            { id: "dependent", label: "Dependents" },
                            { id: "direct", label: "Direct Deps" },
                            { id: "indirect", label: "Transitive Deps" },
                        ].map((f) => (
                            <button
                                key={f.id}
                                type="button"
                                onClick={() => setFilterType(f.id)}
                                style={{
                                    padding: "3px 8px",
                                    borderRadius: "4px",
                                    fontSize: "11px",
                                    fontWeight: filterType === f.id ? 600 : 400,
                                    background: filterType === f.id ? "var(--active-background)" : "transparent",
                                    border: `1px solid ${filterType === f.id ? "var(--primary)" : "var(--card-border)"}`,
                                    color: filterType === f.id ? "var(--primary)" : "var(--text-muted)",
                                    cursor: "pointer",
                                }}
                            >
                                {f.label}
                            </button>
                        ))}
                    </div>
                </div>

                {filteredItems.length === 0 ? (
                    <span style={{ fontSize: "12px", color: "var(--text-muted)" }}>
                        No entities matched this filter.
                    </span>
                ) : (
                    <div style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
                        {filteredItems.map((item, idx) => (
                            <div
                                key={`${item.id}-${item.impact_type}-${idx}`}
                                style={{
                                    display: "flex",
                                    alignItems: "flex-start",
                                    justifyContent: "space-between",
                                    gap: "12px",
                                    padding: "10px 12px",
                                    borderRadius: "var(--border-radius)",
                                    background: "var(--sidebar-background)",
                                    border: "1px solid var(--card-border)",
                                }}
                            >
                                <div style={{ display: "flex", flexDirection: "column", gap: "4px", minWidth: 0, flex: 1 }}>
                                    <div style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
                                        <span className="font-mono" style={{ fontSize: "12.5px", fontWeight: 600, color: "var(--text-primary)" }}>
                                            {item.name || item.id}
                                        </span>
                                        <Badge
                                            variant={badgeVariantForType(item.impact_type)}
                                            style={{ fontSize: "9.5px", padding: "1px 5px", textTransform: "uppercase" }}
                                        >
                                            {labelForType(item.impact_type)}
                                        </Badge>
                                        {item.type && (
                                            <span style={{ fontSize: "11px", color: "var(--text-muted)", textTransform: "capitalize" }}>
                                                {item.type}
                                            </span>
                                        )}
                                    </div>

                                    {item.reason && (
                                        <span style={{ fontSize: "11.5px", color: "var(--text-secondary)", lineHeight: 1.4 }}>
                                            {item.reason}
                                        </span>
                                    )}

                                    {item.file && (
                                        <div style={{ display: "flex", alignItems: "center", gap: "4px", fontSize: "11px", color: "var(--text-muted)", fontFamily: "monospace" }}>
                                            <FileCode size={11} color="var(--primary)" />
                                            <span>
                                                {item.file}
                                                {item.line_start != null
                                                    ? item.line_end != null && item.line_end !== item.line_start
                                                        ? `:${item.line_start}-${item.line_end}`
                                                        : `:${item.line_start}`
                                                    : ""}
                                            </span>
                                        </div>
                                    )}
                                </div>

                                <span
                                    className="font-mono"
                                    style={{
                                        fontSize: "10px",
                                        fontWeight: 700,
                                        padding: "2px 6px",
                                        borderRadius: "9999px",
                                        background: "rgba(255, 255, 255, 0.05)",
                                        color: "var(--text-secondary)",
                                        border: "1px solid var(--card-border)",
                                        flexShrink: 0,
                                    }}
                                >
                                    hop {item.depth}
                                </span>
                            </div>
                        ))}
                    </div>
                )}
            </Card>
        </div>
    );
}

export default ImpactResult;
