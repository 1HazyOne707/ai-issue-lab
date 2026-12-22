"""Opt-in differential replay of trusted Python unittest snapshots.

This command executes explicitly selected local code, not arbitrary monitored
repositories. Prepare disposable snapshots in an isolated, credential-free
runner. It does not download code, modify the originals, or use a model.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

_CHILD = r"""
import datetime, json, pathlib, sys, unittest
# Optional controlled replay clock, taken from the exact historical failure log.
# It is used for all cells only after an ordinary replay fails to reproduce.
if len(sys.argv) > 4 and sys.argv[4]:
    instant = datetime.datetime.fromisoformat(sys.argv[4].replace("Z", "+00:00"))
    class HistoricalDateTime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(instant.timestamp(), tz)
        @classmethod
        def utcnow(cls):
            return cls.fromtimestamp(instant.timestamp(), datetime.timezone.utc).replace(tzinfo=None)
        @classmethod
        def today(cls):
            return cls.now()
    datetime.datetime = HistoricalDateTime
sys.path.insert(0, str(pathlib.Path.cwd()))
loader = unittest.TestLoader()
suite = loader.discover(sys.argv[1], pattern=sys.argv[2])
def leaves(s):
    for x in s:
        if isinstance(x, unittest.TestSuite):
            yield from leaves(x)
        else:
            yield x
matches = [x for x in leaves(suite) if x.id() == sys.argv[3]]
if loader.errors or len(matches) != 1:
    print("DIAGNOSIS_RESULT " + json.dumps({"status":"unavailable"}))
else:
    class Result(unittest.TestResult):
        def __init__(self):
            super().__init__()
            self.signatures = []
        def _record(self, err):
            self.signatures.append(err[0].__name__ + ": " + str(err[1]).split("\n", 1)[0])
        def addError(self, test, err):
            super().addError(test, err)
            self._record(err)
        def addFailure(self, test, err):
            super().addFailure(test, err)
            self._record(err)
    result = Result()
    unittest.TestSuite(matches).run(result)
    problems = result.errors + result.failures
    if result.testsRun != 1 or result.skipped or result.expectedFailures or result.unexpectedSuccesses:
        status, signature = "unavailable", None
    elif len(problems) == 1 and len(result.signatures) == 1:
        status = "fail"
        signature = result.signatures[0]
    elif result.wasSuccessful():
        status, signature = "pass", None
    else:
        status, signature = "unavailable", None
    print("DIAGNOSIS_RESULT " + json.dumps({"status":status,"signature":signature}))
