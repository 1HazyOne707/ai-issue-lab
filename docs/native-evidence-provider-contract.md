# Native evidence-provider contract

Envelope version **1.0**, provider implementation **1.1**. Local deterministic,
read-only JSON adapter; no model reasoning, inference service, collection,
network, filesystem, subprocess, GitHub mutation, or notification.

`scripts.provider_contract.adapt_result(native_object)` accepts already-collected
native JSON and returns the envelope in `schemas/provider-result.schema.json`.
`discover_capabilities()` returns the static manifest published as
`docs/provider-capabilities.json`. A registered input family is not evidence
that a producer is installed, ran successfully, or established causality.

| Skill ID | Native input | Supported native versions |
|---|---|---|
| repository_watcher.finding_bundle | Legacy evidence/observations/interpretations/recommendations; current exact evidence + claims from build_incident_findings; current watch-report events/errors/warnings/discovery_errors/repositories/owner/generated_at | Legacy 1.0, watcher 1.1, exact incident findings unversioned |
| ci_failure_evidence.packet | Legacy github_actions_failure_evidence packet | 1.0; reader retained, no standalone producer in current integration |
| issue_analyzer.report | source + issue | 1.0, legacy 1.1 |
| pull_request_evidence.packet | github_pull_request_evidence | 1.0 |
| structured_triage.record | github_work_item_triage | 1.0 |

Explicit packet/record discriminators must be recognized; conflicting
discriminators, malformed source/revision/identity fields, invalid provided
timezone timestamps, unsupported declared native versions and non-JSON data
fail closed. A missing native version remains null for legacy explicit marker
compatibility or the known unversioned incident findings. The adapter does not
upgrade native payloads.

## Identity, collection and evidence

Source repository/revision/subject fields are taken from explicit native
source data. A current watch report exposes a watcher run ID and a repository
only when exactly one was named. A current incident finding bundle exposes a
repository only when all available evidence records explicitly agree. Missing
or mixed identities remain absent; no run ID, attempt, revision or artifact is
inferred from a URL or event contents. Explicit run attempt and artifact ID
participate in investigation/result identity. If the producer omitted them,
they remain absent; distinct payload digests do not prove distinct attempts.

A strict canonical JSON snapshot and full SHA-256 digest bind the complete
native object. Caller mutation after adaptation and mutation of separate
coverage details do not alter that snapshot. This is JSON data, not an
immutable runtime object or a cryptographic authenticity assertion; downstream
consumers must verify the digest and trust boundary before using an envelope.

Only explicit recognized coverage is normalized. PR boolean complete true/false
maps complete/partial; absent/null/unrecognized values remain not_reported.
CI recognizes explicit status or partial=true. Issue Analyzer recognizes its
explicit collection status, not relationship counts. Current watcher reports
retain errors/warnings/discovery_errors, but those lists alone do not establish
a collection status. Incident findings and triage coverage remain unreported
unless the native contract explicitly states one of the recognized statuses.
Producer-generated timestamps must be timezone-aware; absent timestamps remain
null. No consumer time is fabricated.

Triage recommendations remain recommendations; source evidence is retained as
provided, not verified by the adapter. No actions are promoted, performed or
authorized. The original provider-contract tests remain unchanged.

## Verification boundaries

Current integration `7064b8736c3274b479dd7106f5e13e62355aec5d` is the tested
producer source tree. Main `01c7cb286aa9b4fac15768eb5874cc70c34f6dd7` differs
and has no current evidence.py; do not infer main runtime qualification.
No Tess integration, private runtime code, external decision authority,
live upstream collection or paid CI has been tested. Consumer validation,
provenance retention and independent full native Tess investigation remain
separate acceptance work.
