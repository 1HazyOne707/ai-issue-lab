"""Behavior tests for the supported Python script entry points."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
ENTRY_POINTS = (
    "scripts.analyze_issue",
    "scripts.build_pr_review_packet",
    "scripts.watch_repositories",
)


class ScriptEntryPointTests(unittest.TestCase):
    def test_cli_modules_start_from_repository_root(self):
        for module in ENTRY_POINTS:
            with self.subTest(module=module):
                result = subprocess.run(
                    [sys.executable, "-m", module, "--help"],
                    cwd=REPOSITORY_ROOT,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                self.assertEqual(
                    result.returncode,
                    0,
                    msg=f"{module} failed to start:\n{result.stdout}\n{result.stderr}",
                )
                self.assertIn("usage:", result.stdout.lower())


if __name__ == "__main__":
    unittest.main()
