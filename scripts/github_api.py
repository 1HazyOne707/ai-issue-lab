"""Shared GitHub API rate-limit policy and bounded scan accounting."""
from __future__ import annotations

import contextvars
import io
import json
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterator
from urllib.error import HTTPError


DEFAULT_MAX_RATE_LIMIT_RETRIES = 2
DEFAULT_UNBUDGETED_RATE_LIMIT_WAIT_SECONDS = 120.0


class ScanBudgetExceeded(RuntimeError):
    """A configured scan budget prevented further collection."""

    def __init__(
        self,
        message: str,
        *,
        resource: str,
        partial_items: list[dict[str, Any]] | None = None,
        next_page: int | None = None,
        pages_collected: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.resource = resource
        self.partial_items = partial_items
        self.next_page = next_page
        self.pages_collected = pages_collected
        self.retry_after_seconds = retry_after_seconds


class ScanBudget:
    """Run-wide request, page, repository, and elapsed-time budget."""

    def __init__(
        self,
        *,
        max_requests: int = 1200,
        max_pages: int = 400,
        max_repositories: int = 50,
        max_elapsed_seconds: float = 540.0,
    ) -> None:
        limits = (max_requests, max_pages, max_repositories, max_elapsed_seconds)
        if any(value <= 0 for value in limits):
            raise ValueError("all scan budget limits must be positive")
        self.max_requests = int(max_requests)
        self.max_pages = int(max_pages)
        self.max_repositories = int(max_repositories)
        self.max_elapsed_seconds = float(max_elapsed_seconds)
        self.started_at = time.monotonic()
        self.requests = 0
        self.pages = 0
        self.repositories = 0
        self.rate_limit_retries = 0
        self.rate_limit_wait_seconds = 0.0
        self.exhausted_reason: str | None = None

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.started_at)

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.max_elapsed_seconds - self.elapsed_seconds)

    @property
    def exhausted(self) -> bool:
        if self.remaining_seconds <= 0 and self.exhausted_reason is None:
            self.exhausted_reason = "elapsed_time"
        return self.exhausted_reason is not None

    def _check_time(self) -> None:
        if self.remaining_seconds <= 0:
            self.exhausted_reason = self.exhausted_reason or "elapsed_time"
            raise ScanBudgetExceeded(
                "elapsed-time scan budget exhausted",
                resource="elapsed_time",
            )

    def consume_request(self) -> None:
        self._check_time()
        if self.requests >= self.max_requests:
            self.exhausted_reason = "requests"
            raise ScanBudgetExceeded(
                f"request budget exhausted ({self.requests}/{self.max_requests})",
                resource="requests",
            )
        self.requests += 1

    def consume_page(self) -> None:
        self._check_time()
        if self.pages >= self.max_pages:
            self.exhausted_reason = "pages"
            raise ScanBudgetExceeded(
                f"page budget exhausted ({self.pages}/{self.max_pages})",
                resource="pages",
            )
        self.pages += 1

    def consume_repository(self) -> None:
        self._check_time()
        if self.repositories >= self.max_repositories:
            self.exhausted_reason = "repositories"
            raise ScanBudgetExceeded(
                f"repository budget exhausted ({self.repositories}/{self.max_repositories})",
                resource="repositories",
            )
        self.repositories += 1

    def wait_for_rate_limit(self, seconds: float) -> None:
        delay = max(0.0, float(seconds))
        if delay > self.remaining_seconds:
            self.exhausted_reason = "rate_limit_wait_exceeds_elapsed_budget"
            raise ScanBudgetExceeded(
                "rate-limit retry deferred because the wait exceeds the remaining elapsed-time budget",
                resource="rate_limit_wait",
                retry_after_seconds=delay,
            )
        self._check_time()
        self.rate_limit_retries += 1
        self.rate_limit_wait_seconds += delay
        time.sleep(delay)
        self._check_time()

    def snapshot(self) -> dict[str, Any]:
        return {
            "limits": {
                "max_requests": self.max_requests,
                "max_pages": self.max_pages,
                "max_repositories": self.max_repositories,
                "max_elapsed_seconds": self.max_elapsed_seconds,
            },
            "used": {
                "requests": self.requests,
                "pages": self.pages,
                "repositories": self.repositories,
                "elapsed_seconds": round(self.elapsed_seconds, 3),
                "rate_limit_retries": self.rate_limit_retries,
                "rate_limit_wait_seconds": round(self.rate_limit_wait_seconds, 3),
            },
            "remaining": {
                "requests": max(0, self.max_requests - self.requests),
                "pages": max(0, self.max_pages - self.pages),
                "repositories": max(0, self.max_repositories - self.repositories),
                "elapsed_seconds": round(self.remaining_seconds, 3),
            },
            "exhausted_reason": self.exhausted_reason,
        }


