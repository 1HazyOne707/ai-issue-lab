"""INTEGRATION_STATUS: OPT_IN_TRACER_TREE_RUNTIME_EVIDENCE.

Parse bounded Tracer Tree JSONL artifacts into provenance-checked, test-scoped
runtime observations. This module does not execute repository code.
"""
from __future__ import annotations

import io
import json
import ntpath
import posixpath
import stat
import zipfile
from typing import Any


RUNTIME_SCHEMA_VERSION = "1.0"
MAX_RUNTIME_ARCHIVE_BYTES = 25 * 1024 * 1024
MAX_RUNTIME_LOG_BYTES = 2 * 1024 * 1024
MAX_RUNTIME_TOTAL_EXTRACTED_BYTES = 12 * 1024 * 1024
MAX_RUNTIME_ARCHIVE_ENTRIES = 500
MAX_RUNTIME_EVENTS = 100_000
MAX_RUNTIME_LINE_BYTES = 64 * 1024
MAX_RUNTIME_CALLS_PER_TEST = 5_000
ARTIFACT_NAME_PREFIX = "tracer-tree-runtime-"


def _safe_relative_source_path(value: Any, workspace: Any) -> str | None:
    if not isinstance(value, str) or not isinstance(workspace, str):
        return None
    if value.startswith("/") and workspace.startswith("/"):
        source = posixpath.normpath(value)
        root = posixpath.normpath(workspace)
        try:
            if posixpath.commonpath((source, root)) != root:
                return None
            relative = posixpath.relpath(source, root)
        except ValueError:
            return None
    else:
        source = ntpath.normpath(value)
        root = ntpath.normpath(workspace)
        try:
            if ntpath.normcase(ntpath.commonpath((source, root))) != ntpath.normcase(root):
                return None
            relative = ntpath.relpath(source, root)
        except ValueError:
            return None
        relative = relative.replace(chr(92), "/")
    if relative in {"", ".", ".."} or relative.startswith("../"):
        return None
    if not relative.endswith(".py") or chr(92) in relative:
        return None
    return relative


def _context_matches(
    context: dict[str, Any],
    *,
    expected_repository: str,
    expected_commit_sha: str,
    expected_run_id: int,
    expected_run_attempt: int | None,
) -> bool:
    required = ("repository", "commit_sha", "head_sha", "tested_commit_sha", "run_id", "workspace")
    if any(not isinstance(context.get(key), (str, int)) or not str(context[key]) for key in required):
        return False
    if str(context["repository"]).casefold() != expected_repository.casefold():
        return False
    if str(context["commit_sha"]).casefold() != expected_commit_sha.casefold():
        return False
    if str(context["head_sha"]).casefold() != expected_commit_sha.casefold():
        return False
    tested_sha = str(context["tested_commit_sha"])
    if len(tested_sha) not in (40, 64) or any(char not in "0123456789abcdefABCDEF" for char in tested_sha):
        return False
    event_name = context.get("event")
    if event_name not in {"pull_request", "pull_request_target"} and tested_sha.casefold() != expected_commit_sha.casefold():
        return False
    if str(context["run_id"]) != str(expected_run_id):
        return False
    if expected_run_attempt is not None and str(context.get("run_attempt")) != str(expected_run_attempt):
        return False
    workspace = context.get("workspace")
    return isinstance(workspace, str) and (posixpath.isabs(workspace) or ntpath.isabs(workspace))


