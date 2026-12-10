import unittest
from unittest.mock import patch
from email.utils import format_datetime
from datetime import datetime, timezone

from scripts.github_api import (
    ScanBudget,
    ScanBudgetExceeded,
    rate_limit_delay_seconds,
    use_budget,
    current_budget,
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

    def test_rate_limit_wait_is_deferred_if_it_exceeds_remaining_time(self):
        with patch("scripts.github_api.time.monotonic", side_effect=[0.0, 0.0]):
            budget = ScanBudget(max_elapsed_seconds=1)
            with self.assertRaises(ScanBudgetExceeded) as error:
                budget.wait_for_rate_limit(2)
        self.assertEqual(error.exception.resource, "rate_limit_wait")
        self.assertEqual(error.exception.retry_after_seconds, 2.0)


if __name__ == "__main__":
    unittest.main()
