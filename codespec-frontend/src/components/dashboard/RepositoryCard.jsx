import { GitBranch, FolderGit2, Clock, Layers } from "lucide-react";
import Card from "../common/Card";

function RepositoryCard({ repository }) {
    if (!repository) {
        return (
            <Card className="repo-header-card">
                <div className="repo-header-main">
                    <div className="repo-header-identity">
                        <div className="repo-github-wrap">
                            <FolderGit2 size={20} />
                        </div>
                        <div className="repo-title-wrap">
                            <span className="repo-title-name">No Repository Selected</span>
                            <span className="repo-desc-sub">
                                Ingest or select a repository to display live workspace metrics.
                            </span>
                        </div>
                    </div>
                </div>
                <style>{repoCardStyles}</style>
            </Card>
        );
    }

    const fileCount =
        typeof repository.file_count === "number"
            ? repository.file_count.toLocaleString()
            : typeof repository.metrics?.files === "number"
            ? repository.metrics.files.toLocaleString()
            : "—";

    return (
        <Card className="repo-header-card">
            <div className="repo-header-main">
                <div className="repo-header-identity">
                    <div className="repo-github-wrap">
                        <FolderGit2 size={20} />
                    </div>
                    <div className="repo-title-wrap">
                        <div className="repo-title-row">
                            <span className="repo-title-name">{repository.name}</span>
                            <span className="repo-ready-pill font-mono">
                                <span className="status-dot-green" />
                                {repository.status || "—"}
                            </span>
                        </div>
                        <span className="repo-desc-sub font-mono">
                            {repository.url || "No URL"}
                        </span>
                    </div>
                </div>

                <div className="repo-header-meta">
                    <div className="meta-item">
                        <GitBranch size={13} className="meta-icon-red" />
                        <span className="meta-label">Branch:</span>
                        <span className="meta-value branch-tag-red">
                            {repository.branch || "—"}
                        </span>
                    </div>

                    <div className="meta-divider" />

                    <div className="meta-item">
                        <Layers size={13} className="meta-icon-red" />
                        <span className="meta-label">Files:</span>
                        <span className="meta-value font-mono">{fileCount}</span>
                    </div>

                    <div className="meta-divider" />

                    <div className="meta-item">
                        <Clock size={13} className="meta-icon-red" />
                        <span className="meta-label">Status:</span>
                        <span className="meta-value">{repository.lastIndexed || "—"}</span>
                    </div>
                </div>
            </div>

            <style>{repoCardStyles}</style>
        </Card>
    );
}

const repoCardStyles = `
                .repo-header-card {
                    padding: 14px 18px;
                    border-radius: 16px;
                    background: #15161B !important;
                    border: 1px solid rgba(255, 255, 255, 0.08) !important;
                    margin-bottom: 16px;
                }
                .repo-header-main {
                    display: flex;
                    align-items: center;
                    justify-content: space-between;
                    flex-wrap: wrap;
                    gap: 14px;
                }
                .repo-header-identity {
                    display: flex;
                    align-items: center;
                    gap: 12px;
                }
                .repo-github-wrap {
                    width: 38px;
                    height: 38px;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    background: #1A1B22;
                    border: 1px solid rgba(255, 255, 255, 0.1);
                    border-radius: 10px;
                    color: #F5F5F7;
                    flex-shrink: 0;
                    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.4);
                }
                .repo-title-wrap {
                    display: flex;
                    flex-direction: column;
                    gap: 4px;
                }
                .repo-title-row {
                    display: flex;
                    align-items: center;
                    gap: 10px;
                }
                .repo-title-name {
                    font-size: 15.5px;
                    font-weight: 800;
                    color: #F5F5F7;
                    letter-spacing: -0.3px;
                }
                .repo-ready-pill {
                    display: inline-flex;
                    align-items: center;
                    gap: 5px;
                    font-size: 10.5px;
                    font-weight: 600;
                    padding: 2px 8px;
                    border-radius: 9999px;
                    background: rgba(16, 185, 129, 0.14);
                    color: #10B981;
                    border: 1px solid rgba(16, 185, 129, 0.3);
                }
                .status-dot-green {
                    width: 5px;
                    height: 5px;
                    border-radius: 50%;
                    background: #10B981;
                    box-shadow: 0 0 6px #10B981;
                }
                .repo-desc-sub {
                    font-size: 11.5px;
                    color: #A1A1AC;
                }
                .repo-header-meta {
                    display: flex;
                    align-items: center;
                    gap: 14px;
                    flex-wrap: wrap;
                    background: #101115;
                    border: 1px solid rgba(255, 255, 255, 0.08);
                    border-radius: 10px;
                    padding: 7px 16px;
                }
                .meta-item {
                    display: flex;
                    align-items: center;
                    gap: 6px;
                    font-size: 11.5px;
                }
                .meta-icon-red {
                    color: #FF3548;
                    flex-shrink: 0;
                }
                .meta-label {
                    color: #8E8E98;
                    font-weight: 500;
                }
                .meta-value {
                    color: #F5F5F7;
                    font-weight: 600;
                }
                .branch-tag-red {
                    color: #FF3548;
                    font-family: "JetBrains Mono", monospace;
                    font-weight: 700;
                }
                .font-mono {
                    font-family: "JetBrains Mono", monospace;
                    font-size: 11.5px;
                }
                .meta-divider {
                    width: 1px;
                    height: 14px;
                    background: rgba(255, 255, 255, 0.08);
                }
`;

export default RepositoryCard;
