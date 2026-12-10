# Python module and dependency graph

The module graph is a deterministic, read-only analysis layer over the JSON output of
`scripts.repository_index`. It does not import or execute target repository modules.

## Build an index and graph

Run from the target repository root:

```bash
python -m scripts.repository_index . \\\n  --repository-id owner/repository \\\n  --revision <git-commit-sha> \\\n  --output /tmp/python-index.json
python -m scripts.module_graph /tmp/python-index.json \
  --repository-id owner/repository \
  --revision <git-commit-sha> \
  --third-party requests \
  --output /tmp/python-module-graph.json
```

Pass each known third-party import root explicitly with a repeated `--third-party`
argument. The graph classifies roots in `sys.stdlib_module_names` as standard
library. Other non-local imports that are not explicitly declared third-party remain
`external_or_missing_unknown`; the tool does not guess from the current environment.

The repository identity and revision are caller-supplied provenance. The graph
records both, along with the source index schema version and graph schema version.

## Graph contract

- Nodes represent parsed Python modules, regular packages, and namespace-package
  directories inferred from indexed descendants.
- Edges retain import kind, imported/local names, target symbol, source file and line,
  source-index resolution, graph resolution, and external classification.
- Absolute, relative, aliased, and supported submodule imports are resolved using
  repository index records. The index schema 1.2 records normalized definition/signature fingerprints and the full name in
  `imported_name` for `import a.b`; schemas 1.0 and 1.1 remain readable but may have
  less precise dotted-import targets.
- Duplicate module names remain ambiguous. Syntax-error modules and unresolved
  imports are not silently treated as valid local dependencies.
- Direct/transitive dependency and reverse-dependency sets are emitted in stable
  order. Strongly connected components and cycles are retained explicitly.
- Star imports are represented as edges, but exported-symbol expansion is not
  inferred; their presence marks coverage partial.
- Dynamic imports, runtime plugin loading, conditional import behavior, and
  execution-time dispatch are not analyzed.

## Revision comparison

Build a graph for each revision, then compare the newer index against the earlier
graph:

```bash
python -m scripts.module_graph after-index.json \
  --repository-id owner/repository \
  --revision <new-commit-sha> \
  --compare-to before-graph.json \
  --output /tmp/dependency-change.json
```

The comparison reports added and removed dependency edges and a candidate impact
set that includes changed source modules and their known dependents. It is a
static candidate set, not proof that every listed module is affected or that
unlisted runtime paths are unaffected.

## Coverage semantics

Graph coverage is partial when the source index is partial, any import remains
unresolved or ambiguous, or star-import expansion is unsupported. External imports
classified as standard library or explicitly known third-party are not repository
dependency edges. The graph never upgrades an unknown or incomplete source-index
result into certainty.
