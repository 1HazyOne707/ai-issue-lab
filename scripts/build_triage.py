"""Build deterministic triage records from existing issue/PR evidence reports."""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
CLOSING_REFERENCE = re.compile(
    r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+"
    r"(?:(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+))?#(?P<number>[1-9]\d*)\b",
    re.IGNORECASE,
)
FAILURE_CONCLUSIONS = {"failure", "timed_out", "cancelled", "action_required"}
PENDING_STATUSES = {"queued", "in_progress", "pending", "requested", "waiting"}


def _evidence(
    records: list[dict[str, Any]], kind: str, url: str | None, claim: str,
) -> str | None:
    if not isinstance(url, str) or not url.startswith("https://"):
        return None
    ref = f"e{len(records) + 1}"
    records.append({"ref": ref, "kind": kind, "url": url, "claim": claim})
    return ref


def _recommendation(
    rule: str, action: str, rationale: str, confidence: float,
    evidence_refs: list[str], *, limitations: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "rule": rule,
        "action": action,
        "rationale": rationale,
        "confidence": confidence,
        "confidence_basis": "deterministic rule match to the cited source evidence; not a probability of success",
        "evidence_refs": evidence_refs,
        "limitations": limitations or [],
        "action_applied": False,
    }


def _issue_triage(report: dict[str, Any]) -> dict[str, Any]:
    source = report.get("source") or {}
    issue = report.get("issue") or {}
    if not isinstance(issue.get("title"), str) or not isinstance(source.get("url"), str):
        raise ValueError("issue report is missing source.url or issue.title")

    evidence: list[dict[str, Any]] = []
    body_ref = _evidence(evidence, "issue_body", source["url"], "Issue body and lifecycle metadata")
    comments_value = report.get("comments")
    comments = comments_value if isinstance(comments_value, list) else []
    comment_refs = []
    for comment in comments:
        if isinstance(comment, dict):
            ref = _evidence(
                evidence, "issue_comment", comment.get("url"),
                f"Issue discussion comment {comment.get('id') or 'with unknown id'}",
            )
            if ref:
                comment_refs.append(ref)

    state = issue.get("state") if issue.get("state") in {"open", "closed"} else "unknown"
    assignees = issue.get("assignees") if isinstance(issue.get("assignees"), list) else []
    assignees = [x for x in assignees if isinstance(x, str) and x]
    labels = issue.get("labels") if isinstance(issue.get("labels"), list) else []
    labels = [x for x in labels if isinstance(x, str)]
    classification = (
        "closed" if state == "closed" else
        "open_unassigned" if state == "open" and not assignees else
        "open_assigned" if state == "open" else "unknown"
    )
    classification_ref = body_ref
    recommendations = []
    if classification == "open_unassigned" and classification_ref:
        recommendations.append(_recommendation(
            "issue.open_without_assignees", "consider_assigning_an_owner",
            "The issue is open and its collected assignee list is empty.",
            0.90, [classification_ref],
            limitations=["Ownership suitability and maintainer intent are not inferred."],
        ))

    # Only explicit closing-keyword references are extracted. The issue analyzer
    # does not resolve their targets, so their lifecycle remains unknown here.
    linked_work: dict[tuple[str, str, int], dict[str, Any]] = {}
    source_texts = [(issue.get("body") or "", source["url"])]
    source_texts.extend(
        (c.get("body") or "", c.get("url") or source["url"])
        for c in comments if isinstance(c, dict)
    )
    owner, repo = source.get("owner"), source.get("repository")
    for text, url in source_texts:
        if not isinstance(text, str):
            continue
        for match in CLOSING_REFERENCE.finditer(text):
            target_owner = match.group("owner") or owner
            target_repo = match.group("repo") or repo
            number = int(match.group("number"))
            if not target_owner or not target_repo:
                continue
            key = (str(target_owner).casefold(), str(target_repo).casefold(), number)
            linked_work[key] = {
                "reference": f"{target_owner}/{target_repo}#{number}",
                "url": f"https://github.com/{target_owner}/{target_repo}/issues/{number}",
                "relationship": "explicit_closing_keyword",
                "target_state": "not_collected",
                "source_url": url,
            }

    coverage = {
        "source_report": "issue_analyzer",
        "source_report_schema": report.get("schema_version"),
        "source_metadata": True,
        "comments": "collected" if isinstance(comments_value, list) else "not_reported",
        "linked_work_resolution": "not_supported_by_issue_analyzer",
        "labels_interpreted": False,
        "labels_preserved": labels,
    }
    return _record(
        "issue", (
            f"{source.get('owner')}/{source.get('repository')}"
            if source.get("owner") and source.get("repository") else source.get("repository")
        ),
        source["url"], issue.get("title"), state, classification, classification_ref,
        evidence, recommendations, list(linked_work.values()), coverage,
        {"labels": labels, "assignees": assignees, "created_at": issue.get("created_at"),
         "updated_at": issue.get("updated_at"), "closed_at": issue.get("closed_at")},
    )


