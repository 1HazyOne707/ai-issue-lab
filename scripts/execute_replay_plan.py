"""Execute a staged experimental plan only in an explicitly trusted runner."""
import argparse
import hashlib
import json
from pathlib import Path
from scripts.diagnose_regression import diagnose, _read, _read_context

def execute(plan, snapshots):
    if plan.get("status") != "ready_for_isolated_replay":
        raise ValueError("replay plan not ready")
    for label in ("failed", "repaired"):
        for path in plan["source_files"] + plan["test_files"] + plan.get("context_files", []):
            reader = _read_context if path in plan.get("context_files", []) else _read
            data = reader(snapshots / label, path)
            sha = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
            if sha != plan["staged_blobs"][label][path]:
                raise ValueError("snapshot blob does not match staged plan")
    report = diagnose(snapshots / "failed", snapshots / "repaired",
                      plan["source_files"], plan["test_files"], plan["cases"],
                      context_files=plan.get("context_files"))
    report["replay_plan"] = plan
    return report

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--snapshots", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--trusted-runner", action="store_true", required=True)
    args = parser.parse_args()
    report = execute(json.loads(args.plan.read_text()), args.snapshots)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))

if __name__ == "__main__":
    main()
