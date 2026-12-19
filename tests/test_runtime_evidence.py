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


def _event(event_type, payload, schema="1.1"):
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


def _proof(artifact_id=88, job_id=77):
    return {"artifact_id": artifact_id, "job_id": job_id,
            "tested_commit_sha": TESTED_COMMIT, "failed_test_ids": {FAILED_NODEID}}


def _parse(archive, *, event="pull_request", proof=None):
    return parse_runtime_trace_archives(
        [archive],
        expected_repository=REPOSITORY,
        expected_commit_sha=COMMIT,
        expected_run_id=RUN_ID,
        expected_run_attempt=RUN_ATTEMPT,
        failed_test_ids={FAILED_NODEID},
        expected_event=event, archive_provenance=[proof or _proof()],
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
            "trace_id": "88:0", "artifact_id": 88, "job_id": 77,
            "call_ref": "88:0:8", "parent_call_ref": "88:0:3",
            "depth": 2,
            "thread_id": 99,
        }],
        "jobs": ["tests"], "job_ids": [77],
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
        "run_attempt": RUN_ATTEMPT, "event": "pull_request",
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
            REPOSITORY, "token", run, {FAILED_NODEID}, artifact_provenance={88: _proof()},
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




def test_rejects_different_pr_tested_sha_even_with_valid_head_run_and_nodeid():
    events = _valid_events()
    events[0]["payload"]["tested_commit_sha"] = "d" * 40
    result = _parse(_archive(events))
    assert result["status"] == "provenance_mismatch"
    assert result["failed_tests"] == []


def test_rejects_unverified_checkout_and_wrong_job_test():
    archive = _archive(_valid_events())
    result = parse_runtime_trace_archives(
        [archive], expected_repository=REPOSITORY, expected_commit_sha=COMMIT,
        expected_run_id=RUN_ID, expected_run_attempt=RUN_ATTEMPT,
        failed_test_ids={FAILED_NODEID}, expected_event="pull_request", archive_provenance=[],
    )
    assert result["status"] == "unverified_checkout"
    result = _parse(archive, proof={**_proof(), "failed_test_ids": {"tests/test_other.py::test_other"}})
    assert result["status"] == "no_matching_failed_test_events"


def test_malformed_test_start_is_partial_and_never_raises():
    events = _valid_events()
    events.insert(2, _event("pytest_test_start", {"test_id": []}))
    result = _parse(_archive(events))
    assert result["status"] == "partial"
    assert result["failed_tests"] == []


def test_call_identity_is_namespaced_and_instrumentation_is_excluded():
    events = _valid_events()
    events.insert(-1, _event("call", {
        "test_id": FAILED_NODEID, "file": WORKSPACE + "/.tracer-tree/tracer_pytest_plugin.py",
        "line": 15, "function": "tracer_pytest_plugin.pytest_hook", "call_id": 10,
    }))
    archive = _archive(events)
    result = parse_runtime_trace_archives(
        [archive, archive], expected_repository=REPOSITORY, expected_commit_sha=COMMIT,
        expected_run_id=RUN_ID, expected_run_attempt=RUN_ATTEMPT,
        failed_test_ids={FAILED_NODEID}, expected_event="pull_request",
        archive_provenance=[_proof(), _proof(89, 78)],
    )
    assert result["status"] == "verified"
    calls = result["failed_tests"][0]["calls"]
    assert [call["call_id"] for call in calls] == [8, 8]
    assert len({call["call_ref"] for call in calls}) == 2
    assert calls[0]["parent_call_ref"] != calls[1]["parent_call_ref"]
    assert result["excluded_instrumentation_calls"] == 2
    assert all(call["file"] == "src/engine.py" for call in calls)


def test_ignores_calls_outside_observed_test_execution():
    events = _valid_events()
    events.append(_event("call", {
        "test_id": FAILED_NODEID, "file": WORKSPACE + "/src/late.py",
        "line": 15, "function": "late.work", "call_id": 100,
    }))
    result = _parse(_archive(events))
    assert result["status"] == "verified"
    assert result["failed_tests"][0]["call_count"] == 1


def test_watcher_matches_artifact_upload_to_failed_job_checkout_and_nodeid():
    log = "\n".join([
        "Syncing repository: " + REPOSITORY,
        "[command]/usr/bin/git log -1 --format=%H",
        TESTED_COMMIT,
        "FAILED " + FAILED_NODEID + " - AssertionError",
        "Syncing repository: 1HazyOne707/tracer-tree",
        "[command]/usr/bin/git log -1 --format=%H",
        "d" * 40,
        "Artifact tracer-tree-runtime-12345-tests.zip successfully finalized. Artifact ID 88",
    ]).encode()
    proofs = watch_repositories._artifact_provenance_from_job_log(log, REPOSITORY, {"id": 77, "name": "tests"})
    assert proofs == {88: _proof()}
    log += ("\nSyncing repository: " + REPOSITORY + "\n[command]/usr/bin/git log -1 --format=%H\n"
            + "e" * 40).encode()
    assert watch_repositories._artifact_provenance_from_job_log(log, REPOSITORY, {"id": 77}) == {}


def test_watcher_does_not_accept_artifact_without_independent_job_checkout():
    run = {"id": RUN_ID, "head_sha": COMMIT, "run_attempt": RUN_ATTEMPT, "event": "pull_request"}
    payload = {"artifacts": [{"id": 88, "name": "tracer-tree-runtime-12345-tests", "expired": False}]}
    with patch.object(watch_repositories, "request_json", return_value=payload), patch.object(
        watch_repositories, "request_bytes",
    ) as download:
        result = watch_repositories.fetch_tracer_tree_runtime_evidence(REPOSITORY, "token", run, {FAILED_NODEID})
    assert result["status"] == "unverified_checkout"
    download.assert_not_called()
