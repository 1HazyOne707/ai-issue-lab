# AI Issue Lab

A GitHub Actions project for evidence-linked issue analysis and repository activity monitoring.

## What it does

### Issue Analyzer

The Issue Analyzer workflow accepts an owner, repository, and issue number. It then:

1. Fetches issue metadata and the complete issue body.
2. Retrieves all issue comments using paginated GitHub API requests.
3. Extracts Markdown sections, proposed-work bullets, and acceptance criteria.
4. Summarizes discussion activity (comment count, commenters, and timestamps).
5. Writes `report.json` and `report.md`, retaining the source URLs and original issue/comment text.
6. Uploads both files as a downloadable GitHub Actions artifact.
7. Compares a bounded sample of recent repository issues, identifies shared-term relationship candidates with source links, excludes pull requests from issue candidates, and marks partial comparison coverage explicitly.

The baseline analyzer is deterministic and does not require an external LLM or API. Its report distinguishes extracted source material from derived counts and metadata; it does not invent technical conclusions or modify the issue.

### Repository Watcher

The Repository Watcher runs every five minutes and can also be started manually from **Actions → Repository Watcher**. It discovers non-archived **public** repositories owned by the selected GitHub account and collects:

- Issue and pull-request updates
- Issue comments
- Pull-request reviews and inline review comments
- Failed GitHub Actions workflow runs (paginated until the scan window is covered; a safety-limit warning is recorded if coverage remains incomplete)

Each scan writes `watch-report.json` and `watch-report.md`, listing the exact repositories scanned and including source URLs and any repository/API collection errors. For CI failures, the watcher retrieves failed job logs, source locations, complete bounded Python test/fixture scopes, changed production implementation scopes reachable from the failing tests, and a commit comparison. When a branch has no prior successful workflow run, it attempts to use the associated pull request base as the comparison point and records that basis explicitly. These contexts are syntax-only evidence; the watcher does not execute repository code or claim a root cause. The report is attached to the workflow run and added to its summary.

The watcher stores per-repository checkpoints and event-deduplication keys on the dedicated `watcher-state` branch. The first scan uses a 24-hour lookback; later scans overlap the previous checkpoint by five minutes to avoid missing events at scan boundaries. Incomplete repository scans do not advance that repository's checkpoint.

This repository is public, so the hosted watcher deliberately excludes private repositories: reports can contain issue titles, comments, and review text, and must not publish private project content as public workflow artifacts. Private-repository activity is not included in public workflow artifacts.

For an explicitly selected private repository, the watcher has a separate `--private-local` mode for local operator use only. It refuses to run in GitHub Actions, requires an explicit `--repositories owner/repo` allowlist, and requires absolute state/report paths outside this repository. The report directory must be inside the state directory; directories are restricted to mode `0700` and generated files to `0600`. Example:

```bash
GITHUB_TOKEN="$GITHUB_TOKEN" python3 -m scripts.watch_repositories \
  --owner OWNER \
  --repositories OWNER/private-repo \
  --private-local \
  --state-file "$HOME/private-ai-issue-lab/watcher-state.json" \
  --output-dir "$HOME/private-ai-issue-lab/reports"
```

Do not upload or publish the resulting local reports.

### Local checkout audit

`scripts/audit_local_checkouts.py` is a read-only Mac-side companion for local repository freshness. It discovers all non-fork repositories owned by the authenticated `gh` account, then reports checkout presence, branch and HEAD, upstream tracking state, working-tree change counts, and comparisons against remote default/same-name branches using local Git objects or GitHub's read-only compare API.

