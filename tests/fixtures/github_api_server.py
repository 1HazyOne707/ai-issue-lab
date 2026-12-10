"""Loopback-only GitHub REST API fixture server for integration tests."""
from __future__ import annotations

import base64
import json
import threading
import zipfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

FIXTURE_ROOT = Path(__file__).parent / "engineering_agent" / "repositories" / "fixture-owner"
FIXTURE_REPOSITORIES = ("success", "failure", "partial", "private", "denied")
FIXTURE_TOKEN = "fixture-token"
FIXTURE_TIME = "2026-12-09T00:00:00Z"
FAILED_SHA = "f" * 40
PREVIOUS_SHA = "b" * 40


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value).encode("utf-8")


def _log_archive() -> bytes:
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "build/Run Tests.txt",
            'Traceback (most recent call last):\n'
            '  File "/home/runner/work/failure/failure/src/app.py", line 3, in calculate\n'
            '    raise ValueError("fixture failure")\n'
            'ValueError: fixture failure\n'
            'Error: test command failed\n',
        )
    return buffer.getvalue()


def _repo_metadata(name: str) -> dict[str, Any]:
    return {
        "id": FIXTURE_REPOSITORIES.index(name) + 1,
        "name": name,
        "full_name": f"fixture-owner/{name}",
        "private": name == "private",
        "archived": False,
        "html_url": f"https://github.com/fixture-owner/{name}",
        "default_branch": "main",
        "description": f"Isolated {name} integration fixture",
        "owner": {"login": "fixture-owner"},
    }


def _issue(name: str) -> dict[str, Any]:
    return {
        "id": 700,
        "number": 7,
        "title": f"{name} fixture issue",
        "body": "## Proposed Work\n- Exercise the issue analysis path.\n\n## Acceptance Criteria\n- Preserve source links.\n",
        "state": "open",
        "created_at": "2020-01-01T00:00:00Z",
        "updated_at": "2020-01-02T00:00:00Z",
        "html_url": f"https://github.com/fixture-owner/{name}/issues/7",
        "comments": 1,
        "labels": [{"name": "fixture"}],
        "user": {"login": "fixture-contributor"},
    }


def _pull_request(name: str) -> dict[str, Any]:
    return {
        "id": 800,
        "number": 8,
        "title": f"{name} fixture pull request",
        "body": "Fixture pull request body.",
        "state": "open",
        "draft": False,
        "created_at": "2020-01-01T00:00:00Z",
        "updated_at": "2020-01-02T00:00:00Z",
        "html_url": f"https://github.com/fixture-owner/{name}/pull/8",
        "user": {"login": "fixture-contributor"},
        "head": {"ref": "feature/fixture", "sha": FAILED_SHA},
        "base": {"ref": "main", "sha": PREVIOUS_SHA},
        "pull_request": {"url": f"https://api.github.com/repos/fixture-owner/{name}/pulls/8"},
    }


def _workflow_run(name: str) -> dict[str, Any]:
    failed = name == "failure"
    run_id = 101 if failed else 100
    head_sha = FAILED_SHA if failed else PREVIOUS_SHA
    return {
        "id": run_id,
        "name": "Fixture CI",
        "workflow_id": 303,
        "head_branch": "main",
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": "failure" if failed else "success",
        "created_at": FIXTURE_TIME,
        "updated_at": FIXTURE_TIME,
        "html_url": f"https://github.com/fixture-owner/{name}/actions/runs/{run_id}",
    }


def _previous_success(name: str) -> dict[str, Any]:
    return {
        "id": 100,
        "name": "Fixture CI",
        "workflow_id": 303,
        "head_branch": "main",
        "head_sha": PREVIOUS_SHA,
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-12-08T00:00:00Z",
        "updated_at": "2026-12-08T00:10:00Z",
        "html_url": f"https://github.com/fixture-owner/{name}/actions/runs/100",
    }


def _jobs() -> dict[str, Any]:
    return {
        "total_count": 1,
        "jobs": [{
            "id": 202,
            "name": "build",
            "status": "completed",
            "conclusion": "failure",
            "html_url": "https://github.com/fixture-owner/failure/actions/runs/101/job/202",
            "steps": [
                {"name": "Checkout", "number": 1, "conclusion": "success"},
                {"name": "Run Tests", "number": 2, "conclusion": "failure"},
            ],
        }],
    }


def _compare() -> dict[str, Any]:
    return {
        "status": "ahead",
        "ahead_by": 1,
        "behind_by": 0,
        "total_commits": 1,
        "commits": [{
            "sha": FAILED_SHA,
            "html_url": f"https://github.com/fixture-owner/failure/commit/{FAILED_SHA}",
            "commit": {"message": "Change calculation behavior"},
        }],
        "files": [{
            "filename": "src/app.py",
            "status": "modified",
            "additions": 2,
            "deletions": 1,
            "changes": 3,
            "patch": "@@ -1,2 +1,3 @@\n def calculate(value):\n+    if value < 0:\n+        raise ValueError('fixture failure')\n     return value * 2",
        }],
    }


