import io
import json
import unittest
import zipfile

from scripts.ci_failure_evidence import (
    ArchiveLimitError,
    MissingLogsError,
    ReportLimitError,
    collect_failure_packet,
    extract_log_archive,
    redact_text,
    redact_value,
    relevant_excerpt,
)


def make_zip(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


class FakeClient:
    def __init__(self, archive=None, jobs=None, missing=False):
        self.archive = archive if archive is not None else make_zip({})
        self.jobs = jobs if jobs is not None else []
        self.missing = missing
        self.downloaded = []

    def get_json(self, path):
        return {
            "id": 123, "name": "CI", "run_number": 7, "run_attempt": 1,
            "event": "pull_request", "status": "completed", "conclusion": "failure",
            "head_sha": "deadbeef", "head_branch": "feature", "html_url": "https://github.com/o/r/actions/runs/123",
            "actor": {"login": "contributor"},
        }

    def get_jobs(self, owner, repo, run_id, max_jobs):
        return self.jobs[:max_jobs], len(self.jobs) <= max_jobs

    def download_job_logs(self, owner, repo, job_id, max_bytes):
        self.downloaded.append(job_id)
        if self.missing:
            raise MissingLogsError("logs expired")
        if len(self.archive) > max_bytes:
            raise ArchiveLimitError("job log archive exceeds download byte limit")
        return self.archive


def failed_job(job_id=10):
    return {
        "id": job_id, "name": "tests", "status": "completed", "conclusion": "failure",
        "started_at": "2026-12-10T10:00:00Z", "completed_at": "2026-12-10T10:01:00Z",
        "html_url": "https://github.com/o/r/actions/runs/123/job/10",
        "steps": [
            {"number": 1, "name": "Checkout", "status": "completed", "conclusion": "success"},
            {"number": 2, "name": "Run tests", "status": "completed", "conclusion": "failure"},
        ],
    }


class CIFailureEvidenceTests(unittest.TestCase):
    def test_archive_extracts_relevant_redacted_excerpt(self):
        archive = make_zip({
            "10_tests.txt": "setup ok\nline two\necho hunter2\n##[error] password=hunter2\nTraceback (most recent call last):\nAssertionError: ghp_abcdefghijklmnopqrstuvwxyz123456\nfinished\n",
        })
        result = extract_log_archive(archive, configured_secrets=["hunter2"])
        entry = result["entries"][0]
        rendered = entry["excerpt"]["text"]
        self.assertIn("##[error]", rendered)
        self.assertIn("***REDACTED_CONFIGURED_SECRET***", rendered)
        self.assertIn("***REDACTED_GITHUB_TOKEN***", rendered)
        self.assertNotIn("hunter2", rendered)
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz123456", rendered)
        self.assertTrue(entry["redaction_applied"])

    def test_archive_size_limit_is_checked_before_zip_parsing(self):
        with self.assertRaises(ArchiveLimitError):
            extract_log_archive(b"x" * 101, max_archive_bytes=100)

    def test_entry_count_limit_is_enforced(self):
        archive = make_zip({"a.txt": "a", "b.txt": "b"})
        with self.assertRaises(ArchiveLimitError):
            extract_log_archive(archive, max_entries=1)

    def test_per_entry_uncompressed_limit_is_enforced_from_zip_metadata(self):
        archive = make_zip({"large.txt": "x" * 200})
        with self.assertRaises(ArchiveLimitError):
            extract_log_archive(archive, max_entry_bytes=100)

    def test_total_uncompressed_limit_is_enforced(self):
        archive = make_zip({"a.txt": "a" * 60, "b.txt": "b" * 60})
        with self.assertRaises(ArchiveLimitError):
            extract_log_archive(archive, max_entry_bytes=80, max_total_uncompressed_bytes=100)

    def test_malformed_zip_is_rejected(self):
        with self.assertRaises(ValueError):
            extract_log_archive(b"not a zip archive")

    def test_excerpt_is_bounded_and_reports_truncation(self):
        result = relevant_excerpt("##[error] " + "x" * 500, max_bytes=40)
        self.assertTrue(result["truncated"])
        self.assertLessEqual(result["excerpt_bytes"], 40)

    def test_configured_and_pattern_secrets_are_redacted(self):
        value = redact_text(
            "token=secret-value Authorization: Bearer abc.def.ghi",
            configured_secrets=["secret-value"],
        )
        self.assertNotIn("secret-value", value)
        self.assertNotIn("abc.def.ghi", value)

    def test_configured_secrets_are_redacted_from_metadata_and_short_values(self):
        packet = {
            "workflow_name": "build-hunter2",
            "job": {"name": "abc task", "actor": "contributor"},
        }
        result = redact_value(packet, ["hunter2", "abc"])
        rendered = json.dumps(result)
        self.assertNotIn("hunter2", rendered)
        self.assertNotIn("abc", result["job"]["name"])
        self.assertIn("***REDACTED_CONFIGURED_SECRET***", rendered)

    def test_failed_run_collects_job_and_step_identity_without_diagnosing_cause(self):
        archive = make_zip({"10_tests.txt": "##[error] password=hunter2\nAssertionError: mismatch\n"})
        client = FakeClient(archive=archive, jobs=[failed_job()])
        packet = collect_failure_packet(
            client, "owner", "repo", 123, configured_secrets=["hunter2"]
        )
        self.assertEqual(packet["source"]["head_sha"], "deadbeef")
        self.assertEqual(packet["observations"]["failed_job_count"], 1)
        job = packet["observations"]["failed_jobs"][0]
        self.assertEqual(job["failed_steps"][0]["name"], "Run tests")
        self.assertEqual(job["logs"]["status"], "collected")
        self.assertEqual(packet["observations"]["diagnosis"], "not_performed")
        self.assertEqual(packet["observations"]["cause_claims"], [])
        self.assertNotIn("hunter2", json.dumps(packet))

    def test_missing_logs_are_explicit_partial_evidence(self):
        client = FakeClient(jobs=[failed_job()], missing=True)
        packet = collect_failure_packet(client, "owner", "repo", 123)
        self.assertEqual(packet["observations"]["failed_jobs"][0]["logs"]["status"], "unavailable")
        self.assertEqual(packet["completeness"]["status"], "partial")
        self.assertEqual(packet["completeness"]["missing_logs"][0]["reason"], "logs expired")

    def test_archive_errors_are_recorded_without_losing_job_metadata(self):
        client = FakeClient(archive=b"bad zip", jobs=[failed_job()])
        packet = collect_failure_packet(client, "owner", "repo", 123)
        job = packet["observations"]["failed_jobs"][0]
        self.assertEqual(job["logs"]["status"], "rejected_or_failed")
        self.assertEqual(job["id"], 10)
        self.assertEqual(packet["completeness"]["status"], "partial")

    def test_no_failed_jobs_does_not_download_logs(self):
        client = FakeClient(archive=b"", jobs=[{
            "id": 11, "name": "success", "status": "completed", "conclusion": "success",
            "steps": [{"number": 1, "name": "Test", "status": "completed", "conclusion": "success"}],
        }])
        packet = collect_failure_packet(client, "owner", "repo", 123)
        self.assertEqual(packet["observations"]["failed_job_count"], 0)
        self.assertEqual(client.downloaded, [])
        self.assertEqual(packet["completeness"]["status"], "complete")

    def test_neutral_or_skipped_steps_are_not_classified_as_failures(self):
        client = FakeClient(jobs=[{
            "id": 12, "name": "neutral", "status": "completed", "conclusion": "neutral",
            "steps": [
                {"number": 1, "name": "Skipped", "status": "completed", "conclusion": "skipped"},
                {"number": 2, "name": "Neutral", "status": "completed", "conclusion": "neutral"},
            ],
        }])
        packet = collect_failure_packet(client, "owner", "repo", 123)
        self.assertEqual(packet["observations"]["failed_job_count"], 0)
        self.assertEqual(client.downloaded, [])

    def test_startup_failure_is_preserved_as_failed_job(self):
        client = FakeClient(jobs=[{
            "id": 13, "name": "startup", "status": "completed", "conclusion": "startup_failure",
            "steps": [],
        }])
        packet = collect_failure_packet(client, "owner", "repo", 123)
        self.assertEqual(packet["observations"]["failed_job_count"], 1)
        self.assertEqual(packet["observations"]["failed_jobs"][0]["conclusion"], "startup_failure")

    def test_job_count_limit_marks_collection_partial(self):
        client = FakeClient(archive=b"", jobs=[failed_job(10), failed_job(11)])
        packet = collect_failure_packet(client, "owner", "repo", 123, max_jobs=1)
        self.assertFalse(packet["completeness"]["jobs_complete"])
        self.assertEqual(packet["completeness"]["status"], "partial")

    def test_report_size_limit_rejects_oversized_packet(self):
        client = FakeClient(archive=make_zip({"log.txt": "##[error] " + "x" * 1000}), jobs=[failed_job()])
        with self.assertRaises(ReportLimitError):
            collect_failure_packet(client, "owner", "repo", 123, max_report_bytes=500)

    def test_invalid_repository_and_run_identity_are_rejected(self):
        client = FakeClient(jobs=[])
        with self.assertRaises(ValueError):
            collect_failure_packet(client, "../owner", "repo", 123)
        with self.assertRaises(ValueError):
            collect_failure_packet(client, "owner", "repo", 0)


if __name__ == "__main__":
    unittest.main()
