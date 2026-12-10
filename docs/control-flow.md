# Python control-flow analysis

`scripts/control_flow.py` consumes the versioned JSON output of
`scripts.repository_index` and the matching source checkout. It parses indexed
function bodies with Python's AST. It never imports or executes target modules.

## Build control-flow graphs

```bash
python -m scripts.repository_index . \\\n  --repository-id owner/repository \\\n  --revision <git-commit-sha> \\\n  --output /tmp/python-index.json
python -m scripts.control_flow /tmp/python-index.json . \
  --repository-id owner/repository \
  --revision <git-commit-sha> \
  --output /tmp/python-control-flow.json
```

The source checkout must correspond to the supplied repository-index revision.
Repository identity and revision are explicit provenance fields in the result.
Function graphs reuse stable symbol IDs from the repository index.

## Represented structure

- Function entry and exit.
- `if` / `elif` / `else` branches with true and false edges.
- `for`, `async for`, and `while` loop conditions, loop-body and loop-exhausted
  edges, plus distinct `break` and `continue` targets.
- Explicit `return` and `raise` statements.
- `try` bodies, `except` handlers, `else` paths, and `finally` execution paths.
  Abrupt transfers through a `finally` block are represented with explicit
  finalizer-entry nodes.
- `match` dispatch and case edges on Python versions that provide AST match nodes.
- `with` / `async with` body entry.
- Nested functions receive separate graphs; their bodies are not folded into the
  enclosing function's flow.

Every node carries repository-relative source path and line/column information.
Edges distinguish structural flow from potential exception flow.

## Coverage and limitations

Potential exception edges are conservative possibilities, not proof that a
statement raises or that a handler is reachable. Exception type matching,
runtime conditions, dynamic dispatch, generator suspension/resumption, and
execution-time reachability are not evaluated. `except*` (`TryStar`) is marked
unsupported/partial rather than treated as ordinary exception matching.
Unavailable source records remain visible in coverage metadata.

No target code is imported, evaluated, or executed. The output is static
control-flow evidence, not a runtime trace or a diagnosis.
