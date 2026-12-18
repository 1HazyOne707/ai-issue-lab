# Tracer Tree CI instrumentation

**Status:** OPT-IN PRODUCER INTEGRATION DOCUMENTED; NO TARGET WORKFLOW MODIFIED  
**Consumer:** AI Issue Lab repository watcher  
**Artifact name prefix:** `tracer-tree-runtime-`  
**Runtime schema:** `1.1`

AI Issue Lab can consume Tracer Tree runtime logs only when a monitored repository explicitly instruments its pytest run and uploads the logs as an Actions artifact. This does not execute monitored repository code inside AI Issue Lab.

## Producer workflow setup

The Tracer Tree pytest plugin is in draft PR [1HazyOne707/tracer-tree#29](https://github.com/1HazyOne707/tracer-tree/pull/29). It is not merged. After reviewing that PR, pin the checkout to the approved immutable Tracer Tree commit SHA; do not use a moving branch reference.

Add a Tracer Tree checkout before the existing pytest step:

```yaml
- name: Check out Tracer Tree
  uses: actions/checkout@v4
  with:
    repository: 1HazyOne707/tracer-tree
    ref: <approved-tracer-tree-commit-sha>
    path: .tracer-tree
```

Replace the existing pytest invocation with the plugin-enabled invocation. Keep the repository's existing pytest arguments:

```yaml
- name: Run pytest with Tracer Tree
  env:
    PYTHONPATH: ${{ github.workspace }}/.tracer-tree
    TRACER_TREE_LOG_DIR: ${{ runner.temp }}/tracer-tree-logs
    TRACER_TREE_PROJECT: ${{ github.repository }}
  run: python -m pytest -p tracer_pytest_plugin
```

Upload the trace even when pytest fails:

```yaml
- name: Upload Tracer Tree runtime trace
  if: always()
  uses: actions/upload-artifact@v4
  with:
    name: tracer-tree-runtime-${{ github.run_id }}-${{ github.job }}-${{ strategy.job-index }}
    path: ${{ runner.temp }}/tracer-tree-logs/*.jsonl
    if-no-files-found: ignore
    retention-days: 7
```

For non-matrix jobs, use a stable unique suffix in place of `strategy.job-index`. Artifact names must start with `tracer-tree-runtime-`. Do not run the test suite a second time just to collect traces.

## Consumer behavior

The AI Issue Lab watcher:

1. Extracts failed pytest node IDs from the exact workflow run's logs.
2. Lists artifacts attached to that same run and selects only the Tracer Tree name prefix.
3. Downloads bounded ZIP artifacts without executing their contents.
4. Requires schema version `1.1` and a `ci_run_context` matching repository, commit SHA, run ID, event and run attempt. Legacy 1.0 traces are not promoted because cross-test attribution was ambiguous.
5. Verifies the PR head SHA against the workflow run, then corroborates the tested SHA (which can be a synthetic PR merge commit) and artifact upload ID using the exact failed job log. If that checkout/upload evidence is absent or ambiguous, the runtime artifact is not promoted.
6. Requires the exact failed pytest node ID to have both start/end records and a recorded `failed` outcome.
7. Retains only source paths inside the recorded CI workspace, converts them to repository-relative paths, and keeps function-call metadata. Instrumentation checkout calls are excluded; call and parent references are namespaced by artifact and log. Only calls inside the matching failed execution are retained.
8. Adds the result to structured evidence as an observation. It explicitly does not claim that a recorded function caused the failure.

If the artifact is absent, expired, malformed, too large, missing provenance, or mismatched to the run/commit/test, the watcher reports the corresponding unavailable/partial/rejected status and does not promote those events as verified runtime evidence.

The watcher uses its existing GitHub Actions read access. For cross-repository or private-repository artifacts, the configured `WATCHER_GITHUB_TOKEN` must have Actions read access to that repository. No new token is embedded in the workflow or source.

## Privacy and limitations

- Pytest plugin mode suppresses argument and return previews.
- Logs still contain function names, source paths, import names, and filesystem paths. Artifacts are potentially sensitive; keep access restricted and retention short.
- The trace records function calls, not every executed line or branch.
- Runtime correlation shows which functions were observed during a failing test. It is not causal proof.
- The plugin disables automatic subprocess tracing. Child processes are not included unless separately instrumented.
- The Tracer Tree repository currently has no selected license. This setup is for repositories you control and have rights to instrument; do not redistribute the code or offer it to third parties until its licensing is resolved.

## Current rollout state

- Tracer Tree producer: draft PR #29; CI passed on Python 3.11, 3.12 and 3.13 at the PR head commit recorded in that PR.
- AI Issue Lab consumer: implementation and parser tests are on `audit/tracer-tree-evidence-boundary`.
- No monitored repository workflow has been modified by this change.
- A prior controlled end-to-end run retrieved a legacy 1.0 artifact; it is not proof of diagnosis. The new 1.1 evidence gate requires independent job-log corroboration.
