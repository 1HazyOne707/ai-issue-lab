# CI failure evidence collector

The collector produces a bounded, redacted, read-only evidence packet for one
GitHub Actions workflow run in this repository. It does not diagnose root cause,
compare revisions, execute the failed workflow, send notifications, or mutate
issues and pull requests.

## Run it

From **Actions → CI Failure Evidence → Run workflow** on the `main` branch,
supply the failed workflow run ID. The workflow derives the repository from
`GITHUB_REPOSITORY`; it does not accept an arbitrary owner or repository from
shell-interpolated inputs.

The workflow first runs the complete repository unittest suite. Only after that
passes does the collection job use the repository-scoped `GITHUB_TOKEN` with
read-only `actions: read` permission to retrieve the selected run's metadata,
jobs, and failed-job log archives. The resulting JSON and Markdown files are
added to the workflow summary and uploaded as a 30-day artifact.

## Evidence packet

Schema version `1.0` records:

- Repository, workflow run ID/URL, head SHA, branch, event, attempt, and run metadata.
- Failed job and step identities, conclusions, and timestamps.
- Bounded excerpts around explicit error markers, with source line numbers and
  original log-entry names.
- Archive byte/count limits, decompressed-size limits, excerpt/report limits,
  job enumeration completeness, and missing/rejected log states.
- Redaction status, and explicit `diagnosis: not_performed` /
  `cause_claims: []` fields.

The collector selects only explicit failed/interrupted conclusions. Neutral and
skipped steps are not failures. Startup failures are retained. A missing or
rejected log archive does not discard the associated job metadata; it marks the
packet partial.

## Resource and security boundaries

Default limits are 10 MiB compressed archive, 100 ZIP entries, 2 MiB per
uncompressed entry, 10 MiB total uncompressed data, 12 KiB per excerpt, 2 MiB
per packet, and 500 jobs. ZIP entries are read as bounded streams and are never
extracted to disk. Log text and all string-valued metadata are redacted before
the packet is serialized. Redaction covers configured secrets, common GitHub
and AWS key forms, bearer credentials, key/value secret fields, and PEM private
key blocks.

The workflow can only be manually dispatched from `main` and targets this
repository. Its token is read-only for Actions data. Artifacts and workflow
summaries are repository-visible; do not configure the collector to publish
private repository logs here. Configure optional repository secret
`CI_REDACT_SECRETS` as newline-separated additional secret values when needed.

This is a collection/provenance capability, not a cause classifier. The next
distinct tasks are revision/changed-file correlation (#10) and evidence-led
cause-candidate evaluation (#38). Neither is silently inferred by this packet.
