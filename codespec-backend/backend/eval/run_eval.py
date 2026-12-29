"""Repeatable LLM + RAG answer-quality evaluation runner for CodeSpec AI.

Evaluates retrieval relevance (/api/v1/rag/context) separately from final
answer quality (/api/v1/chat/ask), records latency and token counts, checks
source-reference accuracy and unsupported claims, and writes a JSON report.

Usage:
    python eval/run_eval.py --base-url http://localhost:8000 \
        --dataset eval/truthlens_eval_dataset.json \
        --output eval/latest_report.json
"""

from __future__ import annotations

import argparse
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_FILE_REF_RE = re.compile(r"\b(?:backend|frontend|app|src)/[A-Za-z0-9_./-]+\.(?:py|js|jsx|ts|tsx|go|java|cs)\b")


def _post_json(base_url: str, path: str, payload: dict[str, Any], timeout: float) -> tuple[dict[str, Any], float]:
    url = f"{base_url.rstrip('/')}{path}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return body, elapsed_ms


def _score_retrieval(case: dict[str, Any], rag: dict[str, Any]) -> dict[str, Any]:
    items = rag.get("items") or []
    graph_evidence = rag.get("graph_evidence") or []

    retrieved_files = {
        str(item.get("file_path") or "").replace("\\", "/")
        for item in items
        if item.get("file_path")
    } | {
        str(ev.get("file_path") or "").replace("\\", "/")
        for ev in graph_evidence
        if ev.get("file_path")
    }

    retrieved_symbols = {
        str(item.get("entity_name") or "")
        for item in items
        if item.get("entity_name")
    } | {
        str(ev.get("entity_name") or "")
        for ev in graph_evidence
        if ev.get("entity_name")
    }
    for ev in graph_evidence:
        for eid in (ev.get("path") or {}).get("entity_ids") or []:
            if "::" in eid:
                retrieved_symbols.add(eid.split("::", 1)[1])

    exp_files = case.get("expected_retrieval_files") or []
    exp_syms = case.get("expected_retrieval_symbols") or []

    file_hits = [f for f in exp_files if f in retrieved_files]
    sym_hits = [s for s in exp_syms if s in retrieved_symbols]

    file_recall = (len(file_hits) / len(exp_files)) if exp_files else 1.0
    sym_recall = (len(sym_hits) / len(exp_syms)) if exp_syms else 1.0

    direction_ok = True
    if case.get("expect_incoming_only"):
        if not graph_evidence:
            direction_ok = False
        else:
            direction_ok = all(
                bool((ev.get("path") or {}).get("directions"))
                and all(d == "incoming" for d in (ev.get("path") or {}).get("directions") or [])
                for ev in graph_evidence
            )

    if case.get("expect_abstention"):
        passed = True
    else:
        passed = file_recall >= 0.66 and sym_recall >= 0.66 and direction_ok

    return {
        "passed": passed,
        "qdrant_items": len(items),
        "graph_evidence_count": len(graph_evidence),
        "truncated": bool(rag.get("truncated")),
        "expected_files": exp_files,
        "matched_files": file_hits,
        "missing_files": [f for f in exp_files if f not in retrieved_files],
        "file_recall": round(file_recall, 3),
        "expected_symbols": exp_syms,
        "matched_symbols": sym_hits,
        "missing_symbols": [s for s in exp_syms if s not in retrieved_symbols],
        "symbol_recall": round(sym_recall, 3),
        "incoming_only_ok": direction_ok,
    }


def _score_answer(case: dict[str, Any], chat: dict[str, Any]) -> dict[str, Any]:
    answer = str(chat.get("answer") or "")
    answer_lower = answer.lower()
    sources = chat.get("sources") or []
    source_files = {
        str(src.get("file_path") or "").replace("\\", "/")
        for src in sources
        if src.get("file_path")
    }

    req_terms = case.get("expected_answer_terms") or []
    matched_req = [t for t in req_terms if t.lower() in answer_lower]
    missing_req = [t for t in req_terms if t.lower() not in answer_lower]

    any_terms = case.get("expected_any_answer_terms") or []
    matched_any = [t for t in any_terms if t.lower() in answer_lower]

    forbidden = case.get("forbidden_terms") or []
    hit_forbidden = [t for t in forbidden if t.lower() in answer_lower]

    # Source-reference accuracy: cited file paths in answer should appear in returned sources
    cited_files = sorted(set(_FILE_REF_RE.findall(answer)))
    unsupported_file_refs = [f for f in cited_files if f not in source_files]

    complete = chat.get("complete")
    min_hits = int(case.get("min_term_hits", len(req_terms)))

    if case.get("expect_abstention"):
        abstained = len(matched_any) > 0
        passed = abstained and not hit_forbidden and bool(complete is not False)
    else:
        passed = (
            len(matched_req) >= min_hits
            and not hit_forbidden
            and not unsupported_file_refs
            and bool(complete is not False)
        )

    return {
        "passed": passed,
        "complete": complete,
        "completion_reason": chat.get("completion_reason"),
        "eval_count": chat.get("eval_count"),
        "model": chat.get("model"),
        "matched_required_terms": matched_req,
        "missing_required_terms": missing_req,
        "matched_any_terms": matched_any,
        "forbidden_hits": hit_forbidden,
        "cited_files": cited_files,
        "source_files_count": len(source_files),
        "unsupported_file_refs": unsupported_file_refs,
        "answer_preview": answer[:400],
    }


