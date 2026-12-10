# Python data-flow analysis

`scripts/data_flow.py` consumes a repository-index JSON file and the matching
source checkout. It also consumes the control-flow graph contract from
`scripts.control_flow`. All parsing is AST-only; target modules are never
imported or executed.

## Build a data-flow graph

```bash
python -m scripts.repository_index . \\\n  --repository-id owner/repository \\\n  --revision <git-commit-sha> \\\n  --output /tmp/python-index.json
python -m scripts.data_flow /tmp/python-index.json . \
  --repository-id owner/repository \
  --revision <git-commit-sha> \
  --output /tmp/python-data-flow.json
```

The source checkout must match the index revision. Repository identity and
revision are recorded in the output. Nodes and edges carry source locations.
The output includes the source-index and control-flow schema versions.

## Supported relationships

- Function parameters, local reads, assignments, reassignment, and explicit or
  implicit return values.
- Tuple/list unpacking when the source and target shapes are statically aligned;
  other unpacking is represented as unknown.
- Branch and loop joins. A variable that may be absent on one path receives an
  explicit unknown path input. Loop analysis is a bounded one-pass structural
  approximation, not a fixed-point runtime analysis.
- Simple named-object attributes such as `self.value` when the same attribute
  has a statically tracked assignment in the function.
- Nested function closure reads, labeled as candidate relationships.
- Statically indexed call argument-to-parameter and return-to-call-result links.
  These remain candidate edges, including unique static call candidates; they
  are not proof of runtime dispatch.
- Bounded forward, backward, and bidirectional slices selected by node ID,
  function symbol ID, or source path and line.

## Uncertainty and unsupported behavior

Ambiguous calls produce candidate edges to the indexed candidate definitions.
Unresolved calls produce unknown flow rather than guessed callee links.
Dynamic attribute access, reflection, complex aliasing, star-argument mapping,
unresolved names, unsupported assignment targets, and unsupported expressions
remain unknown or partial. Closure relationships are candidates because
rebinding and runtime scope behavior are not executed.

The graph does not perform general points-to analysis, interprocedural fixed-point
iteration, path-sensitive symbolic execution, or runtime taint tracking. Branch
and loop joins preserve alternatives but do not prove which path executes.

## Limits and slices

Default limits are 5,000 nodes per function and 2,000 functions. Exceeding a
limit marks coverage partial. Example bounded slice:

```bash
python -m scripts.data_flow /tmp/python-index.json . \
  --repository-id owner/repository \
  --revision <git-commit-sha> \
  --slice-symbol <repository-index-symbol-id> \
  --direction both \
  --max-depth 8 \
  --max-slice-nodes 500
```

A slice reports whether its depth or node budget truncated traversal. It preserves
edge certainty labels; it does not turn candidate or unknown relationships into
definite ones.
