"""Read-only inventory of owned GitHub repositories and their local checkouts.

The report is written only to stdout. Do not upload or publish it: it may contain
private repository names and local working-tree state.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote


OWNER_RE = re.compile(r"^[A-Za-z0-9-]+$")
GITHUB_REMOTE_RE = re.compile(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$")


class CommandError(RuntimeError):
    """A read-only Git or GitHub CLI command failed."""


def run_command(
    args: Sequence[str], cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        result = subprocess.run(
            list(args), cwd=cwd, env=env, text=True,
            capture_output=True, check=False, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CommandError(f"{args[0]} could not be run: {exc}") from exc
    if result.returncode:
        detail = result.stderr.strip() or f"exit status {result.returncode}"
        raise CommandError(f"{args[0]} failed: {detail}")
    return result


def gh_json_lines(args: Sequence[str]) -> list[dict[str, Any]]:
    result = run_command(["gh", *args])
    records: list[dict[str, Any]] = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        value = json.loads(line)
        if isinstance(value, dict):
            records.append(value)
    return records


def discover_owned_repositories() -> tuple[str, list[dict[str, Any]]]:
    identity = run_command(["gh", "api", "user", "--jq", ".login"]).stdout.strip()
    if not OWNER_RE.fullmatch(identity):
        raise CommandError("authenticated GitHub identity was empty or invalid")
    records = gh_json_lines([
        "api", "/user/repos?affiliation=owner&per_page=100", "--paginate",
        "--jq", ".[] | @json",
    ])
    owned = [
        repo for repo in records
        if (repo.get("owner") or {}).get("login", "").casefold() == identity.casefold()
        and repo.get("fork") is False
    ]
    owned.sort(key=lambda repo: str(repo.get("full_name", "")).casefold())
    return identity, owned


def git_value(path: Path, *args: str, optional: bool = False) -> str | None:
    try:
        return run_command(["git", "-C", str(path), *args]).stdout.strip()
    except CommandError:
        if optional:
            return None
        raise


def parse_porcelain_status(output: str) -> dict[str, int]:
    counts = {
        "entries": 0, "modified": 0, "added": 0, "deleted": 0,
        "renamed": 0, "copied": 0, "untracked": 0, "conflicted": 0,
    }
    for line in output.splitlines():
        if len(line) < 3:
            continue
        status = line[:2]
        counts["entries"] += 1
        if status == "??":
            counts["untracked"] += 1
            continue
        if "M" in status:
            counts["modified"] += 1
        if "A" in status:
            counts["added"] += 1
        if "D" in status:
            counts["deleted"] += 1
        if "R" in status:
            counts["renamed"] += 1
        if "C" in status:
            counts["copied"] += 1
        if any(char in status for char in ("U",)) or status in {"AA", "DD"}:
            counts["conflicted"] += 1
    return counts


def parse_github_remote(remote_url: str | None) -> str | None:
    if not remote_url:
        return None
    match = GITHUB_REMOTE_RE.search(remote_url.strip())
    if not match:
        return None
    return f"{match.group(1)}/{match.group(2).removesuffix('.git')}".casefold()


def compare_via_github(
    full_name: str, local_head: str, remote_head: str,
) -> dict[str, Any]:
    try:
        payload = run_command([
            "gh", "api",
            f"repos/{full_name}/compare/{local_head}...{remote_head}",
            "--jq", "{status: .status, ahead_by: .ahead_by, behind_by: .behind_by}",
        ]).stdout
        comparison = json.loads(payload)
        remote_ahead = int(comparison["ahead_by"])
        remote_behind = int(comparison["behind_by"])
    except (CommandError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return {
            "status": "unknown_remote_comparison_unavailable",
            "local_ahead": None, "local_behind": None,
        }
    return {
        "status": {
            "identical": "identical",
            "ahead": "behind",
            "behind": "local_ahead",
            "diverged": "diverged",
        }.get(str(comparison.get("status")), "unknown_remote_comparison_status"),
        "local_ahead": remote_behind,
        "local_behind": remote_ahead,
        "comparison_source": "github_compare_api",
    }


def relation_to_commit(
    path: Path, local_head: str, remote_head: str, full_name: str | None = None,
) -> dict[str, Any]:
    present = subprocess.run(
        ["git", "-C", str(path), "cat-file", "-e", f"{remote_head}^{{commit}}"],
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        text=True, capture_output=True, check=False, timeout=30,
    )
    if present.returncode:
        if full_name:
            return compare_via_github(full_name, local_head, remote_head)
        return {
            "status": "unknown_remote_commit_not_in_local_object_database",
            "local_ahead": None, "local_behind": None,
        }
    try:
        counts = run_command([
            "git", "-C", str(path), "rev-list", "--left-right", "--count",
            f"{local_head}...{remote_head}",
        ]).stdout.split()
        ahead, behind = int(counts[0]), int(counts[1])
    except (CommandError, ValueError, IndexError):
        return {"status": "unknown_comparison_failed", "local_ahead": None, "local_behind": None}
    if ahead == 0 and behind == 0:
        status = "identical"
    elif ahead > 0 and behind == 0:
        status = "local_ahead"
    elif ahead == 0 and behind > 0:
        status = "behind"
    else:
        status = "diverged"
    return {"status": status, "local_ahead": ahead, "local_behind": behind}


def remote_commit_sha(full_name: str, branch: str) -> str | None:
    if not branch or branch.startswith("-"):
        return None
    try:
        value = run_command([
            "gh", "api", f"repos/{full_name}/commits/{quote(branch, safe='')}", "--jq", ".sha",
        ]).stdout.strip()
    except CommandError as exc:
        if "HTTP 404" in str(exc) or "HTTP 422" in str(exc):
            return None
        raise
    return value if re.fullmatch(r"[0-9a-fA-F]{40,64}", value) else None


def inspect_checkout(repo: dict[str, Any], root: Path) -> dict[str, Any]:
    full_name = str(repo.get("full_name") or "")
    repo_name = full_name.split("/", 1)[-1]
    path = root / repo_name
    result: dict[str, Any] = {
        "repository": full_name,
        "private": bool(repo.get("private", False)),
        "archived": bool(repo.get("archived", False)),
        "default_branch": repo.get("default_branch"),
        "local_path": str(path),
        "checkout_status": "present" if (path / ".git").exists() else "missing",
    }
    if result["checkout_status"] == "missing":
        return result

    try:
        top_level = git_value(path, "rev-parse", "--show-toplevel")
        if Path(top_level or "").resolve() != path.resolve():
            result["checkout_status"] = "path_is_not_repository_root"
            return result
        head = git_value(path, "rev-parse", "HEAD")
        branch = git_value(path, "branch", "--show-current") or None
        upstream = git_value(
            path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}",
            optional=True,
        )
        origin_url = git_value(path, "remote", "get-url", "origin", optional=True)
        status_output = git_value(
            path, "status", "--porcelain=v1", "--untracked-files=all",
        ) or ""
        result.update({
            "checkout_status": "present",
            "branch": branch,
            "head": head,
            "upstream": upstream,
            "working_tree": parse_porcelain_status(status_output),
            "origin_matches_github_repository": (
                parse_github_remote(origin_url) == full_name.casefold()
            ),
        })
        if upstream:
            try:
                counts = git_value(
                    path, "rev-list", "--left-right", "--count", f"HEAD...{upstream}",
                )
                ahead, behind = (int(value) for value in (counts or "").split())
                result["tracking_ref_relation"] = {
                    "status": "identical" if ahead == 0 and behind == 0 else (
                        "local_ahead" if ahead > 0 and behind == 0 else (
                            "behind" if ahead == 0 and behind > 0 else "diverged"
                        )
                    ),
                    "local_ahead": ahead,
                    "local_behind": behind,
                    "freshness": "local_remote_tracking_ref_not_refreshed_by_this_collector",
                }
            except (CommandError, ValueError):
                result["tracking_ref_relation"] = {"status": "unknown"}
        else:
            result["tracking_ref_relation"] = {"status": "no_upstream"}

        if not result["origin_matches_github_repository"]:
            result["remote_comparisons"] = {
                "status": "skipped_origin_missing_or_points_elsewhere",
            }
        else:
            default_branch = str(repo.get("default_branch") or "")
            default_sha = remote_commit_sha(full_name, default_branch)
            branch_sha = remote_commit_sha(full_name, branch) if branch else None
            comparisons: dict[str, Any] = {}
            if default_sha:
                comparisons["default_branch"] = {
                    "remote_head": default_sha,
                    **relation_to_commit(path, head or "", default_sha, full_name),
                }
            else:
                comparisons["default_branch"] = {"status": "remote_branch_missing_or_unavailable"}
            if branch and branch != default_branch:
                if branch_sha:
                    comparisons["same_name_remote_branch"] = {
                        "remote_head": branch_sha,
                        **relation_to_commit(path, head or "", branch_sha, full_name),
                    }
                else:
                    comparisons["same_name_remote_branch"] = {"status": "remote_branch_missing"}
            result["remote_comparisons"] = comparisons
    except CommandError as exc:
        result["checkout_status"] = "inspection_failed"
        result["error"] = str(exc)
    return result


def build_report(root: Path) -> dict[str, Any]:
    owner, repositories = discover_owned_repositories()
    inspected = [inspect_checkout(repo, root) for repo in repositories]
    return {
        "schema_version": "1.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "owner": owner,
        "root": str(root),
        "repository_count": len(inspected),
        "present_checkouts": sum(item["checkout_status"] == "present" for item in inspected),
        "missing_checkouts": sum(item["checkout_status"] == "missing" for item in inspected),
        "inspection_failures": sum(item["checkout_status"] == "inspection_failed" for item in inspected),
        "repositories": inspected,
        "privacy": "local_output_only_do_not_upload_or_publish",
        "mutations": "none",
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / "GitHub")
    args = parser.parse_args(argv)
    try:
        report = build_report(args.root.expanduser().resolve())
    except (CommandError, json.JSONDecodeError) as exc:
        print(f"Local checkout audit failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
