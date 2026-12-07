"""Collect repository activity and emit deduplicated, evidence-linked events."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API_ROOT = "https://api.github.com"
PAGE_SIZE = 100
FAILURE_CONCLUSIONS = {"failure", "timed_out", "action_required", "startup_failure", "stale"}


class GitHubAPIError(RuntimeError):
    """Raised when GitHub returns an unusable API response."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(value: str | None, fallback: datetime) -> datetime:
    if not value:
        return fallback
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return fallback


def request_json(path: str, token: str, params: dict[str, Any] | None = None) -> Any:
    query = f"?{urlencode(params)}" if params else ""
    url = f"{API_ROOT}{path}{query}"
    request = Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ai-issue-lab-repository-watcher",
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            payload = response.read()
    except HTTPError as exc:
        try:
            message = json.loads(exc.read().decode("utf-8")).get("message", "unknown API error")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            message = "unreadable API error response"
        raise GitHubAPIError(f"HTTP {exc.code}: {message} ({path})") from exc
    except URLError as exc:
        raise GitHubAPIError(f"Could not reach GitHub API: {exc.reason} ({path})") from exc
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GitHubAPIError(f"GitHub API returned invalid JSON ({path})") from exc


def collection(path: str, token: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    query = dict(params or {})
    query.setdefault("per_page", PAGE_SIZE)
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        query["page"] = page
        payload = request_json(path, token, query)
        if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
            raise GitHubAPIError(f"Expected an array of objects ({path}, page {page})")
        items.extend(payload)
        if len(payload) < PAGE_SIZE:
            return items
        page += 1


def discover_repositories(owner: str, token: str) -> tuple[list[dict[str, Any]], str]:
    if not re.fullmatch(r"[A-Za-z0-9-]+", owner):
        raise ValueError(f"Invalid GitHub owner: {owner!r}")
    try:
        identity = request_json("/user", token)
    except GitHubAPIError:
        identity = {}
    if isinstance(identity, dict) and identity.get("login", "").casefold() == owner.casefold():
        path = "/user/repos"
        params = {"affiliation": "owner", "sort": "updated"}
        discovery_scope = "authenticated_owner_public_only"
    else:
        path = f"/users/{owner}/repos"
        params = {"type": "owner", "sort": "updated"}
        discovery_scope = "public_owner_fallback"
    repositories = collection(path, token, params)
    owned = [
        repo for repo in repositories
        if (repo.get("owner") or {}).get("login", "").casefold() == owner.casefold()
        and not repo.get("archived", False)
        and not repo.get("private", False)
    ]
    return owned, discovery_scope


def event_key(kind: str, item_id: Any, updated_at: str | None) -> str:
    return f"{kind}:{item_id}:{updated_at or 'unknown'}"


def record_event(
    events: list[dict[str, Any]], seen: dict[str, str], repo: str, kind: str,
    item_id: Any, updated_at: str | None, occurred_at: str | None, url: str | None,
    summary: dict[str, Any],
) -> None:
    key = f"{repo}:{event_key(kind, item_id, updated_at)}"
    if key in seen:
        return
    seen[key] = utc_now().isoformat()
    events.append({
        "repository": repo,
        "kind": kind,
        "id": item_id,
        "updated_at": updated_at,
        "occurred_at": occurred_at or updated_at,
        "url": url,
        "summary": summary,
    })


def compact_user(value: Any) -> str | None:
    return value.get("login") if isinstance(value, dict) else None


def scan_repository(
    full_name: str, token: str, repo_state: dict[str, Any], lookback_hours: int,
) -> tuple[list[dict[str, Any]], list[str], list[str], bool]:
    events: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []
    complete = True
    now = utc_now()
    previous = parse_time(repo_state.get("last_successful_scan"), now - timedelta(hours=lookback_hours))
    since = (previous - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    seen = repo_state.setdefault("seen", {})
    if not isinstance(seen, dict):
        seen = {}
        repo_state["seen"] = seen

    def attempt(label: str, operation):
        nonlocal complete
        try:
            return operation()
        except (GitHubAPIError, OSError, ValueError) as exc:
            complete = False
            errors.append(f"{label}: {exc}")
            return None

    issue_items = attempt(
        "issues and pull requests",
        lambda: collection(f"/repos/{full_name}/issues", token, {"state": "all", "since": since}),
    )
    if issue_items is not None:
        for item in issue_items:
            is_pr = isinstance(item.get("pull_request"), dict)
            kind = "pull_request" if is_pr else "issue"
            record_event(
                events, seen, full_name, kind, item.get("id"), item.get("updated_at"),
                item.get("created_at"), item.get("html_url"),
                {
                    "number": item.get("number"), "title": item.get("title"),
                    "state": item.get("state"), "author": compact_user(item.get("user")),
                    "labels": [label.get("name") for label in item.get("labels", []) if isinstance(label, dict)],
                },
            )
            if is_pr:
                number = item.get("number")
                if not isinstance(number, int):
                    continue
                pull = attempt(
                    f"pull request #{number}",
                    lambda number=number: request_json(f"/repos/{full_name}/pulls/{number}", token),
                )
                if isinstance(pull, dict):
                    reviews = attempt(
                        f"reviews for pull request #{number}",
                        lambda number=number: collection(f"/repos/{full_name}/pulls/{number}/reviews", token),
                    )
                    if reviews is not None:
                        for review in reviews:
                            record_event(
                                events, seen, full_name, "pull_request_review", review.get("id"),
                                review.get("submitted_at"), review.get("submitted_at"),
                                review.get("html_url") or pull.get("html_url"),
                                {
                                    "pull_request": number, "state": review.get("state"),
                                    "author": compact_user(review.get("user")), "body": review.get("body") or "",
                                },
                            )

    issue_comments = attempt(
        "issue comments",
        lambda: collection(f"/repos/{full_name}/issues/comments", token, {"since": since}),
    )
    if issue_comments is not None:
        for comment in issue_comments:
            record_event(
                events, seen, full_name, "issue_comment", comment.get("id"), comment.get("updated_at"),
                comment.get("created_at"), comment.get("html_url"),
                {
                    "author": compact_user(comment.get("user")), "body": comment.get("body") or "",
                    "issue_url": comment.get("issue_url"),
                },
            )

    review_comments = attempt(
        "pull request review comments",
        lambda: collection(f"/repos/{full_name}/pulls/comments", token, {"since": since}),
    )
    if review_comments is not None:
        for comment in review_comments:
            record_event(
                events, seen, full_name, "pull_request_review_comment", comment.get("id"),
                comment.get("updated_at"), comment.get("created_at"), comment.get("html_url"),
                {
                    "author": compact_user(comment.get("user")), "body": comment.get("body") or "",
                    "path": comment.get("path"), "pull_request_url": comment.get("pull_request_url"),
                },
            )

    try:
        runs = request_json(f"/repos/{full_name}/actions/runs", token, {"per_page": PAGE_SIZE})
    except GitHubAPIError as exc:
        if "HTTP 403" in str(exc) or "HTTP 404" in str(exc):
            warnings.append(f"workflow runs are not accessible with this token: {exc}")
            runs = None
        else:
            complete = False
            errors.append(f"workflow runs: {exc}")
            runs = None
    if runs is not None:
        if not isinstance(runs, dict) or not isinstance(runs.get("workflow_runs"), list):
            complete = False
            errors.append("workflow runs: response is missing workflow_runs array")
        else:
            total_runs = runs.get("total_count")
            if isinstance(total_runs, int) and total_runs > len(runs["workflow_runs"]):
                warnings.append(
                    f"only the newest {len(runs['workflow_runs'])} of {total_runs} workflow runs were returned"
                )
            for run in runs["workflow_runs"]:
                if not isinstance(run, dict):
                    continue
                updated = parse_time(run.get("updated_at"), now)
                if updated < previous or run.get("conclusion") not in FAILURE_CONCLUSIONS:
                    continue
                record_event(
                    events, seen, full_name, "workflow_failure", run.get("id"), run.get("updated_at"),
                    run.get("created_at"), run.get("html_url"),
                    {
                        "name": run.get("name"), "workflow": (run.get("workflow") or {}).get("name"),
                        "status": run.get("status"), "conclusion": run.get("conclusion"),
                        "branch": run.get("head_branch"), "event": run.get("event"),
                    },
                )

    if complete:
        repo_state["last_successful_scan"] = now.isoformat()
    cutoff = (now - timedelta(days=90)).isoformat()
    for key, timestamp in list(seen.items()):
        if not isinstance(timestamp, str) or timestamp < cutoff:
            del seen[key]
    return events, errors, warnings, complete


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Repository activity report", "",
        f"- Owner: `{report['owner']}`",
        f"- Generated: `{report['generated_at']}`",
        f"- Repositories discovered: {report['repository_count']}",
        f"- New events: {len(report['events'])}",
        f"- Repository discovery scope: `{report['discovery_scope']}`",
        f"- Repositories with incomplete scans: {len(report['errors'])}",
        f"- Collection warnings: {len(report['warnings'])}", "",
    ]
    lines.extend(["## Repositories scanned", ""])
    lines.extend(f"- `{name}`" for name in report["repositories"])
    lines.append("")
    if report["events"]:
        lines.extend(["## New activity", ""])
        for event in report["events"]:
            title = event["summary"].get("title") or event["summary"].get("name") or event["kind"]
            lines.extend([
                f"### `{event['repository']}` · {event['kind']} · {title}", "",
                f"- Updated: {event.get('updated_at') or 'unknown'}",
                f"- Source: {event.get('url') or 'URL unavailable'}",
            ])
            summary = event["summary"]
            for key in ("state", "conclusion", "author", "branch", "event", "path"):
                if summary.get(key) is not None:
                    lines.append(f"- {key.replace('_', ' ').title()}: {summary[key]}")
            body = summary.get("body")
            if body:
                excerpt = body.strip()
                if len(excerpt) > 1200:
                    excerpt = excerpt[:1200] + "…"
                lines.extend(["", excerpt])
            lines.append("")
    else:
        lines.extend(["## New activity", "", "No new events were found in this scan.", ""])
    if report["errors"]:
        lines.extend(["## Incomplete scans", ""])
        for error in report["errors"]:
            lines.append(f"- `{error['repository']}` — {error['message']}")
        lines.append("")
    if report["warnings"]:
        lines.extend(["## Collection warnings", ""])
        for warning in report["warnings"]:
            lines.append(f"- `{warning['repository']}` — {warning['message']}")
        lines.append("")
    lines.extend([
        "## Collection scope", "",
        "Issue and pull-request updates, issue comments, pull-request reviews and review comments, "
        "and failed GitHub Actions runs. Event records retain source URLs and are deduplicated "
        "using persistent per-repository state.", "",
    ])
    return "\n".join(lines)


def write_report(report: dict[str, Any], output_dir: Path) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "watch-report.json"
    markdown_path = output_dir / "watch-report.md"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    markdown_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, markdown_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--state-file", type=Path, default=Path("watcher-state.json"))
    parser.add_argument("--output-dir", type=Path, default=Path("watch-report"))
    parser.add_argument("--lookback-hours", type=int, default=24)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("Repository watch failed: GITHUB_TOKEN is required", file=sys.stderr)
        return 1
    if args.lookback_hours < 1 or args.lookback_hours > 168:
        print("Repository watch failed: lookback hours must be between 1 and 168", file=sys.stderr)
        return 1
    try:
        repositories, discovery_scope = discover_repositories(args.owner, token)
        if args.state_file.exists():
            state = json.loads(args.state_file.read_text(encoding="utf-8"))
        else:
            state = {"schema_version": "1.0", "repositories": {}}
        if not isinstance(state, dict) or not isinstance(state.get("repositories", {}), dict):
            raise ValueError("State file must contain a repositories object")
        repo_states = state.setdefault("repositories", {})
        events: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        warnings: list[dict[str, str]] = []
        for repo in repositories:
            full_name = repo.get("full_name")
            if not isinstance(full_name, str):
                continue
            repo_state = repo_states.setdefault(full_name, {})
            new_events, repo_errors, repo_warnings, _ = scan_repository(full_name, token, repo_state, args.lookback_hours)
            events.extend(new_events)
            errors.extend({"repository": full_name, "message": error} for error in repo_errors)
            warnings.extend({"repository": full_name, "message": warning} for warning in repo_warnings)
        events.sort(key=lambda event: event.get("occurred_at") or "")
        state["schema_version"] = "1.0"
        state["last_scan_at"] = utc_now().isoformat()
        args.state_file.parent.mkdir(parents=True, exist_ok=True)
        args.state_file.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        report = {
            "schema_version": "1.0", "owner": args.owner,
            "generated_at": utc_now().isoformat(), "repository_count": len(repositories),
            "discovery_scope": discovery_scope,
            "repositories": sorted(repo["full_name"] for repo in repositories if isinstance(repo.get("full_name"), str)),
            "events": events, "errors": errors, "warnings": warnings,
        }
        write_report(report, args.output_dir)
    except (GitHubAPIError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Repository watch failed: {exc}", file=sys.stderr)
        return 1
    print(f"Discovered {len(repositories)} repositories; collected {len(events)} new events")
    print(f"Incomplete repository scans: {len(errors)}")
    print(f"Collection warnings: {len(warnings)}")
    print(f"JSON report: {args.output_dir / 'watch-report.json'}")
    print(f"Markdown report: {args.output_dir / 'watch-report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
