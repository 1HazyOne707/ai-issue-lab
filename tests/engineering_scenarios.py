"""Disposable local Git repositories for deterministic engineering investigations."""
from __future__ import annotations

import base64
import subprocess
import sys
from pathlib import Path
from typing import Any


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=root, text=True, capture_output=True, check=True,
    )
    return result.stdout.strip()


def create_regression_repository(root: Path) -> dict[str, Any]:
    """Create a passing commit followed by a reproducible failing commit."""
    repo = root / "fixture"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    _git(root, "init", str(repo))
    _git(repo, "config", "user.name", "AI Issue Lab Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "src" / "calculator.py").write_text(
        "def divide(a, b):\n    return a / b\n", encoding="utf-8",
    )
    (repo / "tests" / "test_calculator.py").write_text(
        "import unittest\nfrom src.calculator import divide\n\n"
        "class CalculatorTests(unittest.TestCase):\n"
        "    def test_divide(self):\n"
        "        self.assertEqual(divide(8, 2), 4)\n",
        encoding="utf-8",
    )
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "known-good baseline")
    good_sha = _git(repo, "rev-parse", "HEAD")
    baseline = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
        cwd=repo, text=True, capture_output=True,
    )
    if baseline.returncode != 0:
        raise AssertionError(f"fixture baseline was expected to pass:\n{baseline.stdout}\n{baseline.stderr}")

    (repo / "src" / "calculator.py").write_text(
        "def divide(a, b):\n    if a > b:\n        raise RuntimeError('regression introduced')\n    return a / b\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/calculator.py")
    _git(repo, "commit", "-m", "introduce deterministic regression")
    failed_sha = _git(repo, "rev-parse", "HEAD")
    failure = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
        cwd=repo, text=True, capture_output=True,
    )
    if failure.returncode == 0 or "regression introduced" not in failure.stderr:
        raise AssertionError(f"fixture regression was expected to fail:\n{failure.stdout}\n{failure.stderr}")
    return {
        "path": repo,
        "good_sha": good_sha,
        "failed_sha": failed_sha,
        "baseline_output": baseline.stdout + baseline.stderr,
        "failure_output": failure.stdout + failure.stderr,
        "source_at_failed_sha": _git(repo, "show", f"{failed_sha}:src/calculator.py"),
        "test_at_failed_sha": _git(repo, "show", f"{failed_sha}:tests/test_calculator.py"),
        "tree_paths": _git(repo, "ls-tree", "-r", "--name-only", failed_sha).splitlines(),
    }


def github_content(source: str, path: str) -> dict[str, Any]:
    encoded = base64.b64encode(source.encode("utf-8")).decode("ascii")
    return {
        "encoding": "base64", "size": len(source.encode("utf-8")),
        "content": encoded,
        "html_url": f"https://github.com/acme/fixture/blob/FAILED/{path}",
    }
