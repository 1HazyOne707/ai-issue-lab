"""Read-only, evidence-linked GitHub pull-request packet collector."""
from __future__ import annotations
import argparse, json, os, re, sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, parse_qs
from urllib.request import Request, urlopen

API = "https://api.github.com"
PAGE_SIZE = 100
# GitHub REST PR endpoints, documented for API version 2022-11-28.
# https://docs.github.com/en/rest/pulls/pulls#list-commits-on-a-pull-request
# https://docs.github.com/en/rest/pulls/pulls#list-pull-requests-files
PR_COMMIT_LIMIT = 250
PR_FILE_LIMIT = 3000
CLOSING = re.compile(r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+(?:(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+))?#(?P<number>[1-9]\d*)\b", re.I)
HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")

class GitHubAPIError(RuntimeError): pass

class GitHubClient:
    def __init__(self, token: str):
        if not token: raise ValueError("GITHUB_TOKEN is required")
        self.token = token
    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if not path.startswith("/") or ".." in path: raise ValueError("Invalid GitHub API path")
        req = Request(API + path + (("?" + urlencode(params)) if params else ""), headers={
            "Accept": "application/vnd.github+json", "Authorization": f"Bearer {self.token}",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ai-issue-lab-pr-review-packet"})
        try:
            with urlopen(req, timeout=30) as response: raw = response.read()
        except HTTPError as exc:
            try: detail = json.loads(exc.read().decode()).get("message", "unknown API error")
            except Exception: detail = "unreadable API error"
            raise GitHubAPIError(f"HTTP {exc.code}: {detail} ({path})") from exc
        except URLError as exc: raise GitHubAPIError(f"GitHub API connection failed: {exc.reason}") from exc
        try: return json.loads(raw.decode())
        except (UnicodeDecodeError, json.JSONDecodeError) as exc: raise GitHubAPIError(f"Invalid JSON ({path})") from exc
    def collection(self, path: str) -> list[dict[str, Any]]:
        result, page = [], 1
        while True:
            data = self.get(path, {"per_page": PAGE_SIZE, "page": page})
            if not isinstance(data, list) or any(not isinstance(x, dict) for x in data):
                raise GitHubAPIError(f"Expected array of objects ({path}, page {page})")
            result.extend(data)
            if len(data) < PAGE_SIZE: return result
            page += 1

def validate_target(owner: str, repo: str, number: int) -> None:
    if not re.fullmatch(r"[A-Za-z0-9-]+", owner): raise ValueError(f"Invalid owner: {owner!r}")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", repo): raise ValueError(f"Invalid repository: {repo!r}")
    if number < 1: raise ValueError("PR number must be positive")

def linked_issue_refs(body: str, owner: str, repo: str) -> list[dict[str, Any]]:
    found = {}
    for m in CLOSING.finditer(body or ""):
        o, r, n = m.group("owner") or owner, m.group("repo") or repo, int(m.group("number"))
        found[(o.casefold(), r.casefold(), n)] = {"owner": o, "repo": r, "number": n,
            "reference": f"{o}/{r}#{n}", "url": f"https://github.com/{o}/{r}/issues/{n}", "source_text": m.group(0)}
    return list(found.values())

def acceptance_criteria(body: str) -> dict[str, Any]:
    sections, heading, lines = [], "Body", []
    def save():
        content = "\n".join(lines).strip()
        if heading != "Body" or content:
            bullets = [m.group(1).strip() for line in lines if (m := re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.+)$", line))]
            sections.append({"heading": heading, "content": content, "bullets": bullets})
    for line in (body or "").splitlines():
        m = HEADING.match(line)
        if m: save(); heading, lines = m.group(1).strip(), []
        else: lines.append(line)
    save()
    selected = [s for s in sections if "acceptance criteria" in s["heading"].casefold() or "definition of done" in s["heading"].casefold()]
    return {"sections": sections, "acceptance_criteria": [b for s in selected for b in s["bullets"]],
            "criteria_headings_found": [s["heading"] for s in selected]}

def user_login(value: Any) -> str | None:
    return value.get("login") if isinstance(value, dict) else None

def counted_endpoint(client: GitHubClient, path: str, key: str) -> dict[str, Any]:
    items, page, total, state = [], 1, None, None
    while True:
        payload = client.get(path, {"per_page": PAGE_SIZE, "page": page})
        if not isinstance(payload, dict) or not isinstance(payload.get(key), list):
            raise GitHubAPIError(f"Response missing {key} array ({path})")
        batch = payload[key]
        if any(not isinstance(x, dict) for x in batch): raise GitHubAPIError(f"Invalid {key} item")
        if page == 1: state = payload.get("state")
        if total is None and isinstance(payload.get("total_count"), int): total = payload["total_count"]
        items.extend(batch)
        if len(batch) < PAGE_SIZE: break
        page += 1
    return {"total_count_reported": total, "returned_count": len(items), "state": state,
            "complete": total is None or total == len(items), "items": items}

def source_records(kind: str, items: list[dict[str, Any]], fallback: str) -> list[dict[str, Any]]:
    records = []
    context_fields = ("path", "line", "side", "start_line", "start_side",
                      "original_line", "original_start_line", "diff_hunk",
                      "commit_id", "original_commit_id")
    for x in items:
        record = {"kind": kind, "id": x.get("id") or x.get("node_id"),
            "author": user_login(x.get("user")) or user_login(x.get("author")),
            "created_at": x.get("created_at") or x.get("submitted_at"), "updated_at": x.get("updated_at"),
            "state": x.get("state"), "body": x.get("body") or "",
            "url": x.get("html_url") or x.get("url") or fallback}
        record.update({key: x[key] for key in context_fields if key in x})
        records.append(record)
    return records

def collection_coverage(items: list[dict[str, Any]], declared: Any,
                        identity: str, api_limit: int) -> dict[str, Any]:
    """Corroborate metadata against unique returned identities, not row count alone."""
    values = [x.get(identity) for x in items]
    valid = [x for x in values if isinstance(x, str) and x.strip()]
    missing = len(values) - len(valid)
    unique = len(set(valid))
    duplicates = len(valid) - unique
    reported = isinstance(declared, int) and not isinstance(declared, bool) and declared >= 0
    at_limit = len(items) >= api_limit
    if not reported:
        reason = "reported_count_missing_or_invalid"
    elif missing:
        reason = "missing_identity"
    elif duplicates:
        reason = "duplicate_identity"
    elif len(items) > api_limit:
        reason = "documented_endpoint_limit_exceeded"
    elif unique != declared:
        reason = "documented_endpoint_limit_reached" if at_limit and unique < declared else "count_mismatch"
    else:
        reason = "matched"
    return {"complete": reason == "matched", "reason": reason,
            "unique_count": unique, "missing_identity_count": missing,
            "duplicate_identity_count": duplicates, "at_api_limit": at_limit}


def revision_identity(payload: Any) -> tuple[Any, Any]:
    if not isinstance(payload, dict):
        return None, None
    return tuple(payload.get(key, {}).get("sha") if isinstance(payload.get(key), dict) else None
                 for key in ("base", "head"))


def file_revision_refs(file: dict[str, Any]) -> list[str]:
    # Use only commit references actually supplied by the GitHub API.
    # The file's own "sha" is a blob hash, not a commit hash.
    refs = set()
    for field in ("blob_url", "raw_url", "contents_url"):
        value = file.get(field)
        if not isinstance(value, str):
            continue
        try:
            parsed = urlsplit(value)
            if parsed.scheme != "https":
                continue
            parts = parsed.path.split("/")
            if parsed.netloc == "github.com" and len(parts) >= 6 and parts[3] in ("blob", "raw"):
                ref = parts[4]
            elif parsed.netloc == "api.github.com" and parsed.path.startswith("/repos/"):
                refs.update(ref.lower() for ref in parse_qs(parsed.query).get("ref", [])
                            if re.fullmatch(r"[0-9a-fA-F]{40}", ref))
                continue
            else:
                continue
        except ValueError:
            continue
        if re.fullmatch(r"[0-9a-fA-F]{40}", ref):
            refs.add(ref.lower())
    return sorted(refs)


def check_snapshot(client: GitHubClient, path: str, base_sha: str, head_sha: str,
                   files: list[dict[str, Any]], commits: list[dict[str, Any]]) -> dict[str, Any]:
    reasons, file_observations = [], []
    initial = {"base_sha": base_sha, "head_sha": head_sha}
    final = None
    recheck_error = None
    try:
        last_base, last_head = revision_identity(client.get(path))
        if not isinstance(last_base, str) or not last_base or not isinstance(last_head, str) or not last_head:
            raise GitHubAPIError("Closing PR metadata missing base/head SHA")
        final = {"base_sha": last_base, "head_sha": last_head}
        if final != initial:
            reasons.append("metadata_revision_changed")
    except (GitHubAPIError, ValueError) as exc:
        recheck_error = str(exc)
        reasons.append("metadata_recheck_unavailable")
    # Full commit hashes allow corroboration of the API's head-side references.
    # Older caller-provided symbolic identities can only be compared as supplied.
    immutable_head = isinstance(head_sha, str) and bool(re.fullmatch(r"[0-9a-fA-F]{40}", head_sha))
    for file in files:
        observed = file_revision_refs(file)
        row = {"filename": file.get("filename"), "reported_commit_refs": observed,
               "status": "not_checked"}
        if file.get("status") == "removed":
            # Deleted files may legitimately point to the previous revision.
            row["status"] = "removed_reference_not_head_bound"
        elif immutable_head:
            if not observed:
                row["status"] = "file_revision_unavailable"
            elif any(ref != head_sha.lower() for ref in observed):
                row["status"] = "file_revision_mismatch"
            else:
                row["status"] = "head_reference_matches"
            if row["status"] in ("file_revision_unavailable", "file_revision_mismatch") and row["status"] not in reasons:
                reasons.append(row["status"])
        file_observations.append(row)
    head_returned = None
    if immutable_head:
        head_returned = any(isinstance(x.get("sha"), str) and x["sha"].lower() == head_sha.lower() for x in commits)
        if not head_returned:
            reasons.append("head_commit_not_returned")
    return {"status": "incomplete" if reasons else "observed_stable",
            "initial": initial, "final": final, "reasons": reasons,
            "metadata_recheck_error": recheck_error, "head_commit_returned": head_returned,
            "file_observations": file_observations,
            "note": "Two metadata observations and available head-side references; not an atomic snapshot. "
                    "Transient changes, base-side patch identity, and removed-file provenance may remain unobserved."}


def collect_packet(client: GitHubClient, owner: str, repo: str, number: int) -> dict[str, Any]:
    validate_target(owner, repo, number)
    root = f"/repos/{owner}/{repo}"
    pr = client.get(f"{root}/pulls/{number}")
    if not isinstance(pr, dict) or not isinstance(pr.get("base"), dict) or not isinstance(pr.get("head"), dict):
        raise GitHubAPIError("PR response missing base/head metadata")
    base_sha, head_sha = pr["base"].get("sha"), pr["head"].get("sha")
    if not base_sha or not head_sha: raise GitHubAPIError("PR response missing base/head SHA")
    files = client.collection(f"{root}/pulls/{number}/files")
    commits = client.collection(f"{root}/pulls/{number}/commits")
    reviews = client.collection(f"{root}/pulls/{number}/reviews")
    inline = client.collection(f"{root}/pulls/{number}/comments")
    discussion = client.collection(f"{root}/issues/{number}/comments")
    checks = counted_endpoint(client, f"{root}/commits/{head_sha}/check-runs", "check_runs")
    statuses = counted_endpoint(client, f"{root}/commits/{head_sha}/status", "statuses")
    # The first combined-status page supplies the aggregate state.
    statuses["note"] = "Combined status reports latest status per context, not full status-event history."
    refs, issues, issue_errors = linked_issue_refs(pr.get("body") or "", owner, repo), [], []
    for ref in refs:
        try:
            issue = client.get(f"/repos/{ref['owner']}/{ref['repo']}/issues/{ref['number']}")
            if not isinstance(issue, dict) or not isinstance(issue.get("title"), str): raise GitHubAPIError("Linked issue response missing title")
            issues.append({"reference": ref["reference"], "url": issue.get("html_url") or ref["url"],
                "title": issue["title"], "state": issue.get("state"), "body": issue.get("body") or "",
                **acceptance_criteria(issue.get("body") or "")})
        except (GitHubAPIError, ValueError) as exc: issue_errors.append({"reference": ref["reference"], "url": ref["url"], "error": str(exc)})
    snapshot = check_snapshot(client, f"{root}/pulls/{number}", base_sha, head_sha, files, commits)
    declared = pr.get("changed_files")
    declared_commits = pr.get("commits")
    file_coverage = collection_coverage(files, declared, "filename", PR_FILE_LIMIT)
    commit_coverage = collection_coverage(commits, declared_commits, "sha", PR_COMMIT_LIMIT)
    missing = [x.get("filename") for x in files if not isinstance(x.get("patch"), str)]
    file_records = [{k: x.get(k) for k in ("filename", "status", "additions", "deletions", "changes",
        "previous_filename", "blob_url", "raw_url", "contents_url", "patch")} | {"patch_available": isinstance(x.get("patch"), str)} for x in files]
    commit_records = [{"sha": x.get("sha"), "url": x.get("html_url") or x.get("url"),
        "message": (x.get("commit") or {}).get("message") or "", "author": user_login(x.get("author")),
        "committer": user_login(x.get("committer")), "committed_at": ((x.get("commit") or {}).get("committer") or {}).get("date")}
        for x in commits]
    completeness = {"snapshot_consistent": snapshot["status"] == "observed_stable", "pr_metadata": True,
        "changed_file_list": file_coverage["complete"], "changed_file_count_reported": declared,
        "changed_file_count_returned": len(files), "changed_file_unique_count": file_coverage["unique_count"],
        "changed_file_missing_identity_count": file_coverage["missing_identity_count"],
        "changed_file_duplicate_identity_count": file_coverage["duplicate_identity_count"],
        "changed_file_coverage_reason": file_coverage["reason"],
        "github_3000_file_api_limit_reached": file_coverage["at_api_limit"],
        # Retain the deprecated 1.0 key for existing consumers; 300 is not a
        # GitHub PR file limit and this field must never indicate truncation.
        "github_300_file_api_limit_reached": False,
        "patches": not missing, "files_without_patch": missing,
        "commits": commit_coverage["complete"], "commit_count_reported": declared_commits,
        "commit_count_returned": len(commits), "commit_unique_count": commit_coverage["unique_count"],
        "commit_missing_identity_count": commit_coverage["missing_identity_count"],
        "commit_duplicate_identity_count": commit_coverage["duplicate_identity_count"],
        "commit_coverage_reason": commit_coverage["reason"],
        "github_250_commit_api_limit_reached": commit_coverage["at_api_limit"],
        "reviews": True, "inline_review_comments": True, "pr_discussion_comments": True,
        "check_runs": checks["complete"], "combined_status": statuses["complete"],
        "linked_issues": not issue_errors, "linked_issue_errors": issue_errors}
    # Endpoint-limit flags are informational: exactly 250/3000 corroborated
    # unique rows may be complete. They are not independent evidence categories.
    required = ("snapshot_consistent", "pr_metadata", "changed_file_list", "patches", "commits", "reviews",
                "inline_review_comments", "pr_discussion_comments", "check_runs",
                "combined_status", "linked_issues")
    complete = all(completeness[key] for key in required)
    return {"schema_version": "1.0", "packet_type": "github_pull_request_evidence",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "assessment": {"status": "not_performed", "note": "Evidence only; no correctness, security, or quality verdict has been produced."},
        "source": {"repository": f"{owner}/{repo}", "pull_request_number": number,
            "pull_request_url": pr.get("html_url") or f"https://github.com/{owner}/{repo}/pull/{number}",
            "api_url": pr.get("url"), "base_sha": base_sha, "head_sha": head_sha},
        "pull_request": {k: pr.get(k) for k in ("title", "body", "state", "draft", "merged", "created_at",
            "updated_at", "merged_at", "additions", "deletions")} | {"author": user_login(pr.get("user")),
            "base_ref": pr["base"].get("ref"), "head_ref": pr["head"].get("ref"), "changed_files_reported": declared, "commits_reported": declared_commits},
        "requirements": {"linked_issue_references": refs, "linked_issues": issues,
            "acceptance_criteria": [{"issue": i["reference"], "url": i["url"], "criterion": c} for i in issues for c in i["acceptance_criteria"]]},
        "snapshot": snapshot,
        "changed_files": file_records, "commits": commit_records,
        "ci": {"head_sha": head_sha, "check_runs": checks, "combined_status": statuses},
        "discussion": {"reviews": source_records("review", reviews, pr.get("html_url", "")),
            "inline_review_comments": source_records("inline_review_comment", inline, pr.get("html_url", "")),
            "pr_discussion_comments": source_records("pr_discussion_comment", discussion, pr.get("html_url", ""))},
        "completeness": {"complete": complete, **completeness}}

def render_markdown(packet: dict[str, Any]) -> str:
    p, s, c = packet["pull_request"], packet["source"], packet["completeness"]
    out = [f"# PR evidence packet: {p.get('title') or 'Untitled PR'}", "", f"- PR: {s['pull_request_url']}",
        f"- Repository: {s['repository']}", f"- Base SHA: {s['base_sha']}", f"- Head SHA: {s['head_sha']}",
        f"- Generated: {packet['generated_at']}", f"- Evidence complete: **{c['complete']}**", "",
        "> Evidence only. Contributor code was not executed; no review verdict was produced.", "", "## Completeness", ""]
    out.extend(f"- {k}: {v}" for k, v in c.items() if k not in {"complete", "files_without_patch", "linked_issue_errors", "github_300_file_api_limit_reached"})
    if "snapshot" in packet:
        snapshot = packet["snapshot"]
        out.extend(["", "## Snapshot consistency", f"- Status: {snapshot['status']}",
                    f"- Initial revision: {snapshot['initial']}", f"- Closing revision: {snapshot['final']}",
                    f"- Reasons: {', '.join(snapshot['reasons']) or 'none observed'}",
                    f"- {snapshot['note']}"])
        if snapshot["metadata_recheck_error"]:
            out.append(f"- Closing metadata unavailable: {snapshot['metadata_recheck_error']}")
        for file in snapshot["file_observations"]:
            if file["status"] in ("file_revision_mismatch", "file_revision_unavailable"):
                out.append(f"- {file['filename']}: {file['status']} ({file['reported_commit_refs']})")
    for i in packet["requirements"]["linked_issues"]:
        out.extend(["", f"## [{i['reference']}]({i['url']}) — {i['title']}", f"- State: {i.get('state')}"])
        out.extend([f"- Acceptance criterion: {x}" for x in i["acceptance_criteria"]] or ["- No criteria bullets found under recognized headings."])
    out.extend(f"- Linked issue unavailable: {x['reference']}: {x['error']}" for x in c["linked_issue_errors"])
    out.extend(["", "## Changed files", ""])
    for x in packet["changed_files"]:
        out.extend([f"### {x['filename']}", f"- Status: {x.get('status')}; +{x.get('additions') or 0}/-{x.get('deletions') or 0}"])
        if x.get("blob_url"): out.append(f"- Source: {x['blob_url']}")
        out.extend(["", "~~~diff", x["patch"], "~~~"] if x["patch_available"] else ["- Patch unavailable (binary, oversized, or omitted)."])
    out.extend(["", "## Commits", ""])
    if not packet["commits"]:
        out.append("- None returned.")
    for x in packet["commits"]:
        sha = x.get("sha")
        label = sha[:12] if isinstance(sha, str) and sha.strip() else "commit identity unavailable"
        if x.get("url"):
            label = f"[{label}]({x['url']})"
        out.append(f"- {label} — {(x['message'].splitlines() or ['(no message)'])[0]}")
    out.extend(["", "## CI evidence", f"- Combined status: {packet['ci']['combined_status']['state']}"])
    out.extend(f"- [{x.get('name')}]({x.get('details_url')}) — {x.get('status')} / {x.get('conclusion')}" for x in packet["ci"]["check_runs"]["items"])
    out.extend(f"- [{x.get('context')}]({x.get('target_url')}) — {x.get('state')}" for x in packet["ci"]["combined_status"]["items"])
    out.extend(["", "## Discussion", ""])
    for key, title in (("reviews", "Reviews"), ("inline_review_comments", "Inline review comments"), ("pr_discussion_comments", "PR discussion comments")):
        out.append(f"### {title}")
        records = packet["discussion"][key]
        if not records:
            out.append("- None returned.")
        for x in records:
            location = ""
            if key == "inline_review_comments" and x.get("path"):
                location = f" — {x['path']}:{x.get('line') or x.get('original_line') or 'line unavailable'}"
            out.append(f"- {x.get('author') or 'unknown'} ({x.get('created_at') or 'date unknown'}){location}: {x.get('body') or '(empty)'} — {x.get('url')}")
            if key == "inline_review_comments" and x.get("diff_hunk"):
                out.extend(["", "~~~diff", x["diff_hunk"], "~~~"])
    out.extend(["", "## Assessment boundary", packet["assessment"]["note"],
        "The collector does not run tests, execute PR code, inspect files beyond available patches, or make approval decisions.", ""])
    return "\n".join(out)

def write_packet(packet: dict[str, Any], output_dir: Path) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    jp, mp = output_dir / "pr-review-packet.json", output_dir / "pr-review-packet.md"
    jp.write_text(json.dumps(packet, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    mp.write_text(render_markdown(packet), encoding="utf-8")
    return jp, mp

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", default=os.getenv("OWNER"), required=os.getenv("OWNER") is None)
    parser.add_argument("--repo", default=os.getenv("REPO"), required=os.getenv("REPO") is None)
    parser.add_argument("--pr", type=int, default=int(os.environ["PR_NUMBER"]) if os.getenv("PR_NUMBER") else None)
    parser.add_argument("--output-dir", type=Path, default=Path("pr-review-packet"))
    args = parser.parse_args()
    if args.pr is None: parser.error("--pr or PR_NUMBER is required")
    try:
        packet = collect_packet(GitHubClient(os.getenv("GITHUB_TOKEN", "")), args.owner, args.repo, args.pr)
        paths = write_packet(packet, args.output_dir)
    except (GitHubAPIError, OSError, ValueError) as exc:
        print(f"PR review packet collection failed: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {paths[0]} and {paths[1]}")
    print(f"Evidence collection complete: {packet['completeness']['complete']}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
