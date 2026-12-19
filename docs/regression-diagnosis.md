# Controlled regression diagnosis

The watcher continues to rank correlated commits and report verified runtime observations. Neither implies causation. This opt-in command adds a distinct experimental diagnosis path for trusted Python unittest projects. It requires the actual original failing and repaired snapshots, exact test identities and historical exception signatures. It never edits the originals, fetches code or calls a model.

Run in an isolated, credential-free disposable environment, selecting all Python source and test dependencies explicitly:

```sh
python -m scripts.diagnose_regression \
  --failed-root /path/to/failed-snapshot --repaired-root /path/to/repaired-snapshot \
  --source-file scripts/build_triage.py --test-file tests/test_build_triage.py \
  --cases tests/fixtures/triage-regression-cases.json --output diagnosis.json
```

The command checks the original failure signature, the repaired baseline, and the two cross-combinations. When one group isolates the failure it independently applies each changed hunk from that group to the original failing snapshot. It reports passing hunks, all tested outcomes and hashes; an individual passing hunk demonstrates sufficiency under the selected conditions, not uniqueness or necessity. Unexpected outcomes remain inconclusive. It does not automatically select historical revisions, run arbitrary monitored code, support other test runners or generate patches.

## Real regression validation

Original run [48684049196](https://github.com/1HazyOne707/ai-issue-lab/actions/runs/48684049196) failed on commit `ef10215a28e6a4f99da719cda0b3ec96120444fa`; repaired snapshot `a8815f8dfd7680abf259b0288893916e36ae79c4`. Prior Tracer Tree validation run [50413242710](https://github.com/1HazyOne707/ai-issue-lab/actions/runs/50413242710) verified 24 observed calls across the same two failures. The new workflow retrieves both unchanged historical snapshots by Git revision, runs the differential experiment and uploads its report.

Expected evidence from the real replay:

- The closing-reference failure is implementation-dependent. The isolated hunk at scripts/build_triage.py lines 14–15 changes over-escaped regex boundary/whitespace tokens into the intended regex escapes.
- The unresolved-linked-issue failure is test-fixture-dependent. The isolated insertion in the repaired test at line 124 removes the already-resolved linked issue from the fixture, so the test actually exercises an unresolved link. It is not evidence of a production implementation defect.

This is an opt-in diagnosis command, not autonomous watcher execution. No external model or agent.
