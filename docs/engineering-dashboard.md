# Cross-repository engineering dashboard

The Engineering Dashboard is a manual, read-only report generator. It processes only the comma-separated `owner/repository` values supplied through the workflow-dispatch input or the required `--repositories` command-line argument. It never discovers repositories from an owner account.

## Data categories

| Category | Source | Coverage |
|---|---|---|
| Issues | GitHub REST API | All currently open issues, paginated |
| Pull requests | GitHub REST API | All currently open pull requests, paginated |
| CI | GitHub Actions REST API | Latest 20 workflow runs per repository; explicitly a recent snapshot, not full history |
| Agent findings | Latest unexpired `repository-activity-*` artifact | Typed observations, interpretations, and recommendations from the versioned finding bundle |

Every category reports coverage status, item count, collection time, source mode, source timestamp, and source age. Paginated categories also report pages collected and the next deferred page when collection is incomplete.

## Live versus cached data

Issues, pull requests, and CI run metadata are fetched live during dashboard generation. Their freshness mode is `live`; source age describes the latest record's update time and does not make a live response stale.

Agent findings are read from a previously generated watcher artifact, so their source mode is `cached_artifact`. The artifact creation time is compared with `stale_after_hours` (default 24). Findings from older artifacts are marked stale rather than presented as current. A missing artifact is reported as `not_found`; an artifact with no supported finding bundle is reported as `no_typed_findings`. Unsupported finding-bundle schema versions are not interpreted.

Finding records preserve their type, confidence, evidence references, validation status, limitations, and source links. The dashboard does not turn path overlap into causation or generate new diagnoses. It requires watcher report schema 1.2 or later and finding-bundle schema 1.0; older report schemas, unsupported bundle versions, malformed bundle shapes, and malformed individual finding records are reported as unsupported/invalid/partial coverage, not silently treated as an empty findings set. Findings with evidence references that do not resolve inside the bundle are not displayed.

## Authorization and privacy

- The repository allowlist is required. No default owner, wildcard, fork enumeration, or automatic discovery is used.
- Only repositories confirmed public are included. Private or visibility-unknown targets are skipped without exposing their names in the public report.
- Use `DASHBOARD_GITHUB_TOKEN` for cross-repository access. It should be a fine-grained read-only token limited to the explicitly allowed public repositories, with Actions, Issues, and Pull Requests read access. The workflow's `GITHUB_TOKEN` is a fallback for the current repository.
- The collector does not create issues, comments, pull requests, branches, or commits in target repositories.
- Artifact ZIPs are downloaded with compressed, entry-count, per-entry, total-uncompressed, and JSON-size limits. The watcher report is read in memory without extracting archive paths to disk.
- The generated JSON, Markdown, and self-contained HTML are uploaded as a 30-day workflow artifact. The dashboard is not automatically published to GitHub Pages or another hosting service.

## Budgets

Defaults: 500 API request attempts, 200 total pages, 20 repositories, and 300 seconds elapsed time. The shared API layer honors GitHub primary and secondary rate-limit guidance and counts retries against the request budget. Workflow-dispatch inputs can lower or raise these limits.

## Running it

Open Actions → Engineering Dashboard → Run workflow. Supply an explicit comma-separated public repository allowlist. The run produces:

- `engineering-dashboard.json` — structured category coverage and source records
- `engineering-dashboard.md` — compact summary
- `engineering-dashboard.html` — self-contained static dashboard

The artifact is the output; no hosted dashboard or background schedule is created.