_CURRENT_BUDGET: contextvars.ContextVar[ScanBudget | None] = contextvars.ContextVar(
    "github_scan_budget", default=None,
)


def current_budget() -> ScanBudget | None:
    return _CURRENT_BUDGET.get()


@contextmanager
def use_budget(budget: ScanBudget) -> Iterator[ScanBudget]:
    token = _CURRENT_BUDGET.set(budget)
    try:
        yield budget
    finally:
        _CURRENT_BUDGET.reset(token)


def rate_limit_delay_seconds(
    status_code: int,
    headers: Any,
    message: str,
    *,
    now_epoch: float | None = None,
) -> float | None:
    """Return GitHub's required wait for primary/secondary rate-limit responses."""
    if status_code not in {403, 429}:
        return None
    now = time.time() if now_epoch is None else now_epoch
    retry_after = headers.get("Retry-After") if headers is not None else None
    if retry_after is not None:
        try:
            return max(0.0, float(retry_after))
        except (TypeError, ValueError):
            try:
                retry_at = parsedate_to_datetime(str(retry_after))
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                return max(0.0, retry_at.timestamp() - now)
            except (TypeError, ValueError, OverflowError):
                pass

    remaining = headers.get("X-RateLimit-Remaining") if headers is not None else None
    reset = headers.get("X-RateLimit-Reset") if headers is not None else None
    primary = str(remaining) == "0" or "api rate limit exceeded" in message.casefold()
    secondary = (
        "secondary rate limit" in message.casefold()
        or "abuse detection" in message.casefold()
    )
    if primary and reset is not None:
        try:
            return max(0.0, float(reset) - now) + 1.0
        except (TypeError, ValueError):
            pass
    if secondary or status_code == 429 or primary:
        return 60.0
    return None


class RateLimitDeferred(ScanBudgetExceeded):
    """A rate-limit retry was deferred; partial collection metadata is preserved."""

    def __init__(self, message: str, *, retry_after_seconds: float, status_code: int) -> None:
        super().__init__(
            message, resource="rate_limit_wait",
            retry_after_seconds=retry_after_seconds,
        )
        self.status_code = status_code
        budget = current_budget()
        if budget is not None and budget.exhausted_reason is None:
            budget.exhausted_reason = "rate_limit_retries_exhausted"


def open_response_with_rate_limit_retry(
    request: Any,
    *,
    timeout: float,
    opener: Callable[..., Any],
) -> Any:
    """Open a GET response, retrying only recognized GitHub primary/secondary limits."""
    budget = current_budget()
    for attempt in range(DEFAULT_MAX_RATE_LIMIT_RETRIES + 1):
        if budget is not None:
            budget.consume_request()
        try:
            return opener(request, timeout=timeout)
        except HTTPError as exc:
            body = exc.read()
            try:
                decoded = json.loads(body.decode("utf-8"))
                message = decoded.get("message", "unknown API error") if isinstance(decoded, dict) else "unknown API error"
            except (UnicodeDecodeError, json.JSONDecodeError):
                message = "unreadable API error response"
            headers = getattr(exc, "headers", None) or getattr(exc, "hdrs", None)
            delay = rate_limit_delay_seconds(exc.code, headers, str(message))
            if delay is None:
                raise HTTPError(exc.url, exc.code, exc.msg, headers, io.BytesIO(body)) from exc
            if attempt >= DEFAULT_MAX_RATE_LIMIT_RETRIES:
                raise RateLimitDeferred(
                    f"GitHub rate limit retries exhausted after {attempt} retry attempt(s); "
                    f"retry after approximately {delay:.1f} seconds",
                    retry_after_seconds=delay,
                    status_code=exc.code,
                ) from exc
            if budget is not None:
                budget.wait_for_rate_limit(delay)
            else:
                if delay > DEFAULT_UNBUDGETED_RATE_LIMIT_WAIT_SECONDS:
                    raise RateLimitDeferred(
                        f"GitHub rate-limit retry deferred for {delay:.1f} seconds "
                        f"(unbudgeted wait limit {DEFAULT_UNBUDGETED_RATE_LIMIT_WAIT_SECONDS:.1f} seconds)",
                        retry_after_seconds=delay,
                        status_code=exc.code,
                    ) from exc
                time.sleep(delay)
    raise RuntimeError("unreachable rate-limit retry state")


def read_response_with_rate_limit_retry(
    request: Any,
    *,
    timeout: float,
    opener: Callable[..., Any],
) -> bytes:
    """Read a GET response through the shared rate-limit retry policy."""
    budget = current_budget()
    with open_response_with_rate_limit_retry(request, timeout=timeout, opener=opener) as response:
        payload = response.read()
    if budget is not None:
        budget._check_time()
    return payload
