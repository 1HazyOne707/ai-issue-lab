# GitHub API rate limits and scan budgets

The watcher and Issue Analyzer use a shared, run-scoped budget and retry policy. The policy bounds API request attempts, collection pages, repository scans, and elapsed collection time.

## Defaults

| Workflow | Requests | Pages | Repositories | Elapsed time |
|---|---:|---:|---:|---:|
| Repository Watcher | 1,200 | 400 | 50 | 540 seconds |
| Issue Analyzer | 200 | 50 | 1 | 240 seconds |

The values are configurable through workflow-dispatch inputs and command-line flags. Every HTTP attempt counts against the request budget, including retries. Page limits are global to the run, not independently reset for each endpoint. The watcher applies the same page budget to repository issue/comment collections, Actions run/job history, prior-success lookup, commit comparison, and test-candidate discovery.

## Rate-limit handling

- HTTP 403/429 responses are retried only when the response indicates a primary or secondary rate limit.
- Retry-After is honored as seconds or an HTTP date.
- A primary limit uses X-RateLimit-Reset plus a one-second safety margin when Retry-After is absent.
- A secondary limit without explicit timing uses a 60-second wait.
- At most two retries are attempted.
- Retry waits count against elapsed time. If the required wait exceeds the remaining time budget, the request is deferred and the report records the reason.
- Permission and authorization 403 responses without rate-limit guidance are not retried.

## Partial coverage

The watcher report includes the configured limits, actual usage, exhausted budget reason, scanned repositories, deferred repositories, and partial-collection warnings. Paginated collectors retain items already collected and identify the next page that was not fetched.

The Issue Analyzer report includes comment coverage, the next deferred page, and budget usage. It analyzes one explicitly selected issue and its comments; repository-wide issue collection is performed by the Repository Watcher.

A partial collection does not count as a successful repository checkpoint. The watcher's per-repository last_successful_scan advances only when all required scan collections complete without errors or pagination warnings. Partial results remain in that run's report artifact. The workflow persists checkpoint state only after the report-upload step succeeds, so a failed artifact upload does not persist the new deduplication state.

## Operational boundaries

The budgets are safeguards, not a promise that every discovered repository or every historical page will be scanned in one run. Deferred repositories and pages remain visible for a later run. Rate-limit retries do not bypass permissions, and the collector does not write to the repositories it scans.