def parse_runtime_trace_archives(
    archives: list[bytes],
    *,
    expected_repository: str,
    expected_commit_sha: str,
    expected_run_id: int,
    expected_run_attempt: int | None,
    failed_test_ids: set[str],
) -> dict[str, Any]:
    """Parse only test-scoped runtime events whose CI provenance matches the incident."""
    result: dict[str, Any] = {
        "status": "not_provided",
        "schema_version": RUNTIME_SCHEMA_VERSION,
        "repository": expected_repository,
        "commit_sha": expected_commit_sha,
        "run_id": expected_run_id,
        "run_attempt": expected_run_attempt,
        "artifact_count": len(archives),
        "log_count": 0,
        "event_count": 0,
        "failed_tests": [],
        "limitations": [
            "Function-call observations only; not statement or branch coverage.",
            "Execution correlation does not prove that an observed call caused the failure.",
            "Long-lived background threads may be associated with the active pytest context rather than the originating test task.",
        ],
    }
    if not failed_test_ids:
        result["status"] = "no_failed_test_ids"
        return result
    if not archives:
        return result

    extracted_total = 0
    entry_count = 0
    event_count = 0
    log_count = 0
    parse_incomplete = False
    provenance_mismatch = False
    missing_context = False
    collected: dict[str, dict[str, Any]] = {}
    tested_commit_shas: set[str] = set()

    for archive in archives:
        if not isinstance(archive, bytes) or len(archive) > MAX_RUNTIME_ARCHIVE_BYTES:
            parse_incomplete = True
            continue
        if not zipfile.is_zipfile(io.BytesIO(archive)):
            parse_incomplete = True
            continue
        try:
            with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
                entries = [item for item in bundle.infolist() if not item.is_dir()]
                entry_count += len(entries)
                if entry_count > MAX_RUNTIME_ARCHIVE_ENTRIES:
                    parse_incomplete = True
                    break
                for info in entries:
                    if not info.filename.endswith(".jsonl"):
                        continue
                    if info.filename.startswith("/") or ".." in info.filename.split("/"):
                        parse_incomplete = True
                        continue
                    mode = info.external_attr >> 16
                    if stat.S_ISLNK(mode):
                        parse_incomplete = True
                        continue
                    if info.file_size > MAX_RUNTIME_LOG_BYTES:
                        parse_incomplete = True
                        continue
                    remaining = MAX_RUNTIME_TOTAL_EXTRACTED_BYTES - extracted_total
                    if remaining <= 0 or info.file_size > remaining:
                        parse_incomplete = True
                        continue
                    with bundle.open(info) as stream:
                        raw = stream.read(min(MAX_RUNTIME_LOG_BYTES, remaining) + 1)
                    extracted_total += len(raw)
                    if len(raw) > MAX_RUNTIME_LOG_BYTES or len(raw) > remaining:
                        parse_incomplete = True
                        continue

                    events: list[dict[str, Any]] = []
                    for line in raw.splitlines():
                        if not line:
                            continue
                        if len(line) > MAX_RUNTIME_LINE_BYTES:
                            parse_incomplete = True
                            continue
                        try:
                            event = json.loads(line.decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            parse_incomplete = True
                            continue
                        if not isinstance(event, dict):
                            parse_incomplete = True
                            continue
                        if event.get("schema_version") != RUNTIME_SCHEMA_VERSION:
                            parse_incomplete = True
                            continue
                        events.append(event)
                        event_count += 1
                        if event_count > MAX_RUNTIME_EVENTS:
                            parse_incomplete = True
                            break
                    if event_count > MAX_RUNTIME_EVENTS:
                        break
                    contexts = [
                        event.get("payload") for event in events
                        if event.get("type") == "ci_run_context"
                        and isinstance(event.get("payload"), dict)
                    ]
                    if not contexts:
                        missing_context = True
                        continue
                    if any(not _context_matches(
                        context,
                        expected_repository=expected_repository,
                        expected_commit_sha=expected_commit_sha,
                        expected_run_id=expected_run_id,
                        expected_run_attempt=expected_run_attempt,
                    ) for context in contexts):
                        provenance_mismatch = True
                        continue
                    context = contexts[0]
                    workspace = context["workspace"]
                    tested_sha = str(context["tested_commit_sha"])
                    tested_commit_shas.add(tested_sha)
                    log_count += 1

                    starts = {
                        event.get("payload", {}).get("test_id")
                        for event in events
                        if event.get("type") == "pytest_test_start"
                        and isinstance(event.get("payload"), dict)
                    }
                    ends: dict[str, str] = {}
                    for event in events:
                        payload = event.get("payload")
                        if event.get("type") != "pytest_test_end" or not isinstance(payload, dict):
                            continue
                        test_id = payload.get("test_id")
                        outcome = payload.get("outcome")
                        if isinstance(test_id, str) and isinstance(outcome, str):
                            ends[test_id] = outcome

                    for test_id in failed_test_ids:
                        if test_id not in starts or ends.get(test_id) != "failed":
                            continue
                        record = collected.setdefault(test_id, {
                            "test_id": test_id,
                            "outcome": "failed",
                            "tested_commit_sha": tested_sha,
                            "base_sha": context.get("base_sha"),
                            "calls": [],
                            "jobs": set(),
                        })
                        if record["tested_commit_sha"] != tested_sha:
                            provenance_mismatch = True
                            continue
                        job = context.get("job")
                        if isinstance(job, str) and job:
                            record["jobs"].add(job)
                        for event in events:
                            payload = event.get("payload")
                            if event.get("type") != "call" or not isinstance(payload, dict):
                                continue
                            if payload.get("test_id") != test_id:
                                continue
                            relative_path = _safe_relative_source_path(payload.get("file"), workspace)
                            line_number = payload.get("line")
                            function = payload.get("function")
                            if (relative_path is None or not isinstance(line_number, int)
                                    or isinstance(line_number, bool) or line_number < 1
                                    or not isinstance(function, str) or not function or len(function) > 512):
                                continue
                            calls = record["calls"]
                            if len(calls) >= MAX_RUNTIME_CALLS_PER_TEST:
                                parse_incomplete = True
                                break
                            calls.append({
                                "file": relative_path,
                                "line": line_number,
                                "function": function,
                                "call_id": payload.get("call_id") if isinstance(payload.get("call_id"), int) else None,
                                "parent_call_id": payload.get("parent_call_id") if isinstance(payload.get("parent_call_id"), int) else None,
                                "depth": payload.get("depth") if isinstance(payload.get("depth"), int) else None,
                                "thread_id": payload.get("thread_id") if isinstance(payload.get("thread_id"), int) else None,
                            })
        except (OSError, zipfile.BadZipFile, RuntimeError):
            parse_incomplete = True

    result["log_count"] = log_count
    result["event_count"] = min(event_count, MAX_RUNTIME_EVENTS)
    result["tested_commit_shas"] = sorted(tested_commit_shas)
    if provenance_mismatch:
        result["status"] = "provenance_mismatch"
        return result
    if missing_context and log_count == 0:
        result["status"] = "missing_run_context"
        return result
    if missing_context:
        result["status"] = "partial"
        return result
    if parse_incomplete:
        result["status"] = "partial"
        return result
    if not collected:
        result["status"] = "no_matching_failed_test_events"
        return result

    failed_tests = []
    for test_id, record in sorted(collected.items()):
        calls = record["calls"]
        if not calls:
            continue
        failed_tests.append({
            "test_id": test_id,
            "outcome": "failed",
            "tested_commit_sha": record["tested_commit_sha"],
            "base_sha": record["base_sha"],
            "call_count": len(calls),
            "calls": calls,
            "jobs": sorted(record["jobs"]),
        })
    result["failed_tests"] = failed_tests
    result["status"] = "verified" if failed_tests else "verified_no_call_events"
    return result
