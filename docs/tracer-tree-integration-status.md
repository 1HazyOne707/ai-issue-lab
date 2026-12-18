# Tracer Tree integration boundary

**Status:** VERIFIED IN INSPECTED SOURCE  
**Inspected branch:** `integration/ai-issue-lab-current`  
**Inspected base commit:** `64cf00ce8b67618d8c0ed386efe7f62c127a3e93`  
**Recorded:** 2026-12-18  
**Change type:** documentation/file metadata only; no runtime behavior changed.

## Finding

The inspected AI Issue Lab CI failure-investigation path does not contain a Tracer Tree runtime-event adapter or importer. The existing test-to-source trace is static AST analysis.

## Existing responsibilities

| File | Verified responsibility | Boundary |
|---|---|---|
| `scripts/code_intelligence.py` | `trace_test_to_source()` statically follows supported test assertions and same-module call relationships. | Explicitly reports `execution: not_executed`; no runtime event capture. |
| `scripts/watch_repositories.py` | Extracts failed pytest/unittest records, verifies test identities against the failed commit, retrieves source context, and stores static results in `incident.test_source_traces`. | Calls the static tracer; no Tracer Tree event import or runtime-to-test association found in this path. |
| `scripts/evidence.py` | `build_incident_findings()` creates source-linked observations from workflow runs, jobs, and source contexts. | Does not currently consume `incident.test_source_traces` or runtime trace events. |
| `scripts/attribution.py` | Ranks regression candidates by changed-file, symbol, and line overlap. | Static correlation only; it does not establish causation or provide runtime traces. |
| `tests/test_failure_tracing.py` | Exercises failed-test extraction, source verification, and static test-to-source tracing. | These tests do not validate Tracer Tree or runtime event collection. |
| `README.md` | Describes the current CI source investigation and test-to-source behavior. | Updated to link to this scoped status record. |

## What is not established

- Whether another branch, unpushed local checkout, or uninspected file contains a Tracer Tree adapter.
- Whether any historical Tracer Tree adapter was previously tested or used outside this inspected path.
- Whether Coverage.py, pytest-cov, FauxPy, or PyTCTracer are already present in uninspected branches or environments.
- Whether Tracer Tree can be reused or redistributed under an applicable license.

## Integration consequence

Do not describe the existing static AST trace as Tracer Tree integration or runtime tracing. Any future runtime-evidence work must be added as a distinct evidence source and must preserve the existing static trace as a separate evidence type. Test identity, commit identity, runtime event provenance, and collection limitations must remain explicit. No replacement of the existing static tracer is implied.

## Validation status

This commit changes only module docstrings/comments and documentation. No tests were run as part of this documentation-only update. The source behavior has not been modified or newly validated by this record.
