"""Read-only selection of experimental replay inputs from Actions evidence."""
from __future__ import annotations

from datetime import datetime
from pathlib import PurePosixPath, Path
import argparse
import base64
import hashlib
import json
import os
import re
from urllib.parse import quote

_SHA = re.compile(r"[0-9a-f]{40}")
_HEADER = re.compile(r"^(?:FAIL|ERROR): (\w+) \(([\w.]+)\)$")
_EXCEPTION = re.compile(r"^(?:[\w.]+\.)?([\w]+(?:Error|Exception)): (.+)$")
_STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT[\d:.]+Z)\s+(.*)$")
_MISSING_MODULE = re.compile(r"No module named ['\"]?([A-Za-z_]\w*(?:\.\w+)*)")
_INSTALL = re.compile(r"^\+\s*run:\s*python(?:3)? -m pip install -r ([\w./-]+)\s*$")
_MAX_CONTEXT_FILES = 200
_MAX_CONTEXT_BYTES = 10 * 1024 * 1024

def _time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))

def _lines(raw):
    if len(raw) > 2 * 1024 * 1024:
        return []
    return [re.sub(r"^\d{4}-\d\d-\d\dT[\d:.]+Z\s*", "",
                   re.sub(r"\x1b\[[0-9;]*m", "", x)).strip()
            for x in raw.decode("utf-8-sig", errors="replace").splitlines()]

def checkout_sha(raw, repository):
    """Require a unique target checkout logged by actions/checkout."""
    lines = _lines(raw)
    active = False
    found = set()
    for i, line in enumerate(lines):
        if line.startswith("Syncing repository: "):
            active = line.removeprefix("Syncing repository: ").casefold() == repository.casefold()
        elif active and re.fullmatch(r"\[command\].*git(?:\.exe)? log -1 --format=%H", line):
            if i + 1 < len(lines) and _SHA.fullmatch(lines[i + 1]):
                found.add(lines[i + 1])
            active = False
    return next(iter(found)) if len(found) == 1 else None

def failure_signatures(raw):
    """Associate an exception with its exact unittest failure header."""
    result = {}
    current = None
    for line in _lines(raw):
        header = _HEADER.fullmatch(line)
        if header:
            method, qualified = header.groups()
            if qualified.split(".")[-1] == method:
                current = ".".join(qualified.split(".")[-3:])
                result.setdefault(current, set())
            else:
                current = None
        elif current:
            match = _EXCEPTION.fullmatch(line)
            if match:
                result[current].add(match.group(1) + ": " + match.group(2))
            elif re.match(r"^Ran \d+ tests?\b", line):
                current = None
    return {key: next(iter(values)) for key, values in result.items() if len(values) == 1}

def _safe_path(path):
    return _safe_context_path(path) and path.endswith(".py")

def _safe_context_path(path):
    if not isinstance(path, str) or not path or "\\" in path or "\0" in path:
        return False
    p = PurePosixPath(path)
    return path == str(p) and not p.is_absolute() and not {"..", ".git"} & set(p.parts) and path != "."

def _failure_clock(raw, signature):
    # Use only a unique timestamp of the recorded exception; never invent a clock.
    matches = set()
    for line in raw.decode("utf-8-sig", errors="replace").splitlines():
        stamped = _STAMP.fullmatch(re.sub(r"\x1b\[[0-9;]*m", "", line))
        if stamped and stamped.group(2).strip() == signature:
            matches.add(stamped.group(1))
    return next(iter(matches)) if len(matches) == 1 else None

def _unchanged_context(root, failed_tree, repaired_tree, changed, token, request_json):
    """Bounded complete regular-file context for a test-only intervention."""
    snapshots = []
    for sha in (failed_tree, repaired_tree):
        payload = request_json(f"{root}/git/trees/{sha}", token, {"recursive": "1"})
        entries = payload.get("tree")
        if payload.get("truncated") or not isinstance(entries, list):
            return None
        records = {}
        for item in entries:
            if item.get("type") == "tree":
                continue
            path = item.get("path")
            if (item.get("type") != "blob" or item.get("mode") not in {"100644", "100755"}
                    or not _safe_context_path(path) or path in records
                    or not isinstance(item.get("size"), int) or not 0 <= item["size"] <= 512 * 1024
                    or not isinstance(item.get("sha"), str) or not _SHA.fullmatch(item["sha"])):
                return None
            records[path] = (item["sha"], item["size"])
        if len(records) > _MAX_CONTEXT_FILES or sum(x[1] for x in records.values()) > _MAX_CONTEXT_BYTES:
            return None
        snapshots.append(records)
    old, new = snapshots
    if set(old) != set(new) or not changed <= set(old):
        return None
    if {p for p in old if old[p] != new[p]} != changed:
        return None
    return sorted(set(old) - changed)

