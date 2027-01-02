import { useState, useRef, useEffect, useCallback } from "react";
import {
    ArrowUp,
    FolderGit2,
    Loader2,
    FileCode,
    Copy,
    Check,
    Layers,
    ChevronDown,
    ChevronUp,
    Trash2,
    Sparkles,
    Network,
    FileText,
    Plus,
    User,
    X,
    Database,
    PanelRightClose,
    PanelRightOpen,
    MessageSquare,
} from "lucide-react";
import useRepositoryStore from "../store/repositoryStore";
import chatApi from "../services/chatApi";
import ragApi from "../services/ragApi";
import { getApiErrorMessage } from "../services/api";
import Badge from "../components/common/Badge";

// Red Hexagonal Brand Mark Icon for CodeSpec AI in chat stream
function BrandHexIcon({ size = 16 }) {
    return (
        <svg
            width={size}
            height={size}
            viewBox="0 0 24 24"
            fill="none"
            xmlns="http://www.w3.org/2000/svg"
        >
            <path d="M12 2L20.66 7V17L12 22L3.34 17V7L12 2Z" fill="#FF3548" />
            <path d="M12 6L17.2 9V15L12 18L6.8 15V9L12 6Z" fill="#15161B" />
            <circle cx="12" cy="12" r="2" fill="#FF3548" />
        </svg>
    );
}

const QUICK_SUGGESTIONS = [
    {
        id: "surprise",
        icon: Sparkles,
        label: "Break down the architecture",
        prompt: "Give me an architectural breakdown of this codebase, highlighting key services, main dependencies, and unexpected patterns.",
    },
    {
        id: "trace",
        icon: Network,
        label: "Trace request data flow",
        prompt: "Trace the request flow from the React frontend client through the API Gateway, services, and down to the database and cache.",
    },
    {
        id: "summarise",
        icon: FileText,
        label: "Summarise this repository",
        prompt: "Provide an executive summary of this repository: its architecture, primary dependencies, and potential risks.",
    },
];

function CodeSnippet({ snippet, language }) {
    const [copied, setCopied] = useState(false);

    if (!snippet) return null;

    const handleCopy = () => {
        navigator.clipboard.writeText(snippet);
        setCopied(true);
        setTimeout(() => setCopied(false), 1800);
    };

    return (
        <div className="chat-code-block">
            <div className="chat-code-header">
                <span className="font-mono">{language || "code"}</span>
                <button
                    type="button"
                    onClick={handleCopy}
                    className="chat-copy-btn font-mono"
                >
                    {copied ? <Check size={11} /> : <Copy size={11} />}
                    <span>{copied ? "Copied" : "Copy"}</span>
                </button>
            </div>
            <pre className="chat-code-pre">{snippet}</pre>
        </div>
    );
}