def _review_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _review_history(reviews: list, head: Any, complete: bool, evidence: list, url: str) -> list[dict[str, Any]]:
    """Preserve history; select latest decisive observation only when order is known."""
    records = []
    groups: dict[str, list[dict[str, Any]]] = {}
    decisive = {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
    nondecisive = {"COMMENTED", "PENDING"}
    for review in reviews:
        if not isinstance(review, dict):
            review = {}
        state = str(review.get("state") or "").upper()
        author = review.get("author")
        author = author if isinstance(author, str) and author.strip() else None
        commit = review.get("commit_id")
        commit = commit if isinstance(commit, str) and commit else None
        relation = "unknown" if not commit or not isinstance(head, str) or not head else (
            "current_head" if commit == head else "other_revision")
        submitted = review.get("created_at")
        ref = _evidence(evidence, "pull_request_review", review.get("url") or url,
            f"Review state {state or 'unknown'}; reviewer={author or 'unknown'}; "
            f"reviewed revision={commit or 'unknown'}; relation={relation}; "
            f"submitted={submitted or 'unknown'}")
        record = {"id": review.get("id"), "author": author, "state": state or "unknown",
                  "commit_id": commit, "head_relation": relation,
                  "submitted_at": submitted, "evidence_ref": ref, "disposition": "unknown"}
        records.append(record)
        if not complete:
            continue
        if state in nondecisive:
            record["disposition"] = "nondecisive"
        elif author:
            groups.setdefault(author.casefold(), []).append(record)
    for group in groups.values():
        if any(r["state"] not in decisive for r in group):
            continue
        if len(group) == 1:
            group[0]["disposition"] = "latest"
            continue
        times = [_review_time(r["submitted_at"]) for r in group]
        if any(t is None for t in times) or len(set(times)) != len(times):
            continue
        latest = max(range(len(group)), key=lambda i: times[i])
        for i, record in enumerate(group):
            record["disposition"] = "latest" if i == latest else "superseded"
    evidence_by_ref = {item["ref"]: item for item in evidence}
    for record in records:
        if record["evidence_ref"]:
            evidence_by_ref[record["evidence_ref"]]["claim"] += f"; disposition={record['disposition']}"
    return records


def _pr_triage(packet: dict[str, Any]) -> dict[str, Any]:
    source = packet.get("source") or {}
    pr = packet.get("pull_request") or {}
    completeness = packet.get("completeness") or {}
    url = source.get("pull_request_url")
    if not isinstance(url, str) or not isinstance(pr.get("title"), str):
        raise ValueError("PR packet is missing source.pull_request_url or pull_request.title")

    evidence: list[dict[str, Any]] = []
    metadata_ref = _evidence(evidence, "pull_request", url, "Pull-request metadata and lifecycle")
    ci = packet.get("ci") or {}
    check_runs = ((ci.get("check_runs") or {}).get("items") or [])
    statuses = ((ci.get("combined_status") or {}).get("items") or [])
    check_refs = []
    failed_checks = []
    pending_checks = []
    for check in check_runs:
        if not isinstance(check, dict):
            continue
        conclusion = check.get("conclusion")
        status = check.get("status")
        ref = _evidence(
            evidence, "check_run", check.get("html_url") or url,
            f"Check run {check.get('name') or 'unknown'}: status={status or 'unknown'}, conclusion={conclusion or 'unknown'}",
        )
        if ref:
            check_refs.append(ref)
        if conclusion in FAILURE_CONCLUSIONS:
            failed_checks.append(check)
        elif status in PENDING_STATUSES or conclusion is None:
            pending_checks.append(check)

    status_refs = []
    failed_status_refs = []
    pending_statuses = []
    for status_item in statuses:
        if isinstance(status_item, dict):
            ref = _evidence(
                evidence, "commit_status", status_item.get("target_url") or url,
                f"Commit status {status_item.get('context') or 'unknown'}: {status_item.get('state') or 'unknown'}",
            )
            if ref:
                status_refs.append(ref)
                if status_item.get("state") in {"failure", "error"}:
                    failed_status_refs.append(ref)
            if status_item.get("state") == "pending":
                pending_statuses.append(status_item)

    reviews_value = (packet.get("discussion") or {}).get("reviews")
    reviews = reviews_value if isinstance(reviews_value, list) else []
    reviews_complete = (completeness.get("reviews") is True and isinstance(reviews_value, list)
                        and completeness.get("snapshot_consistent") is not False)
    review_history = _review_history(reviews, source.get("head_sha"), reviews_complete, evidence, url)
    review_refs = [r["evidence_ref"] for r in review_history if r["evidence_ref"]]
    review_states = [str(r.get("state")).upper() for r in reviews
                     if isinstance(r, dict) and r.get("state")]

    merged = pr.get("merged") is True
    state = pr.get("state") if pr.get("state") in {"open", "closed"} else "unknown"
    draft = pr.get("draft") is True
    classification = (
        "merged" if merged else "closed_unmerged" if state == "closed" else
        "draft" if state == "open" and draft else
        "open_for_review" if state == "open" else "unknown"
    )
    recommendations = []
    if classification == "open_for_review" and (failed_checks or failed_status_refs):
        recommendations.append(_recommendation(
            "pr.open_with_failed_checks", "investigate_failed_checks",
            f"{len(failed_checks)} check run(s) and {len(failed_status_refs)} commit status(es) report failure.",
            0.98, check_refs + failed_status_refs,
            limitations=["A failed check does not establish the cause of failure."],
        ))
    review_assessment = "unknown"
    # Review history is not a branch-protection or mergeability evaluation.
    if reviews_complete:
        outstanding = [r for r in review_history if r["state"] == "CHANGES_REQUESTED"
                       and (r["disposition"] == "latest" or not r["author"])]
        uncertain = [r for r in review_history if r["disposition"] == "unknown"]
        approvals = [r for r in review_history if r["state"] == "APPROVED"
                     and r["disposition"] == "latest" and r["head_relation"] == "current_head"]
        if outstanding:
            review_assessment = "review_follow_up"
            if classification == "open_for_review":
                scope = ("A latest collected reviewer stance requests changes on the current head."
                         if all(r["head_relation"] == "current_head" and r["author"] for r in outstanding)
                         else "Collected requests for changes include a review of some other revision, unknown revision, or unknown reviewer; verify whether they still apply.")
                recommendations.append(_recommendation(
                    "pr.review_changes_requested", "address_requested_review_changes", scope,
                    0.98 if all(r["head_relation"] == "current_head" and r["author"] for r in outstanding) else 0.75,
                    [r["evidence_ref"] for r in outstanding if r["evidence_ref"]],
                    limitations=["The packet preserves review text; this rule does not interpret requested changes.",
                                 "Branch protection and review validity are not evaluated."]))
        elif uncertain:
            review_assessment = "history_uncertain"
            if classification == "open_for_review":
                recommendations.append(_recommendation(
                    "pr.review_history_uncertain", "verify_review_history",
                    "Reviewer identity, state or decisive-review chronology is ambiguous in the collected evidence.",
                    0.85, [r["evidence_ref"] for r in uncertain if r["evidence_ref"]],
                    limitations=["Do not infer current approval or resolution from ambiguous history.",
                                 "Branch protection and review validity are not evaluated."]))
        elif approvals:
            review_assessment = "current_head_approval_recorded"
        else:
            review_assessment = "no_current_head_approval"
            if classification == "open_for_review":
                review_collection_ref = _evidence(
                    evidence, "review_collection", url,
                    "Review collection completed; no latest identified approval of the packet head was established",
                )
                recommendations.append(_recommendation(
                    "pr.no_approval_recorded", "request_or_complete_review",
                    "No latest identified approval of the current head was established in the collected review records.",
                    0.85, review_refs or ([review_collection_ref] if review_collection_ref else []),
                    limitations=["An older or unidentified revision may have been reviewed; absence of current-head evidence is not proof that no review occurred.",
                                 "Branch protection and review validity are not evaluated."]))
    if classification == "draft":
        recommendations.append(_recommendation(
            "pr.draft", "continue_draft_work_before_review",
            "The pull request is explicitly marked as a draft.",
            0.99, [metadata_ref] if metadata_ref else [],
        ))

    linked_issues_value = (packet.get("requirements") or {}).get("linked_issues")
    linked_issues = linked_issues_value if isinstance(linked_issues_value, list) else []
    linked_errors = ((completeness.get("linked_issue_errors") or []))
    linked_work = []
    open_linked_refs = []
    for item in linked_issues:
        if not isinstance(item, dict):
            continue
        target_state = item.get("state") if item.get("state") in {"open", "closed"} else "unknown"
        ref = _evidence(
            evidence, "linked_issue", item.get("url"),
            f"Explicitly linked issue {item.get('reference')}: state={target_state}",
        )
        linked_work.append({
            "reference": item.get("reference"), "url": item.get("url"),
            "relationship": "explicit_closing_keyword", "target_state": target_state,
            "evidence_ref": ref,
        })
        if target_state == "open" and ref:
            open_linked_refs.append(ref)
    for item in linked_errors:
        if isinstance(item, dict):
            linked_work.append({
                "reference": item.get("reference"), "url": item.get("url"),
                "relationship": "explicit_closing_keyword",
                "target_state": "unresolved", "error": item.get("error"),
            })
    if classification in {"open_for_review", "draft"} and open_linked_refs:
        recommendations.append(_recommendation(
            "pr.linked_issue_open", "track_open_linked_work",
            "One or more explicitly linked issues remain open in the collected evidence.",
            0.90, open_linked_refs,
            limitations=["Linked issue state is a snapshot and may change after collection."],
        ))

    check_coverage = "unknown"
    if isinstance((ci.get("check_runs") or {}).get("complete"), bool):
        check_coverage = "complete" if ci["check_runs"]["complete"] else "partial"
    ci_state = (
        "failure" if failed_checks or failed_status_refs else
        "pending" if pending_checks or pending_statuses else
        "success" if check_runs and check_coverage == "complete"
        and all(item.get("conclusion") == "success" for item in check_runs if isinstance(item, dict))
        and all(isinstance(item, dict) for item in check_runs)
        and all(isinstance(item, dict) and item.get("state") == "success" for item in statuses)
        else "unknown"
    )
    coverage = {
        "source_report": "pr_review_packet",
        "source_report_schema": packet.get("schema_version"),
        "packet_complete": completeness.get("complete"),
        "check_runs": check_coverage,
        "ci_state": ci_state,
        "linked_issue_errors": linked_errors,
        "linked_work_resolution": "partial" if linked_errors else (
            "collected" if completeness.get("linked_issues") is True else "unknown"
        ),
        "reviews": "collected" if reviews_complete else "unknown",
        "review_assessment": review_assessment,
        "assessment": "not_performed",
        "labels_preserved": [],
    }
    return _record(
        "pull_request", source.get("repository"), url, pr.get("title"),
        "merged" if merged else state, classification, metadata_ref, evidence,
        recommendations, linked_work, coverage,
        {"draft": draft, "merged": merged, "base_ref": pr.get("base_ref"),
         "head_ref": pr.get("head_ref"), "base_sha": source.get("base_sha"),
         "head_sha": source.get("head_sha"), "review_states": review_states,
         "review_history": review_history,
         "ci_state": ci_state, "labels": []},
    )


def _record(
    item_type: str, repository: str | None, url: str, title: str | None,
    lifecycle: str, classification: str, classification_ref: str | None,
    evidence: list[dict[str, Any]], recommendations: list[dict[str, Any]],
    linked_work: list[dict[str, Any]], coverage: dict[str, Any],
    attributes: dict[str, Any],
) -> dict[str, Any]:
    identity = "|".join([
        item_type, url, str(attributes.get("updated_at") or ""),
        str(attributes.get("head_sha") or ""),
    ])
    triage_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
    return {
        "schema_version": SCHEMA_VERSION,
        "triage_id": triage_id,
        "record_type": "github_work_item_triage",
        "source": {"repository": repository, "url": url},
        "item": {"type": item_type, "title": title, "lifecycle": lifecycle,
                 "classification": classification, "attributes": attributes},
        "classification_evidence_refs": [classification_ref] if classification_ref else [],
        "recommendations": recommendations,
        "actions_applied": [],
        "action_status": "recommendations_only",
        "linked_work": linked_work,
        "evidence": evidence,
        "coverage": coverage,
    }


def build_triage_record(report: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(report, dict):
        raise ValueError("input must be a JSON object")
    if report.get("packet_type") == "github_pull_request_evidence":
        return _pr_triage(report)
    if isinstance(report.get("issue"), dict) and isinstance(report.get("source"), dict):
        return _issue_triage(report)
    raise ValueError("unsupported input: expected an Issue Analyzer report or PR evidence packet")


def render_markdown(record: dict[str, Any]) -> str:
    item, source = record["item"], record["source"]
    lines = [
        f"# Triage: {item.get('title') or 'Untitled work item'}", "",
        f"- Type: {item['type']}", f"- Source: {source['url']}",
        f"- Lifecycle: {item['lifecycle']}", f"- Classification: **{item['classification']}**",
        f"- Triage schema: {record['schema_version']}", f"- Triage ID: {record['triage_id']}",
        f"- Actions applied: none", "",
        "## Recommendations", "",
    ]
    if record["recommendations"]:
        for recommendation in record["recommendations"]:
            lines.extend([
                f"### {recommendation['action']}", "",
                recommendation["rationale"], "",
                f"- Rule: {recommendation['rule']}",
                f"- Confidence: {recommendation['confidence']:.2f} (rule-match confidence, not outcome probability)",
                f"- Evidence: {', '.join(recommendation['evidence_refs']) or 'none'}",
            ])
            if recommendation["limitations"]:
                lines.extend([f"- Limitation: {x}" for x in recommendation["limitations"]])
            lines.append("")
    else:
        lines.extend(["No recommendation was produced by the supported rules.", ""])
    lines.extend(["## Linked work", ""])
    if record["linked_work"]:
        lines.extend(
            f"- {x.get('reference') or 'Unknown reference'} — {x.get('target_state') or 'unknown'} — {x.get('url') or 'no URL'}"
            for x in record["linked_work"]
        )
    else:
        lines.append("No supported linked-work relationship was collected.")
    lines.extend(["", "## Evidence", ""])
    lines.extend(f"- [{x['ref']}] {x['kind']}: {x['claim']} — {x['url']}" for x in record["evidence"])
    lines.extend(["", "## Coverage and limitations", "",
        f"- Source report: {record['coverage'].get('source_report')}",
        f"- Source completeness: {record['coverage'].get('packet_complete', 'not reported')}",
        f"- Labels are preserved, not interpreted: {record['coverage'].get('labels_interpreted', False)}",
        "- Recommendations are advisory; this tool does not assign, label, comment, close, merge, or otherwise mutate GitHub.",
        "- Unknown or uncollected evidence is not treated as a negative finding.", ""])
    return "\n".join(lines)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="Existing Issue Analyzer JSON or PR evidence packet JSON")
    parser.add_argument("--output-dir", type=Path, default=Path("triage-report"))
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        payload = json.loads(args.input.read_text(encoding="utf-8"))
        record = build_triage_record(payload)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        (args.output_dir / "triage.json").write_text(
            json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
        )
        (args.output_dir / "triage.md").write_text(render_markdown(record), encoding="utf-8")
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        print(f"Triage failed: {exc}", file=sys.stderr)
        return 1
    print(f"Triage record: {args.output_dir / 'triage.json'}")
    print(f"Markdown report: {args.output_dir / 'triage.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
