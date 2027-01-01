import { Network, ArrowRight } from "lucide-react";
import Card from "../common/Card";

function ArchitecturalResultsPanel({ graphEvidence = [] }) {
    const paths = Array.isArray(graphEvidence) ? graphEvidence : [];

    return (
        <Card className="arch-results-card">
            <div className="arch-results-header">
                <div className="arch-results-title-row">
                    <div className="icon-accent">
                        <Network size={14} strokeWidth={2.2} />
                    </div>
                    <span className="arch-results-title">Graph Evidence Paths</span>
                </div>
                <span className="arch-results-tag font-mono">
                    {paths.length} PATH{paths.length === 1 ? "" : "S"}
                </span>
            </div>

            {paths.length === 0 ? (
                <div className="arch-empty-note">
                    No Neo4j graph evidence paths returned for this search query.
                </div>
            ) : (
                <div className="arch-paths-list">
                    {paths.slice(0, 8).map((ev, idx) => {
                        const entityIds = Array.isArray(ev.path?.entity_ids)
                            ? ev.path.entity_ids
                            : [ev.entity_id].filter(Boolean);
                        const rels = Array.isArray(ev.path?.relationships)
                            ? ev.path.relationships
                            : [];

                        return (
                            <div key={`${ev.entity_id}-${idx}`} className="arch-flow-diagram">
                                {entityIds.map((entityId, stepIdx) => (
                                    <div key={`${entityId}-${stepIdx}`} className="arch-flow-step">
                                        <div className="arch-flow-node">
                                            <span className="arch-node-indicator" />
                                            <div className="arch-node-text">
                                                <span className="arch-node-name font-mono">
                                                    {entityId}
                                                </span>
                                                <span className="arch-node-type font-mono">
                                                    {stepIdx === entityIds.length - 1
                                                        ? ev.entity_kind || "symbol"
                                                        : `hop ${stepIdx + 1}`}
                                                </span>
                                            </div>
                                        </div>

                                        {stepIdx < entityIds.length - 1 && (
                                            <div className="arch-flow-arrow">
                                                <ArrowRight size={13} className="flow-arrow-icon" />
                                                {rels[stepIdx] && (
                                                    <span className="arch-rel-tag font-mono">
                                                        {rels[stepIdx]}
                                                    </span>
                                                )}
                                            </div>
                                        )}
                                    </div>
                                ))}
                            </div>
                        );
                    })}
                </div>
            )}

            <style>{`
                .arch-results-card {
                    padding: 16px 18px;
                    background: #15161B !important;
                    border: 1px solid rgba(255, 255, 255, 0.08) !important;
                    border-radius: 16px !important;
                    display: flex;
                    flex-direction: column;
                    gap: 12px;
                    margin-top: 14px;
                }
                .arch-results-header {
                    display: flex;
                    align-items: center;
                    justify-content: space-between;
                }
                .arch-results-title-row {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                }
                .arch-results-title {
                    font-size: 13.5px;
                    font-weight: 700;
                    color: #F5F5F7;
                }
                .arch-results-tag {
                    font-size: 10px;
                    color: var(--secondary-text);
                    letter-spacing: 0.05em;
                }
                .arch-empty-note {
                    font-size: 12px;
                    color: var(--secondary-text);
                    padding: 12px 14px;
                    background: #090A0D;
                    border: 1px solid rgba(255, 255, 255, 0.06);
                    border-radius: 10px;
                }
                .arch-paths-list {
                    display: flex;
                    flex-direction: column;
                    gap: 8px;
                }
                .arch-flow-diagram {
                    display: flex;
                    align-items: center;
                    background: #090A0D;
                    border: 1px solid rgba(255, 255, 255, 0.06);
                    border-radius: 10px;
                    padding: 10px 12px;
                    flex-wrap: wrap;
                    gap: 8px;
                }
                .arch-flow-step {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                }
                .arch-flow-node {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                    background: #15161B;
                    border: 1px solid rgba(255, 255, 255, 0.1);
                    border-radius: 8px;
                    padding: 6px 10px;
                }
                .arch-node-indicator {
                    width: 6px;
                    height: 6px;
                    border-radius: 50%;
                    background-color: #FF3548;
                    flex-shrink: 0;
                }
                .arch-node-text {
                    display: flex;
                    flex-direction: column;
                    gap: 1px;
                }
                .arch-node-name {
                    font-size: 11px;
                    font-weight: 600;
                    color: #F5F5F7;
                    word-break: break-all;
                }
                .arch-node-type {
                    font-size: 9px;
                    color: var(--secondary-text);
                    text-transform: uppercase;
                }
                .arch-flow-arrow {
                    display: inline-flex;
                    align-items: center;
                    gap: 4px;
                    color: var(--bright-red);
                }
                .arch-rel-tag {
                    font-size: 9px;
                    color: var(--secondary-text);
                }
            `}</style>
        </Card>
    );
}

export default ArchitecturalResultsPanel;
