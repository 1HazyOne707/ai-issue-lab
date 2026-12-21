# Structured issue and pull-request triage

## Contract

`scripts/build_triage.py` consumes an existing JSON report from either:
- `scripts/analyze_issue.py` (Issue Analyzer report schema 1.0), or
- `scripts/build_pr_review_packet.py` (PR evidence packet schema 1.0).

It does not make GitHub API requests. It does not duplicate collection, execute repository code, or mutate GitHub.

## Run

```bash
python scripts/build_triage.py --input issue-report/report.json --output-dir triage-report
python scripts/build_triage.py --input pr-review-packet/pr-review-packet.json --output-dir triage-report
```

The command writes `triage.json` and `triage.md`.

## Schema 1.0

Every record includes:
- `schema_version`, deterministic `triage_id`, and `record_type`
- repository and source URL
- item type, lifecycle, supported classification, and source attributes
- `classification_evidence_refs`
- recommendations with a stable rule identifier, action, rationale, numeric rule-match confidence, evidence references, limitations, and `action_applied: false`
- `actions_applied: []` and `action_status: recommendations_only`
- linked-work records with explicit relationship type and collected/unresolved target state
- source evidence records and coverage metadata

Confidence describes how directly the deterministic rule matches the cited evidence. It is not a probability that the recommendation will succeed.

## Supported classifications

| Input | Classification | Deterministic condition |
|---|---|---|
| Issue | `closed` | Issue state is closed |
| Issue | `open_unassigned` | Issue state is open and collected assignee list is empty |
| Issue | `open_assigned` | Issue state is open and at least one assignee is present |
| Issue | `unknown` | Required lifecycle evidence is absent or unsupported |
| Pull request | `merged` | Merged flag is true |
| Pull request | `closed_unmerged` | State is closed and merged flag is not true |
| Pull request | `draft` | State is open and draft flag is true |
| Pull request | `open_for_review` | State is open and draft flag is false |
| Pull request | `unknown` | Lifecycle evidence is absent or unsupported |

## Recommendation rules

- Open unassigned issues may receive `consider_assigning_an_owner`. This does not infer who should own the issue.
- Open non-draft PRs with failing checks receive `investigate_failed_checks`; a failed check is not a diagnosis.
- Open non-draft PRs with a `CHANGES_REQUESTED` review receive `address_requested_review_changes`.
- Open non-draft PRs without a collected approval receive `request_or_complete_review`; missing approval evidence is not proof that no review occurred.
- Draft PRs receive `continue_draft_work_before_review`.
- Open or draft PRs with explicitly linked issues still open receive `track_open_linked_work`.

No priority or severity is inferred from label names. Labels are preserved verbatim and are not interpreted. No recommendation is emitted for unsupported or unknown states.

## Linked work and uncertainty

For issue reports, only explicit closing-keyword references in the issue body or comments are extracted. The Issue Analyzer does not resolve their targets, so their state is `not_collected`.

For PR packets, linked issues are used only when the PR collector resolved them. Collection errors are retained as `unresolved`, never treated as closed or absent.

CI failure is reported when a collected Check Run has a failing conclusion or a collected Commit Status has state `failure` or `error`. Collected pending evidence yields `pending` unless a failure is present. Success requires complete, nonempty, successful Check Runs and no non-success Commit Status items. Statuses-only success remains `unknown` because Combined Status is not full event history and does not establish complete check-run coverage. A failing Commit Status on an open non-draft PR triggers `investigate_failed_checks`, with the status evidence referenced; no failure cause or branch-protection policy is inferred.

## Side-effect boundary

The triage command only reads its input report and writes its two local output files. It does not call GitHub, assign users, apply labels, comment, close, approve, request changes, or merge. Recommendations remain separate from actions applied.
