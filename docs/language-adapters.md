# Versioned language adapters

`scripts/language_adapters.py` defines the shared adapter contract and combines
independent language-specific results. The current repository evidence supports
Python as the primary source language and GitHub Actions workflow YAML as a
configuration/orchestration format. The adapter does not invent support for
languages absent from the repository.

## Build a multi-language index

```bash
python -m scripts.language_adapters . \
  --repository-id owner/repository \
  --revision <exact-git-commit-sha> \
  --output /tmp/multilanguage-index.json
```

The result includes the Python AST index (schema 1.2), a GitHub Actions workflow
YAML adapter result, and source-backed cross-language references. Each language
has its own adapter version and coverage status. Partial YAML parsing does not
alter the Python adapter's coverage.

## Adapter contract

Each adapter declares:

- Language identifier and adapter version.
- File-discovery scope and resource limits.
- Supported parser/grammar version.
- Language-specific symbols or structured nodes.
- Dependency relationships and source locations.
- Unsupported syntax, unresolved references, parser errors, and coverage.
- A clear no-target-execution boundary.

Only equivalent concepts are normalized. Python functions/classes remain Python
symbols; GitHub Actions workflows, jobs, steps, job dependencies, and action
references remain workflow-specific nodes.

## GitHub Actions YAML subset

The adapter discovers only `.github/workflows/*.yml` and `.yaml` files. It
records workflow names and trigger event names, job IDs/names/runners, `needs`
dependencies, step IDs/names, `uses` references, and selected step fields.
Literal `run` block scalars are preserved as opaque shell text and are never
executed or interpreted.

It can identify literal local Python script invocations in a run block, such as
`python scripts/tool.py` or `python -m scripts.module`, and links a workflow
step to a Python file only when that file exists in the Python index.

This is not a general YAML parser. Anchors, aliases, tags, merge keys, arbitrary
YAML flow structures, unknown job/step fields, unresolved job dependencies,
dynamic action/script paths, and shell semantics remain explicit unsupported,
opaque, or unresolved evidence. No YAML parser dependency is downloaded.

## Validation and isolation

Behavioral fixtures cover jobs, steps, `needs`, action references, local Python
script links, unsupported YAML constructs, unresolved dependencies, no
execution, deterministic output, and the actual workflow files in this
repository. Each adapter retains independent coverage; the combined result is
partial if any adapter is partial, without hiding which adapter is responsible.