"""

def _read_context(root: Path, relative: str) -> bytes:
    path = root / relative
    if (not relative or relative == "." or "\\" in relative or "\0" in relative
            or Path(relative).is_absolute() or {"..", ".git"} & set(Path(relative).parts)
            or relative != Path(relative).as_posix() or not path.resolve().is_relative_to(root.resolve())
            or any(p.is_symlink() for p in [path, *path.parents] if p != root and p.is_relative_to(root))):
        raise ValueError(f"unsafe snapshot path: {relative}")
    data = path.read_bytes()
    if len(data) > 512 * 1024:
        raise ValueError(f"snapshot file too large: {relative}")
    return data

def _read(root: Path, relative: str) -> bytes:
    if not relative.endswith(".py"):
        raise ValueError(f"unsafe Python snapshot path: {relative}")
    return _read_context(root, relative)

def _changes(old: dict[str, bytes], new: dict[str, bytes]) -> list[dict]:
    result = []
    for path in sorted(old):
        if old[path] == new[path]:
            continue
        a = old[path].splitlines(keepends=True)
        b = new[path].splitlines(keepends=True)
        hunks = [
            {"old_start": i + 1, "old_count": j - i,
             "new_start": k + 1, "new_count": l - k}
            for tag, i, j, k, l in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
            if tag != "equal"
        ]
        result.append({"path": path, "changed_ranges": hunks,
            "failed_sha256": hashlib.sha256(old[path]).hexdigest(),
            "repaired_sha256": hashlib.sha256(new[path]).hexdigest()})
    return result

def _run(root: Path, test_file: str, test_id: str, timeout: int, clock: str | None = None) -> dict:
    path = Path(test_file)
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", _CHILD, str(path.parent), path.name, test_id, clock or ""],
            cwd=root, capture_output=True, text=True, timeout=timeout,
            env={"PATH": os.defpath, "HOME": str(root), "TMPDIR": str(root),
                 "LANG": "C.UTF-8", "TZ": "UTC"},
        )
    except (subprocess.TimeoutExpired, OSError):
        return {"status": "unavailable", "reason": "runner_timeout_or_error"}
    lines = [line.removeprefix("DIAGNOSIS_RESULT ") for line in result.stdout.splitlines()
             if line.startswith("DIAGNOSIS_RESULT ")]
    if result.returncode != 0 or len(lines) != 1:
        return {"status": "unavailable", "reason": "runner_or_discovery_error"}
    try:
        return json.loads(lines[0])
    except ValueError:
        return {"status": "unavailable", "reason": "invalid_runner_result"}

def classify(outcomes: dict, expected_signature: str) -> str:
    """Require original failure reproduction and repaired success; abstain on ambiguity."""
    ff, fr, rf, rr = (outcomes[k] for k in ("failed_failed", "failed_repaired",
                                            "repaired_failed", "repaired_repaired"))
    if not expected_signature or ff.get("status") != "fail" or ff.get("signature") != expected_signature:
        return "original_failure_not_reproduced"
    if rr.get("status") != "pass":
        return "repair_not_verified"
    if rf.get("status") == "pass" and fr.get("status") == "fail" and fr.get("signature") == expected_signature:
        return "implementation_change_isolates_failure"
    if fr.get("status") == "pass" and rf.get("status") == "fail" and rf.get("signature") == expected_signature:
        return "test_change_isolates_failure"
    return "inconclusive"

def diagnose(failed_root: Path, repaired_root: Path, source_files: list[str],
             test_files: list[str], cases: list[dict], timeout: int = 30,
             context_files: list[str] | None = None) -> dict:
    context_files = context_files or []
    all_paths = source_files + test_files + context_files
    if (not (source_files or context_files) or not test_files
            or len(set(all_paths)) != len(all_paths) or len(all_paths) > 200
            or not cases or timeout < 1 or timeout > 120):
        raise ValueError("provide distinct source/test files, cases, and a bounded timeout")
    for case in cases:
        if case["test_file"] not in test_files or not case["test_id"] or not case["expected_signature"]:
            raise ValueError("each case requires an exact test ID, selected test file, and historical exception signature")
    failed = {p: _read(failed_root, p) for p in source_files + test_files}
    repaired = {p: _read(repaired_root, p) for p in source_files + test_files}
    context = {p: _read_context(failed_root, p) for p in context_files}
    if any(_read_context(repaired_root, p) != data for p, data in context.items()):
        raise ValueError("replay context differs between snapshots")
    if sum(len(data) for data in context.values()) + max(
            sum(map(len, failed.values())), sum(map(len, repaired.values()))) > 10 * 1024 * 1024:
        raise ValueError("replay snapshot exceeds total byte limit")
    report = {"schema_version": "1.0", "method": "controlled_source_test_snapshot_swap",
              "snapshot_hashes": {"failed": {p: hashlib.sha256(v).hexdigest() for p, v in failed.items()},
                                  "repaired": {p: hashlib.sha256(v).hexdigest() for p, v in repaired.items()}},
              "source_changes": _changes({p: failed[p] for p in source_files}, {p: repaired[p] for p in source_files}),
              "test_changes": _changes({p: failed[p] for p in test_files}, {p: repaired[p] for p in test_files}),
              "unchanged_context_hashes": {p: hashlib.sha256(data).hexdigest() for p, data in context.items()},
              "cases": [], "limitations": ["A passing single-hunk intervention establishes sufficiency in this replay, not uniqueness or necessity.",
                "Results are conditional on the selected snapshots and this environment.",
                "Only trusted code may be executed; subprocess isolation is not a security sandbox."]}
    def run_cell(source: dict, tests: dict, case: dict, clock: str | None = None) -> dict:
        # A fresh directory per case and cell prevents cross-test file state.
        with tempfile.TemporaryDirectory(prefix="issue-lab-replay-") as temp:
            root = Path(temp)
            for relative in all_paths:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes((context if relative in context else
                                  source if relative in source_files else tests)[relative])
            return _run(root, case["test_file"], case["test_id"], timeout, clock)

    for case in cases:
        initial = run_cell(failed, failed, case)
        clock = None
        if (initial.get("status") != "fail" or initial.get("signature") != case["expected_signature"]):
            clock = case.get("historical_clock")
        outcomes = {"failed_failed": run_cell(failed, failed, case, clock) if clock else initial}
        for label, source, tests in [
                ("failed_repaired", failed, repaired),
                ("repaired_failed", repaired, failed), ("repaired_repaired", repaired, repaired)]:
            outcomes[label] = run_cell(source, tests, case, clock)
        status = classify(outcomes, case["expected_signature"])
        case_record = {**case, "outcomes": outcomes, "diagnosis": status, "isolated_hunks": [],
                       "hunk_experiments": [], "ordinary_failed_baseline": initial,
                       "clock_used": clock}
        # Test individual changes against the original failing baseline. A pass
        # demonstrates sufficiency in this replay, not a universal causal law.
        role = ("source" if status == "implementation_change_isolates_failure" else
                "test" if status == "test_change_isolates_failure" else None)
        if role:
            changes = report[role + "_changes"]
            for change in changes:
                path = change["path"]
                old_lines = failed[path].splitlines(keepends=True)
                new_lines = repaired[path].splitlines(keepends=True)
                for hunk in change["changed_ranges"]:
                    i, k = hunk["old_start"] - 1, hunk["new_start"] - 1
                    j, l = i + hunk["old_count"], k + hunk["new_count"]
                    modified = dict(failed)
                    modified[path] = b"".join(old_lines[:i] + new_lines[k:l] + old_lines[j:])
                    result = run_cell(modified if role == "source" else failed,
                                      modified if role == "test" else failed, case, clock)
                    experiment = {"path": path, **hunk, "outcome": result}
                    case_record["hunk_experiments"].append(experiment)
                    if result.get("status") == "pass":
                        case_record["isolated_hunks"].append(experiment)
        report["cases"].append(case_record)
    return report

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--failed-root", required=True, type=Path)
    parser.add_argument("--repaired-root", required=True, type=Path)
    parser.add_argument("--source-file", action="append", required=True)
    parser.add_argument("--test-file", action="append", required=True)
    parser.add_argument("--cases", required=True, type=Path, help="JSON array of exact test IDs and historical signatures")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--timeout", type=int, default=30)
    args = parser.parse_args()
    report = diagnose(args.failed_root, args.repaired_root, args.source_file, args.test_file,
                      json.loads(args.cases.read_text()), args.timeout)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
