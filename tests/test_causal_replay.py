import unittest
from pathlib import Path
from unittest.mock import patch
from scripts.causal_replay import replay


class CausalReplayTests(unittest.TestCase):
    def test_rejects_invalid_sha(self):
        with self.assertRaisesRegex(ValueError, "full commit"):
            replay(Path("/tmp"), "bad", ["a" * 40], ["tests/test_build_triage.py"])

    def test_rejects_arbitrary_commands(self):
        with self.assertRaisesRegex(ValueError, "explicit tests"):
            replay(Path("/tmp"), "a" * 40, ["b" * 40], ["-c", "rm -rf /"])

    def test_rejects_non_test_paths(self):
        with self.assertRaisesRegex(ValueError, "explicit tests"):
            replay(Path("/tmp"), "a" * 40, ["b" * 40], ["scripts/build_triage.py"])

    def test_requires_repo(self):
        with self.assertRaisesRegex(ValueError, "repository checkout"):
            replay(Path("/tmp/nonexistent-replay-repo"), "a" * 40, ["b" * 40],
                   ["tests/test_build_triage.py"])


if __name__ == "__main__":
    unittest.main()