def _dependency_diagnosis(run, cases, files, success_raw, redact):
    """Corroborate a missing import with a changed install step and actual green log.

    This is evidence-linked diagnosis, not an isolated causal replay or permission
    to execute any workflow command.
    """
    if any(not isinstance(f.get("filename"), str) or not _safe_context_path(f["filename"])
           or f.get("status") not in {"added", "modified"} for f in files):
        return None
    if any(_safe_path(f["filename"]) for f in files):
        return None
    workflow = run.get("path")
    if not isinstance(workflow, str) or not workflow.startswith(".github/workflows/"):
        return None
    workflow_changes = [f for f in files if f["filename"] == workflow and f.get("status") == "modified"]
    if len(workflow_changes) != 1:
        return None
    added = (workflow_changes[0].get("patch") or "").splitlines()
    installs = [m.group(1) for line in added if (m := _INSTALL.fullmatch(line))]
    confirmed = []
    success_lines = _lines(success_raw)
    for case in cases:
        missing = set(_MISSING_MODULE.findall(case["expected_signature"]))
        if len(missing) != 1:
            return None
        module = next(iter(missing))
        # Import and distribution names are not generally interchangeable:
        # accept only an exact simple-name match in a requirements addition.
        if "." in module:
            return None
        matches = []
        for requirements in installs:
            if not _safe_context_path(requirements) or not requirements.endswith(".txt"):
                continue
            for f in files:
                if f["filename"] != requirements:
                    continue
                requirement_lines = [line[1:].strip() for line in (f.get("patch") or "").splitlines()
                                     if line.startswith("+") and not line.startswith("+++")]
                if not any(re.fullmatch(re.escape(module) + r"(?:[<>=!~].*)?", line, re.I)
                           for line in requirement_lines):
                    continue
                command = f"python -m pip install -r {requirements}"
                if not any(line == command or line == f"python3 -m pip install -r {requirements}"
                           for line in success_lines):
                    continue
                installed = [line for line in success_lines if line.startswith("Successfully installed ")
                             and re.search(r"(?:^|\s)" + re.escape(module) + r"-\d[^\s]*", line, re.I)]
                if len(installed) != 1 or redact(installed[0]) != installed[0]:
                    continue
                matches.append({"module": module, "workflow_file": workflow, "requirements_file": requirements,
                                "observed_install_command": command, "successful_install": installed[0]})
        if len(matches) != 1:
            return None
        confirmed.append({**case, **matches[0], "diagnosis": "missing_dependency_installation_supported"})
    return confirmed

def _is_test(path):
    p = PurePosixPath(path)
    return any(x in {"test", "tests"} for x in p.parts) or p.name.startswith("test_") or p.name.endswith("_test.py")

def collect_failed_investigation(repository, token, run, incident, request_json, request_bytes, redact):
    """Collect failed-run-only evidence; never inspect a later successful commit."""
    result = {"schema_version": "1.0", "repository": repository, "failed_run_id": run.get("id"),
              "status": "unavailable", "execution": "not_executed"}
    def stop(reason):
        return {**result, "status": reason}, None, None
    failed = run.get("head_sha")
    if (run.get("conclusion") != "failure" or not isinstance(failed, str) or not _SHA.fullmatch(failed)
            or not run.get("workflow_id") or not run.get("head_branch") or not run.get("created_at")
            or run.get("event") not in {"pull_request", "push"}
            or (run.get("head_repository") or {}).get("full_name", "").casefold() != repository.casefold()):
        return stop("unsupported_run")
    records = (incident.get("test_candidates") or {}).get("failed_tests", [])
    jobs = incident.get("failed_jobs", [])
    if (not records or len(jobs) != 1 or not all(r.get("framework") == "unittest"
            and r.get("status") == "verified_in_failed_commit_source" for r in records)):
        return stop("unsupported_or_unverified_failed_tests")
    job = jobs[0]
    root = f"/repos/{repository}"
    raw = request_bytes(f"{root}/actions/jobs/{job['job_id']}/logs", token)
    actual_failed = checkout_sha(raw, repository)
    signatures = failure_signatures(raw)
    cases = []
    for record in records:
        path = record["test_file"]
        test_id = PurePosixPath(path).stem + "." + record["test_id"].replace("::", ".")
        signature = signatures.get(test_id)
        if not _safe_path(path) or not signature or "***" in signature or redact(signature) != signature:
            return stop("missing_exact_failure_signature")
        cases.append({"test_file": path, "test_id": test_id, "expected_signature": signature})
    def tree(sha):
        if not sha or not _SHA.fullmatch(sha):
            return None
        payload = request_json(f"{root}/git/commits/{sha}", token)
        return (payload.get("tree") or {}).get("sha")
    failed_tree = tree(failed)
    if not actual_failed or not failed_tree or tree(actual_failed) != failed_tree:
        return stop("failed_checkout_tree_not_verified")
    return {**result, "status": "ready_for_native_investigation",
            "failed_head_sha": failed, "failed_tested_sha": actual_failed,
            "failed_tree_sha": failed_tree, "failed_job_id": job["job_id"],
            "failed_run_attempt": run.get("run_attempt"), "cases": cases}, raw, job


