# Tracer Tree integration status

**Status:** OPT-IN CONSUMER HARDENED; SEE PR #64 FOR CURRENT CI  
**AI Issue Lab branch:** `audit/tracer-tree-evidence-boundary`  
**Integration base:** `integration/ai-issue-lab-current` at `64cf00ce8b67618d8c0ed386efe7f62c127a3e93`  
**Recorded:** 2026-12-18

## Verified original boundary

At the integration base, AI Issue Lab had static AST-based test-to-source tracing only. It did not collect runtime events or consume Tracer Tree artifacts. The static path remains in place and has not been replaced.

## Current implementation on this audit branch

| File | Responsibility | Evidence boundary |
|---|---|---|
| `scripts/code_intelligence.py` | Static test-to-source AST/call analysis. | Still reports `execution: not_executed`; it is not runtime tracing. |
| `scripts/watch_repositories.py` | Retrieves Tracer Tree artifacts attached to the exact failed Actions run and links them to failed pytest node IDs. | Requires exact run/commit identity, failed-job checkout and artifact-upload corroboration, and failed test matching; no artifact means no runtime evidence. |
| `scripts/runtime_evidence.py` | Parses bounded JSONL artifacts and validates schema, repository, PR head SHA, run/attempt, test start/end/outcome and workspace-confined repository-relative source paths on POSIX and Windows runners; retains the actual tested commit SHA separately. | Does not execute artifact contents; rejects mismatched or incomplete provenance. |
| `scripts/evidence.py` | Adds verified Tracer Tree function-call records as source-linked observations. | Claim text and provenance basis explicitly say execution association is not causation. |
| `scripts/attribution.py` | Ranks commits by changed-file/symbol/line overlap. | Still static correlation; runtime calls do not automatically become causal attribution. |
| `tests/test_failure_tracing.py` | Tests existing static failed-test extraction and AST tracing. | Does not test runtime tracing. |
| `tests/test_runtime_evidence.py` | Tests artifact parsing, provenance rejection, path containment, and run-scoped artifact retrieval. | Synthetic fixture tests; not a live GitHub artifact test. |
| `tests/test_evidence.py` | Tests verified runtime-observation promotion and refusal to promote partial artifacts. | Does not assert causation. |
| `.github/workflows/ci-tests.yml` | Runs the full test suite on pull requests and pushes to main. | Added as an isolated test workflow; does not alter the repository watcher workflow. |

## Producer dependency

Tracer Tree's opt-in pytest plugin is in draft [PR #29](https://github.com/1HazyOne707/tracer-tree/pull/29). It records pytest node IDs/outcomes, tags function-call events, suppresses argument/return previews, and emits GitHub Actions repository/commit/run provenance.

**Tracer Tree CI:** consult PR #29 for checks on its current head. The PR remains unmerged.

## How the complete path works

1. A monitored repository opts in by running pytest with `tracer_pytest_plugin`.
2. The job uploads a `tracer-tree-runtime-*` artifact even when pytest fails.
3. AI Issue Lab retrieves artifacts attached to that same workflow run.
4. It verifies repository, PR head SHA, run ID, run attempt, schema version and exact failed pytest node ID; the tested commit SHA must match the target checkout recorded in the exact failed job log, which also identifies the uploaded artifact. Missing or ambiguous corroboration is not promoted.
5. It converts only in-workspace function-call paths to repository-relative observations, excludes instrumentation, and namespaces call identities by artifact and log.
6. The existing evidence builder stores those observations separately from static AST traces and regression-candidate ranking.

See [the CI instrumentation instructions](tracer-tree-ci-instrumentation.md).

## Not yet verified

- Prior consumer CI passed; consult PR #64 for checks on the hardened head.
- No real monitored repository workflow has been instrumented.
- A controlled legacy 1.0 trace was retrieved from run 50392265494. It is not accepted as schema 1.1 evidence and did not establish diagnosis.
- Tracer Tree PR #29 is not merged; a monitored repository should not adopt the producer until its code is approved.
- Runtime function-call observations are not statement/branch coverage and do not prove the root cause.

## Change safety

All integration changes are on the separate audit branch. The existing integration branch and production watcher workflow were not modified. No monitored repository workflow was changed. The new artifact path is optional; absent artifacts leave the existing static investigation path intact.
