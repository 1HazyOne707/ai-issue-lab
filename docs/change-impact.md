# Revision-aware change-impact analysis

`scripts/change_impact.py` compares two repository-index snapshots. Each
snapshot should be generated from the exact source revision it represents:

```bash
python -m scripts.repository_index . \
  --repository-id owner/repository \
  --revision <exact-git-commit-sha> \
  --output /tmp/before-index.json
```

Repeat against the second checkout and its exact commit SHA. The index schema is
1.2 and adds:

- A normalized definition fingerprint for classes/functions.
- A signature string and signature fingerprint.
- Parent qualified-name metadata.
- Optional embedded repository ID and revision (the CLI requires both together
  when either is supplied).

Then compare the snapshots:

```bash
python -m scripts.change_impact /tmp/before-index.json /tmp/after-index.json \
  --repository-id owner/repository \
  --before-revision <before-commit-sha> \
  --after-revision <after-commit-sha> \
  --output /tmp/change-impact.json
```

Optional module-graph snapshots can be supplied with
`--before-module-graph` and `--after-module-graph`. Optional test-to-symbol
relationships can be supplied with `--test-relationships`; each record uses a
`symbol_id`, `test_path`, and optional `test_symbol_id` / `certainty`.
Without that evidence, test impact is reported as unavailable. Test filenames
are never used to infer coverage.

## Symbol classification

- Same qualified identity and changed definition fingerprint: changed symbol.
- Signature fingerprint difference: separately reported signature change.
- Same definition fingerprint with changed source location: relocated symbol.
- Unique matching fingerprints across unmatched records: rename/relocation
  candidate.
- Duplicate identities or missing fingerprints: ambiguous/unknown.
- Remaining unmatched records: added or removed symbols.

Fingerprint matches are candidates, not proof of semantic identity. AST
fingerprints do not capture runtime behavior or comments.

## Impact analysis

Direct symbol callers are identified from indexed call candidates. Transitive
candidate callers are traversed through the reverse call graph. Direct and
transitive module dependents are derived from resolved import/dependency edges.
Traversal is cycle-safe.

Ambiguous and unresolved calls/imports remain candidate or unknown. The result
separates changed modules, direct dependent modules, transitive candidate
modules, direct symbol callers, transitive candidate callers, and unknown
impact. Added/removed files are reported separately so unrelated file changes
do not become invented symbol changes.

## Provenance and limitations

The caller must supply repository identity and two distinct exact revision
identifiers. Embedded index identities/revisions are checked when present;
missing metadata is explicitly reported and makes coverage partial, while a
mismatch is rejected. Module-graph identities and revisions are checked.

The analyzer consumes source-index records only. It does not fetch Git history,
checkout revisions, execute code, infer test coverage from filenames, or modify
the repository. Direct/transitive impact is static candidate evidence, not proof
that a changed symbol executes or that a dependent will fail.
