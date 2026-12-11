# Native evidence-provider contract

Contract version: **1.0**  
Provider: `ai_issue_lab`  
Access: **read-only**  
Execution: deterministic adapters; no model reasoning, inference service, or collection side effects.

## Boundary

```text
Existing deterministic skills
  ├─ Repository Watcher finding bundle
  ├─ CI failure evidence packet
  ├─ Issue Analyzer report
  ├─ Pull-request evidence packet
  └─ Structured triage record
             │
             ▼
      provider_contract.adapt_result
             │
             ▼
   versioned provider-result envelope
             │
             ▼
       native Tess consumer
```

This first contract slice is an adapter boundary, not a new collector or a Tess integration. It wraps producer output and preserves the complete native object in `source_payload`. It does not rewrite producer evidence, resolve missing references, infer causality, upgrade native schemas, or claim a producer is complete when that producer did not report coverage.

## Capability discovery

Call `scripts.provider_contract.discover_capabilities()` to obtain the versioned capability manifest. The same manifest is published as `docs/provider-capabilities.json`.

The manifest identifies each supported input family, read-only status, deterministic execution, and the absence of model reasoning and write capabilities. It is a static registry, not runtime plugin discovery or proof that an upstream collector ran successfully.

## Supported native inputs

| Provider skill ID | Native discriminator | Native version |
|---|---|---|
| `repository_watcher.finding_bundle` | evidence + observations + interpretations + recommendations | 1.0 |
| `ci_failure_evidence.packet` | `packet_type=github_actions_failure_evidence` | 1.0 |
| `issue_analyzer.report` | `source` + `issue` | 1.1 |
| `pull_request_evidence.packet` | `packet_type=github_pull_request_evidence` | 1.0 |
| `structured_triage.record` | `record_type=github_work_item_triage` | 1.0 |

The adapter identifies the native format and retains its native schema version. Unknown formats fail closed with `ProviderContractError`.

## Result envelope

See `schemas/provider-result.schema.json` for the JSON Schema. Important fields:

- `contract_version`: envelope version, independent of native producer schema versions.
- `provider`: provider and skill identity/version.
- `identity.repository`: repository identity when present in the producer source.
- `identity.revision`: exact source revision fields supplied by the producer (for example PR base/head SHAs). Missing revisions remain absent.
- `identity.investigation_id`: deterministic and source-bound when repository, revision, or subject identity is available; otherwise null rather than inventing an investigation identity.
- `identity.result_id`: deterministic SHA-256-derived identifier that includes the complete native payload digest, so distinct outputs remain distinct.
- `collection.status`: `complete`, `partial`, `unavailable`, or `not_reported`. The adapter only normalizes explicit producer coverage; it does not infer success from empty error lists or nonempty data.
- `collection.collected_at`: producer `generated_at`, explicitly labeled as such. This is not represented as the time Tess consumed the result.
- `evidence_semantics`: explicitly states that the adapter did not interpret evidence or establish causality.
- `source_payload`: the full native producer object, unchanged.

The current schema deliberately leaves timestamps and repository/revision identity optional where native producers do not supply them. It does not manufacture an investigation timestamp or revision.

## Compatibility and failure behavior

- Contract version and native skill schema version are separate.
- Unsupported native formats fail closed; they are not silently treated as empty results.
- Missing source identity remains null/absent.
- Missing collection coverage becomes `not_reported`, not `complete`.
- PR packet completeness maps to complete/partial based only on its explicit boolean.
- Issue Analyzer coverage is mapped only when its collection status contains a recognized status.
- CI packet coverage uses an explicit recognized status or its explicit `partial` flag; otherwise it remains `not_reported`.
- Watcher finding bundles and triage records do not currently expose a common top-level collection status, so their adapter status remains `not_reported`.
- Native payload is retained to avoid lossy conversion and allow later version-specific consumers.

## Security and authority

The adapter has no network, filesystem, subprocess, GitHub mutation, or notification code. It accepts an already-collected JSON object and returns a new JSON-compatible object. It does not add write capabilities. Triage recommendations remain recommendations; they do not become actions or verified outcomes.

## Explicitly not established by this change

- Runtime discovery or negotiation with Tess.
- Tess-side schema validation, provenance retention, or state isolation.
- A real end-to-end Tess investigation.
- Uniform timestamp, repository identity, or revision availability across every producer.
- Compatibility with future producer schemas that have not been added to the registry and tests.
- Runtime correctness of upstream collectors.

Those require the native consumer boundary and a separate integration test with the actual Tess source/runtime.
