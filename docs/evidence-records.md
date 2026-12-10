# Evidence records and typed findings

The evidence-record model is a deterministic, versioned representation for findings that must remain traceable to their source. It is a data contract, not a reasoning service.

## Evidence record

Schema version 1.0 records:

- evidence_id: deterministic identifier for this evidence instance.
- kind: source category, such as a failed-workflow log source location.
- source: structured source reference (repository, URL, run/job/step, path, line, or equivalent).
- provenance: how the evidence was obtained.
- collected_at: timezone-aware ISO-8601 collection timestamp.
- observed_at: optional source observation timestamp, distinct from collection time.
- status: available, unavailable, redacted, truncated, stale, conflicting, or incomplete.
- content_digest: optional digest when a content identity is available; source content itself need not be copied into the record.

Evidence IDs are derived from canonicalized record fields. Repeating the same input produces the same ID. A later collection time produces a distinct evidence instance.

## Finding types

Findings are partitioned into three separate collections:

- observations: direct source observations and explicitly verified outcomes.
- interpretations: derived results and hypotheses.
- recommendations: proposed next actions.

Each finding records a stable ID, type, claim text, evidence references, confidence, creation time, and limitations. Confidence uses high, medium, low, or unknown plus a required rationale. It is ordinal and scoped; it is not a probability or causal score.

## Validation behavior

- Observations and derived results require resolvable evidence references.
- A verified outcome is rejected unless it has resolvable evidence, provenance, collection timestamps, available evidence status, and high confidence.
- Stale, conflicting, truncated, unavailable, redacted, or incomplete evidence remains explicitly represented. It cannot silently support a verified outcome.
- Interpretations with incomplete or conflicting evidence remain qualified; the evaluator does not promote them to verified facts.
- Recommendations without evidence remain qualified, not verified.
- Missing evidence references and unsupported definitive claims are rejected.
- Every evaluation carries causality_established=false; this schema does not infer causal relationships.

## Current integration

The Repository Watcher attaches evidence records to changed-file candidates when a failed-run log contains an exact repository-relative source path. It separates parsed log observations from the derived path-overlap interpretation and retains evidence references, collection time, confidence rationale, and limitations. Path overlap remains an investigation candidate, not proof of cause.

This model does not yet establish a repository-wide incident history, evidence freshness policy across separate runs, or calibrated statistical confidence. Those capabilities require their own source-backed requirements and validation.