class FixtureState:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.accepted_mutations: list[dict[str, Any]] = []
        self.mutation_attempts: list[dict[str, Any]] = []
        self.allow_mutations = False
        self.artifact_zip: bytes | None = None
        self.lock = threading.Lock()

    def record(self, record: dict[str, Any]) -> None:
        with self.lock:
            self.requests.append(record)

    def repo_names(self) -> list[str]:
        return list(FIXTURE_REPOSITORIES)


class FixtureGitHubAPI:
    """A disposable loopback API with deterministic success/failure/partial/403 cases."""

    def __init__(self) -> None:
        self.state = FixtureState()
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format: str, *_args: Any) -> None:
                return

            def _record(self, method: str, path: str, body: bytes = b"") -> dict[str, Any]:
                parsed = urlsplit(self.path)
                record = {
                    "method": method,
                    "path": unquote(parsed.path),
                    "query": parse_qs(parsed.query),
                    "authorization": self.headers.get("Authorization"),
                    "body": body.decode("utf-8", errors="replace") if body else "",
                }
                state.record(record)
                return record

            def _send(self, status: int, payload: bytes, content_type: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def _json(self, status: int, payload: Any) -> None:
                self._send(status, _json_bytes(payload))

            def _authorized(self) -> bool:
                if self.headers.get("Authorization") in (f"Bearer {FIXTURE_TOKEN}", f"token {FIXTURE_TOKEN}"):
                    return True
                self._json(401, {"message": "Bad credentials"})
                return False

            def _repo(self, owner: str, name: str) -> dict[str, Any] | None:
                if owner != "fixture-owner" or name not in FIXTURE_REPOSITORIES:
                    return None
                return _repo_metadata(name)

            def do_GET(self) -> None:
                record = self._record("GET", self.path)
                if not self._authorized():
                    return
                path = record["path"]
                query = record["query"]
                parts = path.strip("/").split("/")

                if path == "/user":
                    self._json(200, {"login": "fixture-owner"})
                    return
                if path in ("/user/repos", "/users/fixture-owner/repos"):
                    self._json(200, [_repo_metadata(name) for name in FIXTURE_REPOSITORIES])
                    return
                if len(parts) < 3 or parts[0] != "repos":
                    self._json(404, {"message": "Not Found"})
                    return
                owner, name = parts[1], parts[2]
                repo = self._repo(owner, name)
                if repo is None:
                    self._json(404, {"message": "Not Found"})
                    return
                if len(parts) == 3:
                    self._json(200, repo)
                    return

                suffix = parts[3:]
                if suffix == ["issues"]:
                    self._json(200, [_issue(name), _pull_request(name)])
                    return
                if suffix == ["issues", "7"]:
                    self._json(200, _issue(name))
                    return
                if suffix == ["issues", "7", "comments"]:
                    page = int(query.get("page", ["1"])[0])
                    if name == "partial" and page == 2:
                        self._json(500, {"message": "fixture second comments page failed"})
                    elif name == "partial" and page == 1:
                        self._json(200, [
                            {
                                "id": index + 1,
                                "body": f"partial fixture comment {index + 1}",
                                "created_at": "2026-12-08T00:00:00Z",
                                "html_url": f"https://github.com/fixture-owner/partial/issues/7#issuecomment-{index + 1}",
                                "user": {"login": "fixture-contributor"},
                            }
                            for index in range(100)
                        ])
                    else:
                        self._json(200, [{
                            "id": 701, "body": "A deterministic fixture comment.",
                            "created_at": "2026-12-08T00:00:00Z",
                            "html_url": f"https://github.com/fixture-owner/{name}/issues/7#issuecomment-701",
                            "user": {"login": "fixture-contributor"},
                        }])
                    return
                if suffix == ["issues", "comments"]:
                    page = int(query.get("page", ["1"])[0])
                    if name == "partial" and page == 2:
                        self._json(500, {"message": "fixture issue-comment page failed"})
                    elif name == "partial" and page == 1:
                        self._json(200, [
                            {
                                "id": index + 1001,
                                "body": f"partial fixture watcher comment {index + 1}",
                                "created_at": "2026-12-08T00:00:00Z",
                                "updated_at": "2026-12-08T00:00:00Z",
                                "html_url": f"https://github.com/fixture-owner/partial/issues/7#issuecomment-{index + 1001}",
                                "user": {"login": "fixture-contributor"},
                            }
                            for index in range(100)
                        ])
                    else:
                        self._json(200, [])
                    return
                if suffix == ["pulls"]:
                    self._json(200, [_pull_request(name)])
                    return
                if suffix == ["pulls", "8"]:
                    self._json(200, _pull_request(name))
                    return
                if suffix == ["pulls", "8", "reviews"]:
                    self._json(200, [])
                    return
                if suffix == ["pulls", "8", "comments"]:
                    self._json(200, [])
                    return
                if suffix == ["pulls", "comments"]:
                    self._json(200, [])
                    return
                if suffix == ["actions", "runs"]:
                    if name == "denied":
                        self._json(403, {"message": "Resource not accessible by integration"})
                        return
                    run = _workflow_run(name)
                    self._json(200, {"total_count": 1, "workflow_runs": [run]})
                    return
                if suffix == ["actions", "runs", "101", "jobs"]:
                    self._json(200, _jobs())
                    return
                if suffix == ["actions", "jobs", "202", "logs"]:
                    self._send(200, _log_archive(), "application/zip")
                    return
                if suffix == ["actions", "workflows", "303", "runs"]:
                    self._json(200, {"total_count": 1, "workflow_runs": [_previous_success(name)]})
                    return
                if len(suffix) == 2 and suffix[0] == "compare":
                    self._json(200, _compare())
                    return
                if len(suffix) >= 2 and suffix[0] == "contents":
                    relative = "/".join(suffix[1:])
                    root = (FIXTURE_ROOT / name).resolve()
                    candidate = (root / relative).resolve()
                    if root not in candidate.parents or not candidate.is_file():
                        self._json(404, {"message": "Fixture file not found"})
                        return
                    content = candidate.read_bytes()
                    self._json(200, {
                        "type": "file",
                        "encoding": "base64",
                        "size": len(content),
                        "content": base64.b64encode(content).decode("ascii"),
                        "html_url": f"https://github.com/fixture-owner/{name}/blob/{FAILED_SHA}/{relative}",
                    })
                    return
                if len(suffix) == 3 and suffix[0] == "git" and suffix[1] == "trees":
                    root = FIXTURE_ROOT / name
                    tree = [
                        {"path": item.relative_to(root).as_posix(), "type": "blob"}
                        for item in root.rglob("*") if item.is_file()
                    ]
                    self._json(200, {"sha": suffix[2], "truncated": False, "tree": tree})
                    return
                if suffix == ["actions", "artifacts"]:
                    if name == "failure" and state.artifact_zip is not None:
                        self._json(200, {
                            "total_count": 1,
                            "artifacts": [{
                                "id": 55,
                                "name": "repository-activity-501",
                                "expired": False,
                                "created_at": "2026-12-10T00:00:00Z",
                                "workflow_run": {"id": 501},
                            }],
                        })
                    else:
                        self._json(200, {"total_count": 0, "artifacts": []})
                    return
                if suffix == ["actions", "artifacts", "55", "zip"]:
                    if name == "failure" and state.artifact_zip is not None:
                        self._send(200, state.artifact_zip, "application/zip")
                    else:
                        self._json(404, {"message": "Artifact not found"})
                    return
                self._json(404, {"message": "Fixture route not found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length else b""
                record = self._record("POST", self.path, body)
                attempt = dict(record)
                with state.lock:
                    state.mutation_attempts.append(attempt)
                if not self._authorized():
                    return
                parts = record["path"].strip("/").split("/")
                if (
                    state.allow_mutations
                    and len(parts) == 6
                    and parts[:3] == ["repos", "fixture-owner", "success"]
                    and parts[3] == "issues"
                    and parts[4] == "7"
                    and parts[5] == "comments"
                ):
                    try:
                        payload = json.loads(body.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        self._json(400, {"message": "Invalid JSON"})
                        return
                    mutation = {"repository": "fixture-owner/success", "issue_number": 7, "payload": payload}
                    with state.lock:
                        state.accepted_mutations.append(mutation)
                    self._json(201, {
                        "id": 900,
                        "body": payload.get("body"),
                        "html_url": "https://github.com/fixture-owner/success/issues/7#issuecomment-900",
                    })
                    return
                self._json(403, {"message": "Mutation target is not explicitly authorized"})

            def do_PUT(self) -> None:
                self._record("PUT", self.path)
                self._json(405, {"message": "Mutations are not enabled in this fixture"})

            def do_PATCH(self) -> None:
                self._record("PATCH", self.path)
                self._json(405, {"message": "Mutations are not enabled in this fixture"})

            def do_DELETE(self) -> None:
                self._record("DELETE", self.path)
                self._json(405, {"message": "Mutations are not enabled in this fixture"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.api_root = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def install_watcher_artifact(self, events: list[dict[str, Any]], scan_status: str = "complete") -> None:
        report = {
            "schema_version": "1.2",
            "scan_status": scan_status,
            "events": events,
        }
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("watch-report.json", json.dumps(report))
        self.state.artifact_zip = buffer.getvalue()