def select_replay(repository, token, run, incident, request_json, fetch_jobs, request_bytes, redact,
                  *, failure_context=None):
    """Produce a differential replay plan, reusing the failed-only evidence."""
    if failure_context is None:
        failure_context = collect_failed_investigation(
            repository, token, run, incident, request_json, request_bytes, redact)
    failed_plan, raw, job = failure_context
    result = {"schema_version": "1.0", "repository": repository, "failed_run_id": run.get("id"),
              "status": "unavailable", "execution": "not_executed"}
    def stop(reason):
        return {**result, "status": reason}
    if failed_plan["status"] != "ready_for_native_investigation":
        return stop(failed_plan["status"])
    failed = failed_plan["failed_head_sha"]
    actual_failed = failed_plan["failed_tested_sha"]
    failed_tree = failed_plan["failed_tree_sha"]
    cases = [dict(case) for case in failed_plan["cases"]]
    root = f"/repos/{repository}"
    def tree(sha):
        if not sha or not _SHA.fullmatch(sha):
            return None
        payload = request_json(f"{root}/git/commits/{sha}", token)
        return (payload.get("tree") or {}).get("sha")
    query = {"branch": run["head_branch"], "event": run["event"], "status": "success",
             "created": ">" + run["created_at"], "per_page": 100}
    payload = request_json(f"{root}/actions/workflows/{run['workflow_id']}/runs", token, query)
    runs = payload.get("workflow_runs", [])
    if not isinstance(runs, list) or payload.get("total_count", 0) > len(runs):
        return stop("success_history_incomplete")
    candidates = sorted((r for r in runs if r.get("conclusion") == "success"
        and r.get("head_branch") == run["head_branch"] and r.get("event") == run["event"]
        and r.get("workflow_id") == run["workflow_id"] and r.get("created_at")
        and _time(r["created_at"]) > _time(run["created_at"])
        and isinstance(r.get("head_sha"), str) and _SHA.fullmatch(r["head_sha"])
        and r["head_sha"] != failed
        and (r.get("head_repository") or {}).get("full_name", "").casefold() == repository.casefold()),
        key=lambda r: (_time(r["created_at"]), r["id"]))
    missing_attempt = False
    for candidate in candidates:
        repaired = candidate["head_sha"]
        comparison = request_json(f"{root}/compare/{failed}...{repaired}", token)
        if comparison.get("status") != "ahead" or comparison.get("behind_by") != 0:
            continue
        if (comparison.get("merge_base_commit") or {}).get("sha") != failed:
            continue
        files = comparison.get("files")
        if not isinstance(files, list) or not files or len(files) >= 300:
            return stop("forward_diff_unavailable_or_incomplete")
        if not all(isinstance(f, dict) for f in files):
            return stop("unsupported_forward_diff")
        attempt = candidate.get("run_attempt")
        if type(attempt) is not int or attempt <= 0:
            missing_attempt = True
            continue
        later_jobs = [j for j in fetch_jobs(repository, candidate["id"], token, run_attempt=attempt)
                      if j.get("name") == job.get("name") and j.get("conclusion") == "success"]
        if len(later_jobs) != 1:
            continue
        success_job = later_jobs[0]
        success_raw = request_bytes(f"{root}/actions/jobs/{success_job['id']}/logs", token)
        actual_success = checkout_sha(success_raw, repository)
        repaired_tree = tree(repaired)
        if not actual_success or not repaired_tree or tree(actual_success) != repaired_tree:
            continue
        provenance = {
                "failed_head_sha": failed, "failed_tested_sha": actual_failed,
                "failed_tree_sha": failed_tree, "failed_job_id": job["job_id"],
                "failed_run_attempt": run.get("run_attempt"),
                "repaired_head_sha": repaired, "repaired_tested_sha": actual_success,
                "repaired_tree_sha": repaired_tree, "repaired_run_id": candidate["id"],
                "repaired_run_attempt": candidate.get("run_attempt"), "repaired_job_id": success_job["id"],
                "selection_basis": "earliest qualifying later successful descendant on same workflow, branch and event; matching job and checkout trees"}
        if not all(f.get("status") == "modified" and _safe_path(f.get("filename")) for f in files):
            diagnosis = _dependency_diagnosis(run, cases, files, success_raw, redact)
            if diagnosis:
                return {**result, **provenance, "status": "dependency_failure_supported",
                        "cases": diagnosis, "causal_replay": "not_executed",
                        "limitations": ["The missing import, changed installation step and green job corroborate the diagnosis; no isolated dependency intervention was executed."]}
            return stop("unsupported_forward_diff")
        changed = {f["filename"] for f in files}
        tests = sorted({c["test_file"] for c in cases} | {p for p in changed if _is_test(p)})
        sources = sorted(changed - set(tests))
        context = []
        if not sources:
            context = _unchanged_context(root, failed_tree, repaired_tree, changed, token, request_json)
            if context is None:
                return stop("unchanged_context_unavailable")
            context = sorted(set(context) - set(tests))
            for case in cases:
                clock = _failure_clock(raw, case["expected_signature"])
                if clock:
                    case["historical_clock"] = clock
        return {**result, **provenance, "status": "ready_for_isolated_replay",
                "context_files": context,
                "source_files": sources, "test_files": tests, "cases": cases,
                "limitations": [("Complete bounded tracked-file context is unchanged between snapshots." if context
                                 else "Selected files are not a complete dependency closure."),
                    "A successful workflow is a candidate, not proof of repair.",
                    "Only trusted isolated runners may execute this plan."]}
    return stop("success_job_evidence_unavailable" if missing_attempt else "awaiting_later_success")