Run it from this repository:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 scripts/audit_local_checkouts.py --root "$HOME/GitHub"
```

The report is emitted to stdout only. The collector does not fetch, pull, push, checkout, reset, stash, clean, commit, or write a report file. Git remote-tracking comparisons use the refs already present locally and are explicitly marked as potentially stale; remote branch heads are queried read-only through `gh`. If the local commit is not available to GitHub's compare API or a comparison cannot be completed, the result is reported as unknown rather than guessed. The output can contain private repository names and local worktree state: keep it on the Mac and do not upload or publish it. This command is currently operator-run; no Mac background schedule has been installed.

For cross-repository Actions-run visibility, add a fine-grained repository secret named `WATCHER_GITHUB_TOKEN`, scoped to the public repositories being monitored with read access to Issues, Pull requests, and Actions. Without it, the workflow falls back to its repository-scoped `GITHUB_TOKEN`; the report will flag cross-repository Actions endpoints that token cannot read. The workflow's own token can write only the watcher checkpoint branch in this repository.

The initial watcher publishes reports and workflow summaries; it does not yet send direct messages or modify issues, pull requests, labels, or repository settings.

### Python repository index and dependency graph

The deterministic Python repository index parses source with the standard-library AST and never imports or executes target modules. Schema 1.2 records modules, definitions, imports, static call candidates, source locations, unresolved/ambiguous outcomes, partial-coverage/resource-limit metadata, and normalized definition/signature fingerprints for revision comparison. Supply `--repository-id` and `--revision` together to embed exact snapshot identity.

The module graph consumes that versioned index and records repository-local module/package dependencies, standard-library and explicitly identified third-party imports, unresolved/ambiguous edges, namespace packages, dependency cycles, and direct/transitive dependency and reverse-dependency sets. It can compare graph snapshots from two revisions and report candidate impact modules. Repository identity and revision are explicit inputs; unknown imports and unsupported patterns remain visible as incomplete coverage.

See [the module graph contract](docs/module-graph.md) for the schema, CLI examples, and supported/unsupported cases. This is static evidence, not runtime dependency proof.

### Multi-language repository intelligence

The adapter contract combines the Python AST index with a narrowly scoped GitHub Actions workflow YAML adapter. Repository tree evidence showed Python source plus five workflow YAML files, but no additional general-purpose source language. The YAML adapter records jobs, steps, dependencies, actions, and literal Python script invocations while preserving run commands as opaque text.

See [the language-adapter contract](docs/language-adapters.md) for the supported YAML subset, versioning, coverage, and exclusions. Each language adapter reports coverage independently.

### Revision-aware change-impact analysis

The revision-paired analyzer compares two exact repository-index snapshots, classifies symbol additions/removals/changes and unique rename/relocation candidates, and traces direct/transitive candidate impact through module dependencies and indexed call chains. Missing revisions, ambiguous references, and incomplete indexes remain explicit. Test impact is included only when a symbol-to-test relationship source is supplied.

See [the change-impact contract](docs/change-impact.md) for snapshot generation, CLI usage, and limitations.

### Python control-flow analysis

The deterministic control-flow skill builds per-function AST graphs from the repository index and the matching source revision. It represents branches, loops, returns, raises, exception handlers, `else` and `finally` paths, and source locations on every node and edge. `assert` has explicit pass/failure paths. Potential exception edges are explicitly marked as possibilities, not runtime proof. Nested functions receive separate graphs; unsupported AST statements and partial source coverage remain visible. The edge-provenance contract is versioned as schema 1.1.

See [the control-flow contract](docs/control-flow.md) for invocation, supported constructs, and limitations. This analysis does not execute target code or claim runtime reachability.

### Python data-flow analysis

The deterministic data-flow skill traces supported local assignments, reads, parameters, returns, branch/loop joins, selected attributes, closure reads, and candidate interprocedural call relationships. It supports bounded forward/backward slices by node, symbol, or source location. Ambiguous and dynamic paths remain candidate or unknown; it does not claim runtime taint or dispatch proof.

See [the data-flow contract](docs/data-flow.md) for invocation, limits, provenance, and unsupported cases. The analyzer consumes repository-index and control-flow identities and never executes target code.

### Python configuration and interface contracts

The deterministic contract analyzer inventories supported configuration sources, traces literal keys to consumers, indexes declared annotations/schemas/interfaces, and compares statically resolved call shapes with declared signatures. Dynamic configuration and ambiguous behavior remain unknown or candidate. Configuration values are not exposed, and no application code is executed.

See [the configuration and interface contract](docs/config-contracts.md) for supported formats, CLI usage, provenance, and limitations.

### CI source investigation

For a failed Actions run, the watcher now attempts to:

1. Identify the previous successful run of the same workflow and branch.
2. Compare that successful commit with the failed commit and include bounded, redacted diff hunks and changed-file links.
3. Extract common Python and JavaScript/TypeScript file-and-line references from failed-step logs.
4. Retrieve bounded source context at the exact failed commit, rejecting paths that cannot be normalized inside the repository.
5. Parse referenced Python source with the standard-library AST to report enclosing classes/functions, imports, and calls in the innermost scope. Parsing is syntax-only; target code is never imported or executed.
6. Resolve exact pytest node IDs and Python `unittest` failure/error records from the failed job logs against the failed commit tree, verify the named tests in their source, and retain convention-matched test candidates as separate evidence.
7. Statically trace verified failing tests into changed production modules, compare changed AST symbols and relevant source lines, and rank regression-window commits by direct source/test overlap versus indirect timing overlap. This is correlation evidence only; the report does not claim that a candidate caused the failure.
8. Build structured findings with evidence IDs, source URLs, commit identity, collection time, content hashes, claim types, confidence rationale, and explicit assessment state. Missing or conflicting evidence remains unresolved rather than being promoted to a verified conclusion.

### Test-to-source failure tracing

For failed pytest node IDs present in collected logs, the watcher retrieves the test and traceback-referenced implementation source at the exact failed commit. It statically compares ordinary pytest assertions and `monkeypatch.setattr` targets with reachable same-module calls, and records the traceback failure site's attribute access and visible entrypoint argument bindings. This can expose a test double that does not intercept the called helper and the object passed to the failing function. The trace is static evidence only: it does not execute repository code or establish runtime causation. Missing test/source context and unsupported paths remain explicit.

This is evidence collection and deterministic Python source inspection, not an autonomous repair agent. Further capabilities must be built as independently validated deterministic skills using inspectable source, tests, runtime evidence, explicit rules, and structured knowledge. No LLM, chatbot, model provider, or model-backed reasoning service is part of the architecture. The watcher records unavailable or partial evidence instead of treating it as a diagnosis.

### Structured findings and evidence confidence

Each CI incident can include a machine-readable `findings` object with provenance-bearing evidence records and separately typed claims. Evidence records carry stable identifiers, source kind and URL, repository, commit (when available), collection time, and a content hash. Claims identify their type, supporting evidence IDs, confidence level and rationale, and assessment result. A direct observation is marked verified only when its referenced evidence is present and available. Missing, unavailable, stale, or explicitly contradictory evidence remains unresolved. Interpretations and recommendations are supported claim types, but the watcher does not automatically generate them. Confidence is qualitative and evidence-based, not a calibrated probability.

Regression attribution is a separate ranked correlation report. It distinguishes direct source/test path overlaps from indirect commits in the regression window. Indirect candidates receive no overlap score; test-only overlap is not proof of a production-code regression. The system explicitly does not establish causation.

## Run an issue analysis

1. Open the repository's **Actions** tab.
2. Select **Issue Analyzer** and choose **Run workflow**.
3. Enter the target issue's owner, repository name, and issue number.
4. Open the completed run and download the `issue-analysis-*` artifact.

The workflow token needs permission to read the target issue. The default `GITHUB_TOKEN` can read this repository and public GitHub issues; analyzing a private issue in another repository requires a separately configured token with access to that repository.

## Issue report structure

`report.json` contains:

- Issue metadata: title, state, author, labels, assignees, milestone, and timestamps
- Parsed body sections and their bullet items
- Proposed-work and acceptance-criteria lists extracted from matching headings
- Paginated comments in chronological order
- Activity counts and a traceability list linking every source body/comment to its GitHub URL

`report.md` presents the same evidence in a readable format. Both outputs preserve the original issue and comment text so conclusions can be checked against their sources.

## Development

Run the local test suite with:

```bash
python -m unittest discover -s tests -v
```

### End-to-end engineering scenarios

`tests/test_engineering_scenarios.py` creates disposable local Git repositories with a known-good commit and a known failing commit. It drives repository discovery, CI incident collection, commit comparison, failed-commit source retrieval, static source analysis, regression attribution, and test-candidate verification against deterministic GitHub API responses. Scenarios cover complete evidence, unavailable evidence with retry/checkpoint withholding, and repository permission denial. The harness uses temporary directories and local Git operations only; GitHub API calls are stubbed, and it does not contact GitHub or modify issues, pull requests, or published artifacts.

Run it independently with:

```bash
python -m unittest tests.test_engineering_scenarios -v
```

Pull requests and pushes that change the analyzer, watcher, tests, workflow, or README run the Issue Analyzer test job.

## PR Review Evidence Packet

The **PR Review Evidence Packet** workflow is available under **Actions → PR Review Evidence Packet**. Run it manually with a repository owner, repository name, and pull-request number. It collects PR metadata and base/head SHAs, paginated changed-file metadata and available patches, commits, explicitly linked closing-keyword issues and acceptance-criteria bullets, check runs, combined commit status, reviews, inline review comments, and PR discussion comments. The separate **Automatic PR Evidence Packet** workflow performs the same read-only collection when a pull request is opened, reopened, updated with new commits, or marked ready for review in this repository. It checks out the trusted base revision, not contributor code; it does not approve, comment, request changes, or merge.

The workflow uploads JSON and Markdown evidence artifacts and adds the Markdown packet to the Actions run summary. The collector is read-only: it does not check out or execute contributor code, run target-repository tests, post comments or reviews, approve, request changes, or merge.

### Evidence packet boundary

The PR Review Evidence Packet workflow is a deterministic, read-only collector. It gathers source-linked PR metadata, changed-file patches where available, commits, linked issues, CI results, reviews, and discussion. It does not send the packet to a chatbot, LLM, external reasoning API, or model provider, and it does not generate a semantic verdict. Any future analysis capability must be implemented as a separate deterministic skill with an inspectable contract, provenance, explicit limitations, and behavioral validation before it can be used by Tess.

The packet marks collection gaps rather than presenting incomplete evidence as complete. GitHub's pull-request-files API is capped at 300 files; GitHub may omit patches for binary or oversized files. The combined commit-status endpoint reports the latest status per context, not the complete status-event history. Only explicit closing-keyword references in the PR body are resolved; bare issue numbers are not treated as linked requirements.

The initial workflow is intended for public target repositories readable by the workflow token. Private cross-repository access is not enabled. The packet's assessment status remains not_performed: evidence collection is not a correctness, security, or quality verdict.

### Structured issue and pull-request triage

The deterministic triage builder consumes existing Issue Analyzer reports or PR Review Evidence Packets and emits a versioned JSON/Markdown triage record. It separates lifecycle classifications, evidence-linked recommendations, unresolved linked work, and actions actually applied. Labels are preserved without assuming their meaning; missing or incomplete evidence remains unknown. The triage step makes no GitHub API requests and does not assign, label, comment, close, approve, or merge.

See [the structured triage contract](docs/structured-triage.md) for the schema, supported classifications, recommendation rules, CLI usage, and limitations.


### Runtime-tracing integration status

**Verified on `integration/ai-issue-lab-current` at base commit `64cf00ce8b67618d8c0ed386efe7f62c127a3e93` (2026-12-18):** the inspected CI investigation path uses static AST/test-to-source tracing. No Tracer Tree runtime-event adapter or importer was found in that path. The existing `test_source_traces` are not currently consumed by `build_incident_findings`; regression attribution is a separate static overlap ranking and does not establish causation. This is a scoped source inspection, not proof that no such code exists anywhere else in the repository or in local/unpushed work.

See [the Tracer Tree integration boundary record](docs/tracer-tree-integration-status.md). This record describes current behavior only; it does not install dependencies or change runtime behavior.

## Tracer Tree runtime evidence (opt-in)

AI Issue Lab can consume test-scoped Tracer Tree runtime observations from GitHub Actions artifacts. This is separate from the existing static AST test-to-source analysis. The watcher validates repository, PR head SHA, workflow run/attempt and failed pytest node ID, and corroborates the tested commit SHA (which can be a PR merge commit) and artifact upload ID against the exact failed job log before adding observations to the evidence record. Instrumentation calls are excluded and process-local call identifiers are namespaced by artifact and log. Runtime calls are not treated as proof of causation.

- [Integration status and verified boundaries](docs/tracer-tree-integration-status.md)
- [How monitored repositories can upload runtime artifacts](docs/tracer-tree-ci-instrumentation.md)

The producer plugin is in draft [Tracer Tree PR #29](https://github.com/1HazyOne707/tracer-tree/pull/29). No monitored repository workflow is changed automatically; runtime evidence remains unavailable until a repository explicitly opts in.

### Native evidence-provider contract (read-only)

The deterministic provider adapter wraps existing local producer results without
collection, interpretation, network, execution or write authority. See
[the provider contract](docs/native-evidence-provider-contract.md) for current
producer shapes, legacy input compatibility and explicit limitations.