// Source Reference Card (aligned with ChatSource: { file_path, symbols, start_line, end_line })
function SourceCard({ source, index }) {
    const [expanded, setExpanded] = useState(false);
    const [copied, setCopied] = useState(false);

    const filePath = source?.file_path || source?.file;
    if (!filePath) return null;

    const startLine = source.start_line ?? source.line ?? null;
    const endLine = source.end_line ?? source.endLine ?? null;
    const symbols = Array.isArray(source.symbols)
        ? source.symbols.filter(Boolean)
        : source.symbol
        ? [source.symbol]
        : [];

    const lineText = startLine
        ? endLine && endLine !== startLine
            ? `:${startLine}-${endLine}`
            : `:${startLine}`
        : "";
    const fullRef = `${filePath}${lineText}`;

    const handleCopy = (e) => {
        e.stopPropagation();
        navigator.clipboard.writeText(fullRef);
        setCopied(true);
        setTimeout(() => setCopied(false), 1800);
    };

    return (
        <div className="source-ref-card">
            <div
                onClick={() => source.snippet && setExpanded((prev) => !prev)}
                className="source-ref-header"
            >
                <div style={{ display: "flex", alignItems: "center", gap: "6px", minWidth: 0 }}>
                    <span className="source-index-num font-mono">{index + 1}</span>
                    <FileCode size={13} style={{ color: "var(--bright-red)", flexShrink: 0 }} />
                    <span className="source-file-path font-mono">{filePath}</span>
                    {lineText && <span className="source-line-num font-mono">{lineText}</span>}
                </div>

                <div style={{ display: "flex", alignItems: "center", gap: "6px", flexShrink: 0 }}>
                    {symbols.length > 0 && (
                        <span className="source-module-badge font-mono">
                            <Layers size={10} />
                            {symbols.join(", ")}
                        </span>
                    )}

                    <button
                        type="button"
                        onClick={handleCopy}
                        title="Copy path"
                        className="source-icon-copy"
                    >
                        {copied ? <Check size={11} /> : <Copy size={11} />}
                    </button>

                    {source.snippet && (
                        <span style={{ color: "var(--secondary-text)", display: "flex", alignItems: "center" }}>
                            {expanded ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
                        </span>
                    )}
                </div>
            </div>

            {expanded && source.snippet && (
                <CodeSnippet snippet={source.snippet} language={source.language} />
            )}
        </div>
    );
}

function MessageBubble({ message }) {
    const isUser = message.role === "user";
    const isNotImplemented = message.status === 501 || message.notImplemented;
    const isError = message.isError;

    return (
        <div className={`chat-message-row ${isUser ? "user-row" : "assistant-row"}`}>
            <div className={`chat-avatar ${isUser ? "user-avatar" : "assistant-avatar"}`}>
                {isUser ? <User size={15} /> : <BrandHexIcon size={16} />}
            </div>

            <div className="chat-bubble-container">
                <div className="chat-sender-line">
                    <span className="chat-sender-name">{isUser ? "You" : "CodeSpec AI"}</span>
                    {!isUser && isNotImplemented && (
                        <Badge variant="warning" className="ai-core-badge font-mono">
                            HTTP 501 NOT IMPLEMENTED
                        </Badge>
                    )}
                    {!isUser && isError && !isNotImplemented && (
                        <Badge variant="danger" className="ai-core-badge font-mono">
                            REQUEST FAILED
                        </Badge>
                    )}
                    {!isUser && !isNotImplemented && !isError && (
                        <Badge variant="primary" className="ai-core-badge font-mono">
                            {message.model || "INTELLIGENCE AGENT"}
                        </Badge>
                    )}
                </div>

                <div
                    className={`chat-bubble-card ${isUser ? "user-bubble" : "assistant-bubble"}`}
                    style={
                        isNotImplemented
                            ? { borderColor: "rgba(245, 158, 11, 0.45)", background: "rgba(245, 158, 11, 0.08)" }
                            : isError
                            ? { borderColor: "rgba(255, 53, 72, 0.45)", background: "rgba(255, 53, 72, 0.08)" }
                            : undefined
                    }
                >
                    <div className="chat-bubble-text" style={{ whiteSpace: "pre-wrap" }}>
                        {message.content}
                    </div>

                    {message.retrieval && (
                        <div className="chat-sources-block">
                            <span className="chat-sources-heading font-mono">
                                RETRIEVAL SUMMARY: {message.retrieval.qdrant_results ?? 0} Qdrant chunks ·{" "}
                                {message.retrieval.neo4j_results ?? 0} Neo4j paths
                                {message.complete === false
                                    ? ` · truncated (${message.completion_reason || "incomplete"})`
                                    : ""}
                            </span>
                        </div>
                    )}

                    {message.sources && message.sources.length > 0 && (
                        <div className="chat-sources-block">
                            <span className="chat-sources-heading font-mono">
                                SOURCE CITATIONS ({message.sources.length})
                            </span>
                            <div className="chat-sources-list">
                                {message.sources.map((src, i) => (
                                    <SourceCard key={i} source={src} index={i} />
                                ))}
                            </div>
                        </div>
                    )}
                </div>
            </div>
        </div>
    );
}

function SystemQA() {
    const { activeRepository, repositories, setActiveRepository, fetchRepositories, hasLoaded } =
        useRepositoryStore();

    const [sessions, setSessions] = useState([]); // [{ id, title, messages, updatedAt }]
    const [activeSessionId, setActiveSessionId] = useState(null);
    const [messages, setMessages] = useState([]);
    const [inputValue, setInputValue] = useState("");
    const [isLoading, setIsLoading] = useState(false);
    const [attachedFile, setAttachedFile] = useState(null); // { name, content }
    const [ragPreview, setRagPreview] = useState(null);
    const [isPreviewLoading, setIsPreviewLoading] = useState(false);
    const [ragError, setRagError] = useState(null);
    const [historyOpen, setHistoryOpen] = useState(true);

    const readyRepositories = repositories.filter((r) => r.status === "Ready");
    const currentRepo =
        activeRepository?.status === "Ready"
            ? activeRepository
            : readyRepositories[0] || activeRepository;

    const inputRef = useRef(null);
    const fileInputRef = useRef(null);
    const messagesEndRef = useRef(null);

    const hasMessages = messages.length > 0;

    useEffect(() => {
        if (!hasLoaded) {
            fetchRepositories();
        }
    }, [hasLoaded, fetchRepositories]);

    useEffect(() => {
        if (hasMessages) {
            messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
        }
    }, [messages, isLoading, hasMessages]);

    const syncSessionMessages = useCallback((sessionId, title, nextMessages) => {
        setSessions((prev) => {
            const exists = prev.some((s) => s.id === sessionId);
            if (exists) {
                return prev.map((s) =>
                    s.id === sessionId ? { ...s, messages: nextMessages, updatedAt: Date.now() } : s
                );
            }
            return [{ id: sessionId, title, messages: nextMessages, updatedAt: Date.now() }, ...prev];
        });
    }, []);

    const handleFilePicked = async (event) => {
        const file = event.target.files?.[0];
        event.target.value = "";
        if (!file) return;
        try {
            const text = await file.text();
            setAttachedFile({ name: file.name, content: text.slice(0, 6000) });
        } catch {
            setAttachedFile({ name: file.name, content: "" });
        }
    };

    const handlePreviewContext = useCallback(async () => {
        const question = inputValue.trim();
        if (!question) return;
        if (!currentRepo?.url) {
            setRagError("Select an ingested repository before previewing RAG context.");
            return;
        }
        setIsPreviewLoading(true);
        setRagError(null);
        try {
            const data = await ragApi.buildContext({
                repo_url: currentRepo.url,
                query: question,
            });
            setRagPreview(data);
        } catch (err) {
            setRagPreview(null);
            setRagError(
                getApiErrorMessage(err, "Failed to load grounded context from /api/v1/rag/context.")
            );
        } finally {
            setIsPreviewLoading(false);
        }
    }, [inputValue, currentRepo?.url]);

    const handleRepoChange = (e) => {
        const repoId = e.target.value;
        const found = repositories.find((r) => r.id === repoId);
        if (found) {
            setActiveRepository(found);
        }
    };

    const handleNewChat = () => {
        setActiveSessionId(null);
        setMessages([]);
        setInputValue("");
        setRagPreview(null);
        setRagError(null);
        setAttachedFile(null);
        setTimeout(() => inputRef.current?.focus(), 50);
    };

    const handleSelectSession = (session) => {
        setActiveSessionId(session.id);
        setMessages(session.messages || []);
        setRagPreview(null);
        setRagError(null);
    };

    const handleDeleteSession = (e, sessionId) => {
        e.stopPropagation();
        setSessions((prev) => prev.filter((s) => s.id !== sessionId));
        if (activeSessionId === sessionId) {
            handleNewChat();
        }
    };

    const handleSubmit = useCallback(
        async (customText) => {
            const question = (customText || inputValue).trim();
            if (!question || isLoading) return;

            const sessionId = activeSessionId || `chat-${Date.now()}`;
            const sessionTitle = question.length > 38 ? `${question.slice(0, 38)}…` : question;
            if (!activeSessionId) {
                setActiveSessionId(sessionId);
            }

            const userMessage = {
                id: `msg-${Date.now()}-user`,
                role: "user",
                content: question,
                timestamp: Date.now(),
            };

            const withUser = [...messages, userMessage];
            setMessages(withUser);
            syncSessionMessages(sessionId, sessionTitle, withUser);
            setInputValue("");

            if (!currentRepo?.url) {
                const errMsg = {
                    id: `msg-${Date.now()}-error`,
                    role: "assistant",
                    isError: true,
                    content: "Please select an ingested repository before asking a question.",
                    sources: [],
                    timestamp: Date.now(),
                };
                const updated = [...withUser, errMsg];
                setMessages(updated);
                syncSessionMessages(sessionId, sessionTitle, updated);
                return;
            }

            setIsLoading(true);

            const effectiveQuestion = attachedFile?.content
                ? `${question}\n\n[Attached file: ${attachedFile.name}]\n${attachedFile.content}`
                : attachedFile?.name
                ? `${question}\n\n[Attached file: ${attachedFile.name}]`
                : question;

            try {
                const response = await chatApi.ask({
                    repository_url: currentRepo.url,
                    question: effectiveQuestion.slice(0, 4000),
                });

                let reply;
                if (response?.notImplemented || response?.status === 501) {
                    reply = {
                        id: `msg-${Date.now()}-501`,
                        role: "assistant",
                        notImplemented: true,
                        status: 501,
                        content:
                            response.message ||
                            "POST /api/v1/chat/ask returned HTTP 501 (Not Implemented). No answer was generated.",
                        sources: [],
                        timestamp: Date.now(),
                    };
                } else {
                    reply = {
                        id: `msg-${Date.now()}-ai`,
                        role: "assistant",
                        content: response.answer || "No response received.",
                        sources: Array.isArray(response.sources) ? response.sources : [],
                        retrieval: response.retrieval || null,
                        model: response.model || null,
                        complete: response.complete,
                        completion_reason: response.completion_reason || null,
                        timestamp: Date.now(),
                    };
                }

                const updated = [...withUser, reply];
                setMessages(updated);
                syncSessionMessages(sessionId, sessionTitle, updated);
            } catch (err) {
                const errMsg = {
                    id: `msg-${Date.now()}-error`,
                    role: "assistant",
                    isError: true,
                    status: err?.response?.status ?? null,
                    content: getApiErrorMessage(
                        err,
                        "Chat request failed. Verify the backend and LLM service are running."
                    ),
                    sources: [],
                    timestamp: Date.now(),
                };
                const updated = [...withUser, errMsg];
                setMessages(updated);
                syncSessionMessages(sessionId, sessionTitle, updated);
            } finally {
                setIsLoading(false);
                setAttachedFile(null);
            }
        },
        [inputValue, isLoading, currentRepo?.url, attachedFile, activeSessionId, messages, syncSessionMessages]
    );

    const handleKeyDown = (e) => {
        if (e.key === "Enter" && !e.shiftKey) {
            e.preventDefault();
            handleSubmit();
        }
    };

    const renderComposer = () => (
        <div className="qa-pill-composer-wrap">
            {attachedFile && (
                <div className="qa-attached-chip">
                    <FileText size={12} />
                    <span className="font-mono">{attachedFile.name}</span>
                    <button
                        type="button"
                        onClick={() => setAttachedFile(null)}
                        className="qa-chip-remove"
                        title="Remove attached file"
                    >
                        <X size={12} />
                    </button>
                </div>
            )}

            <div className="qa-pill-composer">
                <button
                    type="button"
                    className="qa-pill-icon-btn"
                    title="Attach or import local file into context"
                    onClick={() => fileInputRef.current?.click()}
                >
                    <Plus size={18} strokeWidth={2.2} />
                </button>

                <input
                    ref={inputRef}
                    type="text"
                    value={inputValue}
                    onChange={(e) => setInputValue(e.target.value)}
                    onKeyDown={handleKeyDown}
                    placeholder="Ask anything..."
                    disabled={isLoading}
                    className="qa-pill-input"
                />

                <button
                    type="button"
                    className={`qa-pill-icon-btn qa-context-btn ${ragPreview ? "active" : ""}`}
                    title="Preview retrieved RAG context (POST /api/v1/rag/context)"
                    onClick={handlePreviewContext}
                    disabled={!inputValue.trim() || isPreviewLoading}
                >
                    {isPreviewLoading ? <Loader2 size={15} className="spin-icon" /> : <Database size={15} />}
                </button>

                <button
                    type="button"
                    onClick={() => handleSubmit()}
                    disabled={!inputValue.trim() || isLoading}
                    className={`qa-pill-send-btn ${inputValue.trim() ? "ready" : ""}`}
                    title="Send message"
                >
                    {isLoading ? (
                        <Loader2 size={15} className="spin-icon" />
                    ) : (
                        <ArrowUp size={16} strokeWidth={2.4} />
                    )}
                </button>
            </div>

            {(ragError || ragPreview) && (
                <div className="qa-rag-preview">
                    <div className="qa-rag-preview-head">
                        <span className="font-mono">
                            {ragError
                                ? "RAG CONTEXT ERROR"
                                : `CONTEXT PREVIEW: ${ragPreview.items?.length || 0} chunks · ${
                                      ragPreview.graph_evidence?.length || 0
                                  } paths`}
                        </span>
                        <button
                            type="button"
                            className="qa-chip-remove"
                            onClick={() => {
                                setRagPreview(null);
                                setRagError(null);
                            }}
                            title="Close context preview"
                        >
                            <X size={13} />
                        </button>
                    </div>
                    {ragError ? (
                        <p className="qa-rag-error">{ragError}</p>
                    ) : (
                        <div className="qa-rag-list">
                            {(ragPreview.items || []).length === 0 ? (
                                <span className="qa-rag-empty">
                                    No matching chunks returned for this query.
                                </span>
                            ) : (
                                (ragPreview.items || []).map((item) => (
                                    <div key={item.chunk_id || item.entity_id} className="qa-rag-item font-mono">
                                        {item.file_path}:{item.start_line}-{item.end_line} ({item.entity_name})
                                    </div>
                                ))
                            )}
                        </div>
                    )}
                </div>
            )}
        </div>
    );

    return (
        <div className="system-qa-layout">
            <input
                ref={fileInputRef}
                type="file"
                accept=".py,.js,.jsx,.ts,.tsx,.java,.go,.rs,.md,.txt,.json,.yaml,.yml,.toml,.css,.html"
                style={{ display: "none" }}
                onChange={handleFilePicked}
            />

            {/* Main Chat Area */}
            <div className="qa-main-pane">
                {/* Slim top controls */}
                <div className="qa-slim-topbar">
                    <div className="qa-repo-select-wrap">
                        <FolderGit2 size={13} style={{ color: "var(--bright-red)" }} />
                        <select
                            value={currentRepo?.id || ""}
                            onChange={handleRepoChange}
                            className="qa-repo-select font-mono"
                            title="Select active repository"
                        >
                            {repositories.length === 0 && <option value="">No repository</option>}
                            {repositories.map((repo) => (
                                <option key={repo.id} value={repo.id}>
                                    {repo.name}
                                </option>
                            ))}
                        </select>
                    </div>

                    <div className="qa-slim-actions">
                        {hasMessages && (
                            <button
                                type="button"
                                onClick={handleNewChat}
                                className="qa-ghost-btn"
                                title="Start a new chat"
                            >
                                <Plus size={14} />
                                <span>New chat</span>
                            </button>
                        )}
                        <button
                            type="button"
                            onClick={() => setHistoryOpen((prev) => !prev)}
                            className="qa-ghost-btn"
                            title={historyOpen ? "Hide chat history" : "Show chat history"}
                        >
                            {historyOpen ? <PanelRightClose size={15} /> : <PanelRightOpen size={15} />}
                        </button>
                    </div>
                </div>

                {!hasMessages ? (
                    <div className="qa-empty-centered">
                        <h1 className="qa-empty-heading">How can I help today?</h1>

                        {renderComposer()}

                        <div className="qa-minimal-suggestions">
                            {QUICK_SUGGESTIONS.map(({ id, icon: Icon, label, prompt }) => (
                                <button
                                    key={id}
                                    type="button"
                                    onClick={() => handleSubmit(prompt)}
                                    className="qa-suggestion-row"
                                >
                                    <Icon size={15} className="qa-suggestion-icon" />
                                    <span>{label}</span>
                                </button>
                            ))}
                        </div>
                    </div>
                ) : (
                    <div className="qa-conversation-column">
                        <div className="chat-messages-stream">
                            {messages.map((msg) => (
                                <MessageBubble key={msg.id} message={msg} />
                            ))}

                            {isLoading && (
                                <div className="chat-message-row assistant-row">
                                    <div className="chat-avatar assistant-avatar">
                                        <BrandHexIcon size={16} />
                                    </div>
                                    <div className="chat-bubble-card assistant-bubble loading-bubble">
                                        <Loader2 size={15} className="spin-icon" />
                                        <span>Reasoning across indexed AST &amp; dependency graphs...</span>
                                    </div>
                                </div>
                            )}

                            <div ref={messagesEndRef} />
                        </div>

                        <div className="qa-docked-composer">{renderComposer()}</div>
                    </div>
                )}
            </div>

            {/* Right Docked Chat History Sidebar */}
            {historyOpen && (
                <aside className="qa-history-sidebar" aria-label="Chat history">
                    <div className="qa-history-header">
                        <span className="qa-history-title">History</span>
                        <button
                            type="button"
                            onClick={handleNewChat}
                            className="qa-history-new-btn"
                            title="New conversation"
                        >
                            <Plus size={14} />
                        </button>
                    </div>

                    <div className="qa-history-list">
                        {sessions.length === 0 ? (
                            <div className="qa-history-empty">No conversations yet.</div>
                        ) : (
                            sessions.map((session) => (
                                <div
                                    key={session.id}
                                    role="button"
                                    tabIndex={0}
                                    onClick={() => handleSelectSession(session)}
                                    onKeyDown={(e) => {
                                        if (e.key === "Enter" || e.key === " ") {
                                            e.preventDefault();
                                            handleSelectSession(session);
                                        }
                                    }}
                                    className={`qa-history-item ${
                                        activeSessionId === session.id ? "active" : ""
                                    }`}
                                >
                                    <MessageSquare size={13} className="qa-history-item-icon" />
                                    <span className="qa-history-item-title">{session.title}</span>
                                    <button
                                        type="button"
                                        onClick={(e) => handleDeleteSession(e, session.id)}
                                        className="qa-history-del-btn"
                                        title="Remove conversation"
                                    >
                                        <Trash2 size={12} />
                                    </button>
                                </div>
                            ))
                        )}
                    </div>
                </aside>
            )}

            <style>{`
                .system-qa-layout {
                    display: flex;
                    width: 100%;
                    height: calc(100vh - var(--topbar-height) - var(--page-top-gap) - var(--content-padding));
                    min-height: 520px;
                    gap: 14px;
                }

                .qa-main-pane {
                    flex: 1;
                    min-width: 0;
                    display: flex;
                    flex-direction: column;
                    position: relative;
                }

                .qa-slim-topbar {
                    display: flex;
                    align-items: center;
                    justify-content: space-between;
                    gap: 10px;
                    padding-bottom: 10px;
                    flex-shrink: 0;
                }

                .qa-slim-actions {
                    display: flex;
                    align-items: center;
                    gap: 6px;
                }

                .qa-repo-select-wrap {
                    display: inline-flex;
                    align-items: center;
                    gap: 6px;
                    background: rgba(16, 17, 21, 0.72);
                    border: 1px solid rgba(255, 255, 255, 0.08);
                    border-radius: 9999px;
                    padding: 5px 12px;
                }

                .qa-repo-select {
                    background: transparent;
                    border: none;
                    color: #F5F5F7;
                    font-size: 11.5px;
                    outline: none;
                    cursor: pointer;
                }

                .qa-repo-select option {
                    background: #15161B;
                    color: #F5F5F7;
                }

                .qa-ghost-btn {
                    display: inline-flex;
                    align-items: center;
                    gap: 5px;
                    height: 30px;
                    padding: 0 10px;
                    border-radius: 8px;
                    background: transparent;
                    border: 1px solid rgba(255, 255, 255, 0.08);
                    color: var(--secondary-text);
                    font-size: 11.5px;
                    cursor: pointer;
                    transition: all var(--duration-fast) ease;
                }

                .qa-ghost-btn:hover {
                    color: #F5F5F7;
                    background: rgba(255, 255, 255, 0.05);
                }

                /* Centered Minimal Empty State */
                .qa-empty-centered {
                    flex: 1;
                    display: flex;
                    flex-direction: column;
                    align-items: center;
                    justify-content: center;
                    width: 100%;
                    max-width: 720px;
                    margin: 0 auto;
                    padding: 0 16px 40px;
                    gap: 22px;
                }

                .qa-empty-heading {
                    margin: 0;
                    font-size: 28px;
                    font-weight: 600;
                    letter-spacing: -0.5px;
                    color: #F5F5F7;
                    text-align: center;
                }

                /* Rounded Pill Composer */
                .qa-pill-composer-wrap {
                    width: 100%;
                    display: flex;
                    flex-direction: column;
                    gap: 8px;
                }

                .qa-attached-chip {
                    display: inline-flex;
                    align-items: center;
                    gap: 6px;
                    align-self: flex-start;
                    padding: 4px 10px;
                    border-radius: 9999px;
                    font-size: 11px;
                    color: #E2E8F0;
                    background: rgba(255, 255, 255, 0.06);
                    border: 1px solid rgba(255, 255, 255, 0.1);
                }

                .qa-chip-remove {
                    background: transparent;
                    border: none;
                    color: #A1A1AC;
                    cursor: pointer;
                    display: inline-flex;
                    align-items: center;
                    padding: 0;
                }

                .qa-chip-remove:hover {
                    color: #FFFFFF;
                }

                .qa-pill-composer {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                    width: 100%;
                    min-height: 54px;
                    padding: 6px 8px 6px 10px;
                    border-radius: 9999px;
                    background: rgba(21, 22, 27, 0.9);
                    border: 1px solid rgba(255, 255, 255, 0.12);
                    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.45);
                    transition: border-color var(--duration-fast) ease;
                }

                .qa-pill-composer:focus-within {
                    border-color: rgba(255, 53, 72, 0.45);
                }

                .qa-pill-input {
                    flex: 1;
                    min-width: 0;
                    background: transparent !important;
                    border: none !important;
                    outline: none !important;
                    box-shadow: none !important;
                    color: #F5F5F7 !important;
                    font-size: 14px;
                    padding: 8px 4px;
                }

                .qa-pill-input::placeholder {
                    color: #8E8E98;
                }

                .qa-pill-icon-btn {
                    width: 34px;
                    height: 34px;
                    border-radius: 50%;
                    display: inline-flex;
                    align-items: center;
                    justify-content: center;
                    background: transparent;
                    border: none;
                    color: #A1A1AC;
                    cursor: pointer;
                    flex-shrink: 0;
                    transition: all var(--duration-fast) ease;
                }

                .qa-pill-icon-btn:hover:not(:disabled) {
                    background: rgba(255, 255, 255, 0.08);
                    color: #F5F5F7;
                }

                .qa-pill-icon-btn:disabled {
                    opacity: 0.4;
                    cursor: not-allowed;
                }

                .qa-context-btn.active {
                    color: #FF3548;
                }

                .qa-pill-send-btn {
                    width: 36px;
                    height: 36px;
                    border-radius: 50%;
                    display: inline-flex;
                    align-items: center;
                    justify-content: center;
                    background: rgba(255, 255, 255, 0.08);
                    border: 1px solid rgba(255, 255, 255, 0.1);
                    color: #8E8E98;
                    cursor: pointer;
                    flex-shrink: 0;
                    transition: all var(--duration-fast) ease;
                }

                .qa-pill-send-btn.ready {
                    background: linear-gradient(135deg, #FF3548 0%, #E32636 100%);
                    border-color: rgba(255, 255, 255, 0.16);
                    color: #FFFFFF;
                }

                .qa-pill-send-btn:disabled {
                    opacity: 0.5;
                    cursor: not-allowed;
                }

                /* Minimal Borderless Suggestions */
                .qa-minimal-suggestions {
                    display: flex;
                    flex-direction: column;
                    align-items: flex-start;
                    gap: 4px;
                    width: 100%;
                    max-width: 420px;
                }

                .qa-suggestion-row {
                    width: 100%;
                    display: flex;
                    align-items: center;
                    gap: 10px;
                    padding: 8px 12px;
                    background: transparent;
                    border: none;
                    border-radius: 10px;
                    color: #A1A1AC;
                    font-size: 13px;
                    cursor: pointer;
                    text-align: left;
                    transition: background var(--duration-fast) ease, color var(--duration-fast) ease;
                }

                .qa-suggestion-row:hover {
                    background: rgba(255, 255, 255, 0.04);
                    color: #F5F5F7;
                }

                .qa-suggestion-icon {
                    color: var(--bright-red);
                    flex-shrink: 0;
                }

                /* RAG Preview Panel */
                .qa-rag-preview {
                    background: rgba(16, 17, 21, 0.9);
                    border: 1px solid rgba(255, 255, 255, 0.1);
                    border-radius: 12px;
                    padding: 10px 12px;
                    display: flex;
                    flex-direction: column;
                    gap: 6px;
                }

                .qa-rag-preview-head {
                    display: flex;
                    align-items: center;
                    justify-content: space-between;
                    font-size: 10.5px;
                    font-weight: 700;
                    color: #E2E8F0;
                }

                .qa-rag-error {
                    margin: 0;
                    font-size: 11.5px;
                    color: var(--bright-red);
                }

                .qa-rag-list {
                    display: flex;
                    flex-direction: column;
                    gap: 4px;
                    max-height: 160px;
                    overflow-y: auto;
                }

                .qa-rag-item {
                    font-size: 11px;
                    color: #E2E8F0;
                    padding: 5px 8px;
                    background: #0B0C10;
                    border-radius: 6px;
                }

                .qa-rag-empty {
                    font-size: 11.5px;
                    color: #8E8E98;
                }

                /* Active Conversation Column */
                .qa-conversation-column {
                    flex: 1;
                    min-height: 0;
                    display: flex;
                    flex-direction: column;
                    width: 100%;
                    max-width: 820px;
                    margin: 0 auto;
                }

                .chat-messages-stream {
                    flex: 1;
                    overflow-y: auto;
                    display: flex;
                    flex-direction: column;
                    gap: 16px;
                    padding-right: 6px;
                    padding-bottom: 12px;
                }

                .qa-docked-composer {
                    padding-top: 8px;
                    flex-shrink: 0;
                }

                /* Right Docked History Sidebar */
                .qa-history-sidebar {
                    width: 248px;
                    flex-shrink: 0;
                    display: flex;
                    flex-direction: column;
                    background: rgba(16, 17, 21, 0.72);
                    border: 1px solid rgba(255, 255, 255, 0.08);
                    border-radius: 14px;
                    padding: 12px;
                    gap: 10px;
                }

                .qa-history-header {
                    display: flex;
                    align-items: center;
                    justify-content: space-between;
                    padding-bottom: 8px;
                    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
                }

                .qa-history-title {
                    font-size: 12px;
                    font-weight: 700;
                    color: #F5F5F7;
                    text-transform: uppercase;
                    letter-spacing: 0.05em;
                }

                .qa-history-new-btn {
                    width: 26px;
                    height: 26px;
                    display: inline-flex;
                    align-items: center;
                    justify-content: center;
                    border-radius: 6px;
                    background: rgba(255, 255, 255, 0.05);
                    border: 1px solid rgba(255, 255, 255, 0.08);
                    color: #F5F5F7;
                    cursor: pointer;
                }

                .qa-history-new-btn:hover {
                    border-color: rgba(255, 53, 72, 0.4);
                }

                .qa-history-list {
                    flex: 1;
                    overflow-y: auto;
                    display: flex;
                    flex-direction: column;
                    gap: 4px;
                }

                .qa-history-empty {
                    font-size: 12px;
                    color: #8E8E98;
                    padding: 10px 4px;
                }

                .qa-history-item {
                    display: flex;
                    align-items: center;
                    gap: 8px;
                    padding: 8px 10px;
                    border-radius: 8px;
                    color: #A1A1AC;
                    font-size: 12px;
                    cursor: pointer;
                    border: 1px solid transparent;
                }

                .qa-history-item:hover {
                    background: rgba(255, 255, 255, 0.04);
                    color: #F5F5F7;
                }

                .qa-history-item.active {
                    background: rgba(255, 53, 72, 0.12);
                    border-color: rgba(255, 53, 72, 0.3);
                    color: #F5F5F7;
                }

                .qa-history-item-icon {
                    flex-shrink: 0;
                    color: var(--bright-red);
                }

                .qa-history-item-title {
                    flex: 1;
                    min-width: 0;
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                }

                .qa-history-del-btn {
                    background: transparent;
                    border: none;
                    color: #8E8E98;
                    cursor: pointer;
                    padding: 2px;
                    display: inline-flex;
                    opacity: 0;
                }

                .qa-history-item:hover .qa-history-del-btn {
                    opacity: 1;
                }

                .qa-history-del-btn:hover {
                    color: var(--bright-red);
                }

                @media (max-width: 900px) {
                    .qa-history-sidebar {
                        display: none;
                    }
                }

                /* Messages */
                .chat-message-row {
                    display: flex;
                    gap: 12px;
                    align-items: flex-start;
                }

                .user-row {
                    flex-direction: row-reverse;
                }

                .chat-avatar {
                    width: 32px;
                    height: 32px;
                    border-radius: 10px;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    flex-shrink: 0;
                }

                .user-avatar {
                    background: #1B1B22;
                    border: 1px solid rgba(255, 255, 255, 0.12);
                    color: #F5F5F7;
                }

                .assistant-avatar {
                    background: #14151C;
                    border: 1px solid rgba(255, 53, 72, 0.3);
                }

                .chat-bubble-container {
                    display: flex;
                    flex-direction: column;
                    gap: 4px;
                    max-width: 82%;
                }

                .user-row .chat-bubble-container {
                    align-items: flex-end;
                }

                .chat-sender-line {
                    display: flex;
                    align-items: center;
                    gap: 6px;
                }

                .chat-sender-name {
                    font-size: 11px;
                    font-weight: 600;
                    color: var(--secondary-text);
                }

                .ai-core-badge {
                    font-size: 9px;
                    padding: 1px 5px;
                }

                .chat-bubble-card {
                    padding: 12px 15px;
                    border-radius: 14px;
                    font-size: 13px;
                    line-height: 1.55;
                    border: 1px solid;
                }

                .user-bubble {
                    background: #1A1B22;
                    border-color: rgba(255, 255, 255, 0.1);
                    color: #F5F5F7;
                    border-top-right-radius: 4px;
                }

                .assistant-bubble {
                    background: #121319;
                    border-color: rgba(255, 255, 255, 0.08);
                    color: #F5F5F7;
                    border-top-left-radius: 4px;
                }

                .loading-bubble {
                    display: flex;
                    align-items: center;
                    gap: 10px;
                    color: var(--secondary-text);
                }

                .chat-code-block {
                    margin-top: 10px;
                    border-radius: 10px;
                    background: #08090D;
                    border: 1px solid rgba(255, 255, 255, 0.08);
                    overflow: hidden;
                }

                .chat-code-header {
                    display: flex;
                    align-items: center;
                    justify-content: space-between;
                    padding: 6px 12px;
                    background: #0E0F14;
                    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
                    font-size: 10.5px;
                    color: var(--secondary-text);
                }

                .chat-copy-btn {
                    display: inline-flex;
                    align-items: center;
                    gap: 4px;
                    background: transparent;
                    border: none;
                    color: var(--secondary-text);
                    cursor: pointer;
                    font-size: 10.5px;
                }

                .chat-code-pre {
                    margin: 0;
                    padding: 12px;
                    font-family: "JetBrains Mono", monospace;
                    font-size: 12px;
                    overflow-x: auto;
                    color: #E2E8F0;
                }

                .chat-sources-block {
                    margin-top: 10px;
                    padding-top: 8px;
                    border-top: 1px solid rgba(255, 255, 255, 0.06);
                    display: flex;
                    flex-direction: column;
                    gap: 6px;
                }

                .chat-sources-heading {
                    font-size: 10px;
                    font-weight: 700;
                    color: #8E8E98;
                    letter-spacing: 0.05em;
                }

                .chat-sources-list {
                    display: flex;
                    flex-direction: column;
                    gap: 6px;
                }

                .source-ref-card {
                    background: #0B0C10;
                    border: 1px solid rgba(255, 255, 255, 0.06);
                    border-radius: 8px;
                    overflow: hidden;
                }

                .source-ref-header {
                    display: flex;
                    align-items: center;
                    justify-content: space-between;
                    padding: 6px 10px;
                    cursor: pointer;
                    font-size: 11px;
                }

                .source-index-num {
                    font-size: 10px;
                    color: var(--secondary-text);
                }

                .source-file-path {
                    color: #F5F5F7;
                    font-weight: 600;
                    max-width: 320px;
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                }

                .source-line-num {
                    color: var(--bright-red);
                }

                .source-module-badge {
                    display: inline-flex;
                    align-items: center;
                    gap: 3px;
                    font-size: 9.5px;
                    color: var(--secondary-text);
                    background: rgba(255, 255, 255, 0.04);
                    padding: 1px 5px;
                    border-radius: 4px;
                }

                .source-icon-copy {
                    background: transparent;
                    border: none;
                    color: var(--secondary-text);
                    cursor: pointer;
                    padding: 2px;
                }

                .spin-icon {
                    animation: spin 1s linear infinite;
                }

                @keyframes spin {
                    from { transform: rotate(0deg); }
                    to { transform: rotate(360deg); }
                }
            `}</style>
        </div>
    );
}

export default SystemQA;