def stage_snapshots(plan, destination, token, request_json):
    """Stage selected files as data, with Git blob verification; never import them."""
    if plan.get("status") != "ready_for_isolated_replay":
        raise ValueError("replay plan is not ready")
    staged = {}
    for label, key in (("failed", "failed_head_sha"), ("repaired", "repaired_head_sha")):
        staged[label] = {}
        revision = plan[key]
        total = 0
        for relative in plan["source_files"] + plan["test_files"] + plan.get("context_files", []):
            if not _safe_context_path(relative):
                raise ValueError("invalid snapshot path")
            payload = request_json(f"/repos/{plan['repository']}/contents/{quote(relative, safe='/')}",
                                   token, {"ref": revision})
            if payload.get("type") != "file" or payload.get("encoding") != "base64":
                raise ValueError("snapshot file unavailable")
            data = base64.b64decode("".join(payload["content"].split()), validate=True)
            if len(data) > 512 * 1024:
                raise ValueError("snapshot too large")
            total += len(data)
            if total > _MAX_CONTEXT_BYTES:
                raise ValueError("snapshot exceeds total byte limit")
            digest = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
            if digest != payload.get("sha"):
                raise ValueError("snapshot Git blob hash mismatch")
            output = destination / label / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(data)
            staged[label][relative] = digest
    plan["staged_blobs"] = staged

def main():
    from scripts.watch_repositories import build_ci_incident, request_json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--snapshot-dir", type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repository):
        parser.error("expected owner/repository")
    token = os.environ["GH_TOKEN"]
    run = request_json(f"/repos/{args.repository}/actions/runs/{args.run_id}", token)
    incident = build_ci_incident(args.repository, token, run)
    plan = incident["replay_plan"]
    if args.snapshot_dir and plan["status"] == "ready_for_isolated_replay":
        args.snapshot_dir.mkdir(parents=True, exist_ok=False)
        stage_snapshots(plan, args.snapshot_dir, token, request_json)
    args.output.write_text(json.dumps(plan, indent=2) + "\n")
    print(json.dumps(plan, indent=2))

if __name__ == "__main__":
    main()
