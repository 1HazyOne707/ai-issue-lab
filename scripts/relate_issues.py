"""Find explainable lexical overlap between repository issues; never claim causation."""
from __future__ import annotations

import re
from collections import Counter
from typing import Any

STOP_WORDS = {
    "about", "after", "again", "also", "been", "before", "being", "between",
    "both", "could", "does", "doing", "each", "from", "have", "having", "into",
    "more", "most", "other", "over", "same", "should", "some", "such", "than",
    "that", "their", "them", "then", "there", "these", "they", "this", "those",
    "through", "under", "until", "very", "want", "when", "where", "which", "while",
    "with", "would", "your", "issue", "issues", "bug", "feature", "request", "please",
    "need", "make", "add", "use", "using", "used", "currently", "currently", "repo",
    "repository", "github", "workflow", "support", "work", "works", "working",
}
TOKEN_RE = re.compile(r"[a-z][a-z0-9_-]{2,}")


def _weighted_terms(issue: dict[str, Any]) -> Counter[str]:
    terms: Counter[str] = Counter()
    title = str(issue.get("title") or "").lower()
    body = str(issue.get("body") or "").lower()
    labels = issue.get("labels") or []
    for token in TOKEN_RE.findall(title):
        if token not in STOP_WORDS:
            terms[token] += 3
    for label in labels:
        label_name = label.get("name", "") if isinstance(label, dict) else str(label)
        for token in TOKEN_RE.findall(label_name.lower()):
            if token not in STOP_WORDS:
                terms[token] += 2
    for token in TOKEN_RE.findall(body):
        if token not in STOP_WORDS:
            terms[token] += 1
    return terms


def _weighted_jaccard(left: Counter[str], right: Counter[str]) -> float:
    keys = left.keys() | right.keys()
    denominator = sum(max(left[key], right[key]) for key in keys)
    if not denominator:
        return 0.0
    return sum(min(left[key], right[key]) for key in keys) / denominator


def analyze_relationships(
    issues: list[dict[str, Any]], focus_issue_number: int, threshold: float = 0.12,
) -> dict[str, Any]:
    """Return scored candidates and recurring terms, with source URLs for every item."""
    prepared: list[tuple[dict[str, Any], Counter[str]]] = []
    for issue in issues:
        if isinstance(issue.get("pull_request"), dict):
            continue
        number = issue.get("number")
        if not isinstance(number, int):
            continue
        prepared.append((issue, _weighted_terms(issue)))

    focus = next((terms for item, terms in prepared if item.get("number") == focus_issue_number), Counter())
    related: list[dict[str, Any]] = []
    if focus:
        for item, terms in prepared:
            if item.get("number") == focus_issue_number:
                continue
            overlap = sorted(focus.keys() & terms.keys())
            score = _weighted_jaccard(focus, terms)
            if score >= threshold and overlap:
                related.append({
                    "number": item["number"],
                    "title": item.get("title") or "(untitled)",
                    "state": item.get("state"),
                    "url": item.get("html_url"),
                    "similarity": round(score, 4),
                    "shared_terms": overlap,
                })
    related.sort(key=lambda item: (-item["similarity"], item["number"]))

    term_issue_counts: Counter[str] = Counter()
    for _, terms in prepared:
        term_issue_counts.update(terms.keys())
    recurring = [
        {"term": term, "issue_count": count}
        for term, count in sorted(term_issue_counts.items(), key=lambda pair: (-pair[1], pair[0]))
        if count >= 2
    ][:30]
    return {
        "method": "weighted lexical overlap across title, labels, and body; candidate discovery only",
        "threshold": threshold,
        "related_issue_candidates": related,
        "recurring_terms": recurring,
        "issues_compared": len(prepared),
    }
