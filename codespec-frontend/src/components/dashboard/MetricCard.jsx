import { Files, Server, Boxes, Code2, Package } from "lucide-react";
import Card from "../common/Card";

function MetricMiniChart({ series = [] }) {
    const hasData = Array.isArray(series) && series.length >= 2;
    if (!hasData) {
        return (
            <div className="mini-chart-wrap" aria-hidden="true">
                <svg viewBox="0 0 140 45" preserveAspectRatio="none" className="mini-chart-svg">
                    <line
                        x1="0"
                        y1="36"
                        x2="140"
                        y2="36"
                        stroke="rgba(255, 255, 255, 0.1)"
                        strokeWidth="1.2"
                        strokeDasharray="4 4"
                    />
                </svg>
            </div>
        );
    }

    const maxVal = Math.max(...series, 1);
    const stepX = 140 / (series.length - 1);
    const points = series.map((v, i) => `${(i * stepX).toFixed(1)},${(38 - (v / maxVal) * 28).toFixed(1)}`);
    const linePath = `M ${points.join(" L ")}`;
    const areaPath = `${linePath} L 140,45 L 0,45 Z`;

    return (
        <div className="mini-chart-wrap" aria-hidden="true">
            <svg viewBox="0 0 140 45" preserveAspectRatio="none" className="mini-chart-svg">
                <defs>
                    <linearGradient id="dynamicMetricGrad" x1="0%" y1="0%" x2="0%" y2="100%">
                        <stop offset="0%" stopColor="#FF3548" stopOpacity="0.35" />
                        <stop offset="100%" stopColor="#E32636" stopOpacity="0.0" />
                    </linearGradient>
                </defs>
                <path d={areaPath} fill="url(#dynamicMetricGrad)" />
                <path d={linePath} fill="none" stroke="#FF3548" strokeWidth="1.8" />
            </svg>
        </div>
    );
}

function getMetricIcon(type) {
    switch (type) {
        case "files":
            return Files;
        case "services":
            return Server;
        case "apis":
            return Boxes;
        case "functions":
            return Code2;
        case "dependencies":
            return Package;
        default:
            return Files;
    }
}

function MetricCard({ label, value = "—", trendValue, trendText, series, iconType = "files" }) {
    const Icon = getMetricIcon(iconType);

    return (
        <Card className="metric-card-container">
            <div className="metric-card-inner">
                <div className="metric-card-header">
                    <span className="metric-card-label">{label}</span>
                    <div className="metric-icon-badge">
                        <Icon size={14} strokeWidth={2.2} />
                    </div>
                </div>

                <div className="metric-card-value font-mono">{value}</div>

                <div className="metric-card-trend">
                    {trendValue ? <span className="trend-green font-mono">{trendValue}</span> : null}
                    <span className="trend-text">{trendText || "Live snapshot"}</span>
                </div>
            </div>

            <MetricMiniChart series={series} />

            <style>{`
                .cs-card.metric-card-container {
                    background:
                        radial-gradient(circle at top left, rgba(227, 38, 54, 0.12), transparent 42%),
                        linear-gradient(145deg, #15161d 0%, #101116 62%, #111217 100%) !important;
                    border: 1px solid rgba(227, 38, 54, 0.16) !important;
                    border-radius: 16px !important;
                    position: relative;
                    overflow: hidden;
                    height: 100%;
                    min-height: 116px;
                    display: flex;
                    flex-direction: column;
                    justify-content: space-between;
                    transition: all var(--duration-fast) ease;
                    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.38), inset 0 1px rgba(255, 255, 255, 0.025) !important;
                }
                .cs-card.metric-card-container:hover {
                    border-color: rgba(227, 38, 54, 0.45) !important;
                    transform: translateY(-2px);
                    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.6), 0 0 20px rgba(227, 38, 54, 0.2) !important;
                }
                .metric-card-inner {
                    padding: 14px 16px 14px 16px;
                    position: relative;
                    z-index: 2;
                    height: 100%;
                    overflow: hidden;
                    display: flex;
                    flex-direction: column;
                    justify-content: space-between;
                }
                .metric-card-header {
                    display: flex;
                    align-items: center;
                    justify-content: space-between;
                    margin-bottom: 6px;
                }
                .metric-card-label {
                    font-size: 11.5px;
                    font-weight: 600;
                    color: #A1A1AC;
                }
                .metric-icon-badge {
                    width: 26px;
                    height: 26px;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    border-radius: 8px;
                    background: rgba(227, 38, 54, 0.14);
                    border: 1px solid rgba(227, 38, 54, 0.35);
                    color: #FF3548;
                    flex-shrink: 0;
                }
                .metric-card-value {
                    font-size: 26px;
                    font-weight: 800;
                    color: #F5F5F7;
                    letter-spacing: -0.6px;
                    line-height: 1.1;
                }
                .metric-card-trend {
                    display: flex;
                    align-items: baseline;
                    gap: 5px;
                    margin-top: 6px;
                    font-size: 11px;
                }
                .trend-green {
                    color: #10B981;
                    font-weight: 700;
                }
                .trend-text {
                    color: #8E8E98;
                }
                .mini-chart-wrap {
                    position: absolute;
                    bottom: 0;
                    right: 0;
                    width: 100%;
                    height: 48px;
                    pointer-events: none;
                    z-index: 1;
                }
                .mini-chart-svg {
                    width: 100%;
                    height: 100%;
                    display: block;
                }
            `}</style>
        </Card>
    );
}

export default MetricCard;
