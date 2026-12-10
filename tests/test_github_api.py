import io
import unittest
from urllib.error import HTTPError
from unittest.mock import patch
from email.utils import format_datetime
from datetime import datetime, timezone

from scripts.github_api import (
    ScanBudget,
    ScanBudgetExceeded,
    RateLimitDeferred,
    rate_limit_delay_seconds,
    use_budget,
    current_budget,
    read_response_with_rate_limit_retry,
)


class GitHubAPIBudgetTests(unittest.TestCase):
    def test_request_page_repository_and_elapsed_budgets_are_independent(self):
        budget = ScanBudget(
            max_requests=2, max_pages=1, max_repositories=1, max_elapsed_seconds=30,
        )
        budget.consume_request()
        budget.consume_page()
        budget.consume_repository()
        with self.assertRaises(ScanBudgetExceeded) as request_error:
            budget.consume_request()
        self.assertEqual(request_error.exception.resource, "requests")
        with self.assertRaises(ScanBudgetExceeded) as page_error:
            budget.consume_page()
        self.assertEqual(page_error.exception.resource, "pages")
        with self.assertRaises(ScanBudgetExceeded) as repo_error:
            budget.consume_repository()
        self.assertEqual(repo_error.exception.resource, "repositories")

    def test_elapsed_budget_stops_further_work(self):
        with patch("scripts.github_api.time.monotonic", side_effect=[10.0, 12.0]):
            budget = ScanBudget(max_elapsed_seconds=1)
            with self.assertRaises(ScanBudgetExceeded) as error:
                budget.consume_request()
        self.assertEqual(error.exception.resource, "elapsed_time")

    def test_budget_context_is_scoped_and_restored(self):
        budget = ScanBudget()
        self.assertIsNone(current_budget())
        with use_budget(budget):
            self.assertIs(current_budget(), budget)
        self.assertIsNone(current_budget())

    def test_retry_after_seconds_takes_precedence(self):
        self.assertEqual(
            rate_limit_delay_seconds(403, {"Retry-After": "17"}, "secondary rate limit", now_epoch=100),
            17.0,
        )

    def test_retry_after_http_date_is_parsed(self):
        retry_at = datetime.fromtimestamp(130, tz=timezone.utc)
        header = format_datetime(retry_at, usegmt=True)
        self.assertEqual(
            rate_limit_delay_seconds(429, {"Retry-After": header}, "rate limited", now_epoch=100),
            30.0,
        )

    def test_primary_limit_uses_reset_timestamp_plus_safety_second(self):
        self.assertEqual(
            rate_limit_delay_seconds(
                403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "150"},
                "API rate limit exceeded", now_epoch=100,
            ),
            51.0,
        )

    def test_secondary_limit_without_header_uses_documented_wait(self):
        self.assertEqual(
            rate_limit_delay_seconds(403, {}, "You have exceeded a secondary rate limit.", now_epoch=100),
            60.0,
        )

    def test_non_rate_limit_forbidden_response_is_not_retried(self):
        self.assertIsNone(
            rate_limit_delay_seconds(403, {}, "Resource not accessible by integration", now_epoch=100),
        )

    def test_rate_limited_request_retries_after_retry_after(self):
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return b'{"ok":true}'

        error = HTTPError(
            "https://api.github.com/test", 403, "Forbidden",
            {"Retry-After": "7"}, io.BytesIO(b'{"message":"secondary rate limit"}'),
        )
        calls = []
        def opener(request, timeout):
            calls.append(timeout)
            if len(calls) == 1:
                raise error
            return Response()

        with patch("scripts.github_api.time.sleep") as sleep:
            payload = read_response_with_rate_limit_retry(object(), timeout=10, opener=opener)
        self.assertEqual(payload, b'{"ok":true}')
        self.assertEqual(calls, [10, 10])
        sleep.assert_called_once_with(7.0)

    def test_exhausted_rate_limit_retries_defer_with_retry_metadata(self):
        error = HTTPError(
            "https://api.github.com/test", 429, "Too Many Requests",
            {"Retry-After": "0"}, io.BytesIO(b'{"message":"rate limited"}'),
        )
        with patch("scripts.github_api.time.sleep"):
            with self.assertRaises(RateLimitDeferred) as raised:
                read_response_with_rate_limit_retry(
                    object(), timeout=10, opener=lambda request, timeout: (_ for _ in ()).throw(error),
                )
        self.assertIsInstance(raised.exception, ScanBudgetExceeded)
        self.assertEqual(raised.exception.resource, "rate_limit_wait")
        self.assertEqual(raised.exception.retry_after_seconds, 0.0)

    def test_exhausted_rate_limit_retries_mark_active_scan_incomplete(self):
        error = HTTPError(
            "https://api.github.com/test", 429, "Too Many Requests",
            {"Retry-After": "0"}, io.BytesIO(b'{"message":"rate limited"}'),
        )
        budget = ScanBudget(max_requests=10, max_pages=10, max_repositories=1, max_elapsed_seconds=30)
        with use_budget(budget), patch("scripts.github_api.time.sleep"):
            with self.assertRaises(RateLimitDeferred):
                read_response_with_rate_limit_retry(
                    object(), timeout=10, opener=lambda request, timeout: (_ for _ in ()).throw(error),
                )
        self.assertEqual(budget.exhausted_reason, "rate_limit_retries_exhausted")
        self.assertTrue(budget.exhausted)

    def test_rate_limit_retry_attempts_count_against_request_budget(self):
        error = HTTPError(
            "https://api.github.com/test", 429, "Too Many Requests",
            {"Retry-After": "0"}, io.BytesIO(b'{"message":"rate limited"}'),
        )
        def opener(request, timeout):
            raise error

        budget = ScanBudget(max_requests=2, max_pages=1, max_repositories=1, max_elapsed_seconds=30)
        with use_budget(budget), patch("scripts.github_api.time.sleep"):
            with self.assertRaises(ScanBudgetExceeded) as raised:
                read_response_with_rate_limit_retry(object(), timeout=10, opener=opener)
        self.assertEqual(raised.exception.resource, "requests")
        self.assertEqual(budget.requests, 2)

    def test_rate_limit_wait_is_deferred_if_it_exceeds_remaining_time(self):
        with patch("scripts.github_api.time.monotonic", side_effect=[0.0, 0.0]):
            budget = ScanBudget(max_elapsed_seconds=1)
            with self.assertRaises(ScanBudgetExceeded) as error:
                budget.wait_for_rate_limit(2)
        self.assertEqual(error.exception.resource, "rate_limit_wait")
        self.assertEqual(error.exception.retry_after_seconds, 2.0)


if __name__ == "__main__":
    unittest.main()
