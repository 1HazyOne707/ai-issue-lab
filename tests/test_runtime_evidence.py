"""INTEGRATION_STATUS: runtime artifact parser and fetch-boundary tests."""

import io
import json
import zipfile
from unittest.mock import patch

from scripts import watch_repositories
from scripts.runtime_evidence import parse_runtime_trace_archives


REPOSITORY = "acme/project"
COMMIT = "a" * 40
RUN_ID = 12345
RUN_ATTEMPT = 2
TESTED_COMMIT = "b" * 40
BASE_COMMIT = "c" * 40
WORKSPACE = "/home/runner/work/project/project"
FAILED_NODEID = "tests/test_engine.py::test_failure"


def _archive(events):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("tracer_logs/worker_123.jsonl", "\n".join(
            json.dumps(event) for event in events
        ) + "\n")
    return buffer.getvalue()


def _event(event_type, payload, schema="1.0"):
    return {
        "schema_version": schema,
        "type": event_type,
        "ts": 1.0,
        "project": "project",
        "thread": "MainThread",
        "payload": payload,
    }


def _valid_events():
    return [
        _event("ci_run_context", {
            "repository": REPOSITORY,
            "commit_sha": COMMIT,
            "head_sha": COMMIT,
            "tested_commit_sha": TESTED_COMMIT,
            "base_sha": BASE_COMMIT,
            "event": "pull_request",
            "run_id": str(RUN_ID),
            "run_attempt": str(RUN_ATTEMPT),
            "workflow": "CI",
            "job": "tests",
            "workspace": WORKSPACE,
        }),
        _event("pytest_test_start", {"test_id": FAILED_NODEID}),
        _event("call", {
            "test_id": FAILED_NODEID,
            "file": WORKSPACE + "/src/engine.py",
            "line": 42,
            "function": "src.engine.process",
            "call_id": 8,
            "parent_call_id": 3,
            "depth": 2,
            "thread_id": 99,
            "args_preview": "must not be retained",
        }),
        _event("call", {
            "test_id": FAILED_NODEID,
            "file": "/tmp/outside.py",
            "line": 7,
            "function": "outside.call",
            "call_id": 9,
        }),
        _event("pytest_test_end", {
            "test_id": FAILED_NODEID,
            "outcome": "failed",
            "reports": [{"phase": "call", "outcome": "failed"}],
        }),
    ]


def _parse(archive):
    return parse_runtime_trace_archives(
        [archive],
        expected_repository=REPOSITORY,
        expected_commit_sha=COMMIT,
        expected_run_id=RUN_ID,
        expected_run_attempt=RUN_ATTEMPT,
        failed_test_ids={FAILED_NODEID},
    )


def test_accepts_matching_ci_provenance_and_only_safe_failed_test_calls():
    result = _parse(_archive(_valid_events()))

    assert result["status"] == "verified"
    assert result["repository"] == REPOSITORY
    assert result["commit_sha"] == COMMIT
    assert result["run_id"] == RUN_ID
    assert result["failed_tests"] == [{
        "test_id": FAILED_NODEID,
        "outcome": "failed",
        "tested_commit_sha": TESTED_COMMIT,
        "base_sha": BASE_COMMIT,
        "call_count": 1,
        "calls": [{
            "file": "src/engine.py",
            "line": 42,
            "function": "src.engine.process",
            "call_id": 8,
            "parent_call_id": 3,
            "depth": 2,
            "thread_id": 99,
        }],
        "jobs": ["tests"],
    }]
    assert WORKSPACE not in json.dumps(result)
    assert "args_preview" not in json.dumps(result)


def test_normalizes_windows_workspace_source_paths():
    events = _valid_events()
    workspace = "C:" + chr(92) + "a" + chr(92) + "project" + chr(92) + "project"
    events[0]["payload"]["workspace"] = workspace
    events[2]["payload"]["file"] = workspace + chr(92) + "src" + chr(92) + "engine.py"

    result = _parse(_archive(events))

    assert result["status"] == "verified"
    assert result["failed_tests"][0]["calls"][0]["file"] == "src/engine.py"


