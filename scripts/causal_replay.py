"""Reproduce a historical pytest regression in a disposable Git worktree.

Explicitly opt-in: executes repository test code. Never touches the source checkout.
"""
from __future__ import annotations
import argparse
import json
import re
import subprocess
import tempfile
from pathlib import Path

SHA = re.compile(r"^[0-9a-f]{40}$")
TEST = re.compile(r"^tests/[A-Za-z0-9_./-]+\.py(?:::[A-Za-z0-9_]+)*$")


def run(cmd: list[str], *, cwd: Path, timeout: int = 90) -> dict:
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           env={"PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin",
                                "PYTHONDONTWRITEBYTECODE": "1",
                                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"})
        return {"exit_code": p.returncode, "output_tail": (p.stdout + p.stderr)[-1800:]}
    except subprocess.TimeoutExpired:
        return {"exit_code": None, "reason": "timeout"}


def replay(repo: Path, failing_sha: str, repair_shas: list[str], test_ids: list[str]) -> dict:
    if not SHA.fullmatch(failing_sha) or not repair_shas or any(not SHA.fullmatch(s) for s in repair_shas):
        raise ValueError("full commit SHAs required")
    if not test_ids or any(not TEST.fullmatch(t) for t in test_ids):
        raise ValueError("only explicit tests/*.py pytest node IDs accepted")
    if len(repair_shas) > 20:
        raise ValueError("too many repair commits")
    if not (repo / ".git").exists():
        raise ValueError("repository checkout required")
    stages = []
    with tempfile.TemporaryDirectory(prefix="ailab-replay-") as tmp:
        target = Path(tmp) / "checkout"
        added = False
        try:
            subprocess.run(["git", "worktree", "add", "--detach", str(target), failing_sha],
                           cwd=repo, check=True, capture_output=True, text=True, timeout=30)
            added = True
            for index, sha in enumerate([None] + repair_shas):
                if sha:
                    cherry = subprocess.run(["git", "cherry-pick", sha], cwd=target,
                                            capture_output=True, text=True, timeout=30)
                    if cherry.returncode:
                        stages.append({"stage": index, "sha": sha, "status": "cherry_pick_failed"})
                        break
                result = run(["python3", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                              *test_ids], cwd=target)
                stages.append({"stage": index, "sha": sha or failing_sha, **result})
        finally:
            if added:
                subprocess.run(["git", "worktree", "remove", "--force", str(target)],
                               cwd=repo, capture_output=True, timeout=30)
    baseline = stages[0].get("exit_code") if stages else None
    final = stages[-1].get("exit_code") if stages else None
    return {"status": "reproduced_and_repaired" if baseline == 1 and final == 0
            and len(stages) == len(repair_shas) + 1 else "unverified",
            "stages": stages, "failing_sha": failing_sha, "repair_shas": repair_shas,
            "test_ids": test_ids}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--failing-sha", required=True)
    parser.add_argument("--repair-sha", action="append", required=True)
    parser.add_argument("--test-id", action="append", required=True)
    args = parser.parse_args()
    print(json.dumps(replay(args.repo, args.failing_sha, args.repair_sha, args.test_id), indent=2))


if __name__ == "__main__":
    main()