def run_evaluation(
    base_url: str,
    dataset_path: Path,
    output_path: Path | None,
    timeout: float,
) -> dict[str, Any]:
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    repo_url = dataset["repository_url"]
    cases = dataset["cases"]

    results: list[dict[str, Any]] = []
    for case in cases:
        cid = case["id"]
        question = case["question"]
        top_k = case.get("top_k", 6)
        graph_depth = case.get("graph_depth", 2)
        entry: dict[str, Any] = {
            "id": cid,
            "category": case["category"],
            "question": question,
            "retrieval": None,
            "answer": None,
            "retrieval_latency_ms": None,
            "chat_latency_ms": None,
            "error": None,
        }
        try:
            rag, rag_ms = _post_json(
                base_url,
                "/api/v1/rag/context",
                {
                    "repo_url": repo_url,
                    "query": question,
                    "top_k": top_k,
                    "graph_depth": graph_depth,
                },
                timeout=timeout,
            )
            entry["retrieval_latency_ms"] = round(rag_ms, 1)
            entry["retrieval"] = _score_retrieval(case, rag)

            chat, chat_ms = _post_json(
                base_url,
                "/api/v1/chat/ask",
                {
                    "repository_url": repo_url,
                    "question": question,
                    "top_k": top_k,
                    "graph_depth": graph_depth,
                },
                timeout=timeout,
            )
            entry["chat_latency_ms"] = round(chat_ms, 1)
            entry["answer"] = _score_answer(case, chat)
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"

        results.append(entry)
        r_flag = "PASS" if (entry["retrieval"] and entry["retrieval"]["passed"]) else "FAIL"
        a_flag = "PASS" if (entry["answer"] and entry["answer"]["passed"]) else "FAIL"
        print(
            f"[{cid:36s}] ret={r_flag} ans={a_flag} "
            f"rag={entry['retrieval_latency_ms']}ms chat={entry['chat_latency_ms']}ms "
            f"tok={(entry['answer'] or {}).get('eval_count')}"
            + (f" ERR={entry['error']}" if entry["error"] else "")
        )

    ret_passed = sum(1 for r in results if r["retrieval"] and r["retrieval"]["passed"])
    ans_passed = sum(1 for r in results if r["answer"] and r["answer"]["passed"])
    total = len(results)
    avg_rag = round(
        sum(r["retrieval_latency_ms"] for r in results if r["retrieval_latency_ms"] is not None)
        / max(sum(1 for r in results if r["retrieval_latency_ms"] is not None), 1),
        1,
    )
    avg_chat = round(
        sum(r["chat_latency_ms"] for r in results if r["chat_latency_ms"] is not None)
        / max(sum(1 for r in results if r["chat_latency_ms"] is not None), 1),
        1,
    )
    total_tokens = sum(
        (r["answer"] or {}).get("eval_count") or 0
        for r in results
    )

    summary = {
        "repository_url": repo_url,
        "dataset_version": dataset.get("dataset_version"),
        "total_cases": total,
        "retrieval_passed": ret_passed,
        "retrieval_pass_rate": round(ret_passed / max(total, 1), 3),
        "answer_passed": ans_passed,
        "answer_pass_rate": round(ans_passed / max(total, 1), 3),
        "avg_retrieval_latency_ms": avg_rag,
        "avg_chat_latency_ms": avg_chat,
        "total_eval_tokens": total_tokens,
        "results": results,
    }

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(
        f"\nSUMMARY: retrieval={ret_passed}/{total} ({summary['retrieval_pass_rate']*100:.1f}%) "
        f"answer={ans_passed}/{total} ({summary['answer_pass_rate']*100:.1f}%) "
        f"avg_rag={avg_rag}ms avg_chat={avg_chat}ms total_tokens={total_tokens}"
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run CodeSpec AI RAG + LLM evaluation suite.")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=Path(__file__).resolve().parent / "truthlens_eval_dataset.json",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parent / "latest_report.json",
    )
    parser.add_argument("--timeout", type=float, default=180.0)
    args = parser.parse_args()
    run_evaluation(args.base_url, args.dataset, args.output, args.timeout)


if __name__ == "__main__":
    main()
