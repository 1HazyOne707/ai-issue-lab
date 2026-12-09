import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import audit_local_checkouts


class LocalCheckoutAuditTests(unittest.TestCase):
    def git(self, path: Path, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(path), *args],
            text=True, capture_output=True, check=True,
        )
        return result.stdout.strip()

    def make_repository(self, path: Path) -> str:
        path.mkdir(parents=True)
        self.git(path, "init", "-b", "main")
        self.git(path, "config", "user.name", "Audit Test")
        self.git(path, "config", "user.email", "audit@example.invalid")
        (path / "tracked.txt").write_text("baseline\n", encoding="utf-8")
        self.git(path, "add", "tracked.txt")
        self.git(path, "commit", "-m", "baseline")
        return self.git(path, "rev-parse", "HEAD")

    def commit_file(self, path: Path, name: str, content: str) -> str:
        (path / name).write_text(content, encoding="utf-8")
        self.git(path, "add", name)
        self.git(path, "commit", "-m", f"add {name}")
        return self.git(path, "rev-parse", "HEAD")

    def test_porcelain_status_counts_dirty_categories(self):
        result = audit_local_checkouts.parse_porcelain_status(
            " M tracked.txt\nA  staged.txt\n D deleted.txt\n"
            "R  renamed.txt -> new.txt\nC  copied.txt\n"
            "?? new-file.txt\nUU conflict.txt\n"
        )
        self.assertEqual(result, {
            "entries": 7, "modified": 1, "added": 1, "deleted": 1,
            "renamed": 1, "copied": 1, "untracked": 1, "conflicted": 1,
        })

    def test_github_remote_parser_handles_https_and_ssh(self):
        self.assertEqual(
            audit_local_checkouts.parse_github_remote("https://github.com/Owner/Repo.git"),
            "owner/repo",
        )
        self.assertEqual(
            audit_local_checkouts.parse_github_remote("git@github.com:Owner/Repo.git"),
            "owner/repo",
        )
        self.assertIsNone(audit_local_checkouts.parse_github_remote("https://example.com/owner/repo"))

    def test_commit_relation_distinguishes_local_ahead_and_behind(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "repo"
            first = self.make_repository(path)
            second = self.commit_file(path, "second.txt", "second\n")
            ahead = audit_local_checkouts.relation_to_commit(path, second, first)
            behind = audit_local_checkouts.relation_to_commit(path, first, second)
        self.assertEqual(ahead, {
            "status": "local_ahead", "local_ahead": 1, "local_behind": 0,
        })
        self.assertEqual(behind, {
            "status": "behind", "local_ahead": 0, "local_behind": 1,
        })

    def test_missing_remote_commit_is_reported_unknown_not_behind(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "repo"
            head = self.make_repository(path)
            result = audit_local_checkouts.relation_to_commit(
                path, head, "a" * 40,
            )
        self.assertEqual(result["status"], "unknown_remote_commit_not_in_local_object_database")
        self.assertIsNone(result["local_ahead"])
        self.assertIsNone(result["local_behind"])

    def test_checkout_inspection_is_read_only_and_compares_remote_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "sample"
            head = self.make_repository(path)
            self.git(path, "remote", "add", "origin", "https://github.com/example/sample.git")
            with patch.object(audit_local_checkouts, "remote_commit_sha", return_value=head):
                result = audit_local_checkouts.inspect_checkout({
                    "full_name": "example/sample",
                    "private": True,
                    "archived": False,
                    "default_branch": "main",
                }, root)
            self.assertEqual(self.git(path, "rev-parse", "HEAD"), head)
            self.assertEqual(result["checkout_status"], "present")
            self.assertEqual(result["working_tree"]["entries"], 0)
            self.assertTrue(result["origin_matches_github_repository"])
            self.assertEqual(result["remote_comparisons"]["default_branch"]["status"], "identical")

    def test_remote_branch_without_commit_is_not_a_checkout_failure(self):
        with patch.object(
            audit_local_checkouts, "run_command",
            side_effect=audit_local_checkouts.CommandError("gh failed: no commit found (HTTP 422)"),
        ):
            self.assertIsNone(audit_local_checkouts.remote_commit_sha("example/repo", "local-only"))

    def test_github_compare_reports_remote_ahead_as_local_behind(self):
        completed = subprocess.CompletedProcess(
            args=["gh"], returncode=0,
            stdout='{"status":"ahead","ahead_by":3,"behind_by":0}', stderr="",
        )
        with patch.object(audit_local_checkouts, "run_command", return_value=completed) as command:
            result = audit_local_checkouts.compare_via_github("example/repo", "a" * 40, "b" * 40)
        self.assertEqual(result["status"], "behind")
        self.assertEqual(result["local_behind"], 3)
        self.assertEqual(result["local_ahead"], 0)
        self.assertEqual(result["comparison_source"], "github_compare_api")
        self.assertIn("compare/", command.call_args.args[0][2])


if __name__ == "__main__":
    unittest.main()