def test_rejects_artifact_with_wrong_commit_provenance():
    events = _valid_events()
    events[0]["payload"]["commit_sha"] = "b" * 40

    result = _parse(_archive(events))

    assert result["status"] == "provenance_mismatch"
    assert result["failed_tests"] == []


def test_rejects_non_pull_request_artifact_when_tested_commit_differs_from_run_head():
    events = _valid_events()
    events[0]["payload"]["event"] = "push"

    result = _parse(_archive(events))

    assert result["status"] == "provenance_mismatch"
    assert result["failed_tests"] == []


def test_rejects_wrong_run_attempt():
    events = _valid_events()
    events[0]["payload"]["run_attempt"] = str(RUN_ATTEMPT + 1)

    result = _parse(_archive(events))

    assert result["status"] == "provenance_mismatch"
    assert result["failed_tests"] == []


def test_does_not_accept_trace_without_ci_run_context():
    events = [event for event in _valid_events() if event["type"] != "ci_run_context"]

    result = _parse(_archive(events))

    assert result["status"] == "missing_run_context"
    assert result["failed_tests"] == []


def test_does_not_accept_unknown_event_schema():
    events = _valid_events()
    events[2]["schema_version"] = "2.0"

    result = _parse(_archive(events))

    assert result["status"] == "partial"
    assert result["failed_tests"] == []


def test_requires_failed_test_outcome_not_only_a_call():
    events = _valid_events()
    events[-1]["payload"]["outcome"] = "passed"

    result = _parse(_archive(events))

    assert result["status"] == "no_matching_failed_test_events"
    assert result["failed_tests"] == []

def test_watcher_fetches_only_run_scoped_tracer_tree_artifacts():
    run = {
        "id": RUN_ID,
        "head_sha": COMMIT,
        "run_attempt": RUN_ATTEMPT,
    }
    artifact_payload = {
        "artifacts": [{
            "id": 88,
            "name": "tracer-tree-runtime-12345-tests-0",
            "expired": False,
            "size_in_bytes": 2048,
            "workflow_run": {"id": RUN_ID},
        }, {
            "id": 89,
            "name": "unrelated-artifact",
            "expired": False,
            "size_in_bytes": 1024,
            "workflow_run": {"id": RUN_ID},
        }],
    }
    with patch.object(
        watch_repositories, "request_json", return_value=artifact_payload,
    ) as list_artifacts, patch.object(
        watch_repositories, "request_bytes", return_value=_archive(_valid_events()),
    ) as download:
        result = watch_repositories.fetch_tracer_tree_runtime_evidence(
            REPOSITORY, "token", run, {FAILED_NODEID},
        )

    assert result["status"] == "verified"
    assert result["failed_tests"][0]["test_id"] == FAILED_NODEID
    assert list_artifacts.call_args.args[0] == (
        f"/repos/{REPOSITORY}/actions/runs/{RUN_ID}/artifacts"
    )
    assert download.call_count == 1
    assert download.call_args.args[0] == (
        f"/repos/{REPOSITORY}/actions/artifacts/88/zip"
    )


def test_watcher_does_not_download_artifacts_from_another_run():
    run = {"id": RUN_ID, "head_sha": COMMIT, "run_attempt": RUN_ATTEMPT}
    payload = {"artifacts": [{
        "id": 90,
        "name": "tracer-tree-runtime-previous",
        "expired": False,
        "workflow_run": {"id": RUN_ID + 1},
    }]}
    with patch.object(watch_repositories, "request_json", return_value=payload), patch.object(
        watch_repositories, "request_bytes",
    ) as download:
        result = watch_repositories.fetch_tracer_tree_runtime_evidence(
            REPOSITORY, "token", run, {FAILED_NODEID},
        )

    assert result["status"] == "not_provided"
    download.assert_not_called()

