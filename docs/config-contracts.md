# Python configuration and interface contracts

`scripts/config_contracts.py` parses the repository index, Python AST, and a
bounded set of text configuration formats. It does not import application
modules, execute configuration code, or load application settings through the
application runtime.

## Build the inventory

```bash
python -m scripts.repository_index . \\\n  --repository-id owner/repository \\\n  --revision <git-commit-sha> \\\n  --output /tmp/python-index.json
python -m scripts.config_contracts /tmp/python-index.json . \
  --repository-id owner/repository \
  --revision <git-commit-sha> \
  --output /tmp/python-contracts.json
```

The source checkout must match the supplied index revision. The result records
repository identity, revision, source locations, confidence, and partial
coverage.

## Configuration sources

Supported sources:

- JSON
- TOML
- INI and CFG
- `.env` and `.env.*` dotenv files
- Python literal dictionary assignments

The analyzer recognizes literal `os.getenv`, `os.environ.get`, and
`os.environ["KEY"]` reads; ConfigParser `read` / `get` patterns; nested
literal-key access through a variable bound to `json.load(open(...))` or
`tomllib.load(open(...))`; and nested reads from Python literal dictionaries.

Dynamic key construction, unsupported loaders, unresolved file paths, and
unmatched keys remain unknown. YAML/YML files are inventoried as unsupported;
no YAML parser is invoked. Runtime environment variables are not inspected.

Configuration values are never emitted. The output includes value type and a
SHA-256 fingerprint for supported literal values; dotenv values are fully
redacted without a fingerprint.

## Types, schemas, and interfaces

The source index records function parameter and return annotations, class
annotations, Protocol declarations, abstract methods/classes, dataclasses,
TypedDicts, Pydantic-style `BaseModel` subclasses, and `Schema` subclasses.
Structural Protocol and abstract-subclass implementation relationships are
reported as candidates.

Call-shape comparisons use indexed static call candidates and declared
signatures. They report candidate missing/extra argument conditions with call
and definition source references. They do not prove runtime dispatch or type
compatibility, and a reported mismatch is not a confirmed defect.

## Coverage and limitations

- Alias-heavy imports, dynamically constructed configuration keys, arbitrary
  loader wrappers, reflection, dynamic dispatch, and runtime configuration
  mutation remain unresolved or partial.
- Protocol implementation checks are structural method-name candidates, not
  proof of behavioral conformance.
- Signature checks cover argument shape; they do not perform full static type
  checking, overload resolution, or return-type compatibility.
- Config file key line locations are source-text candidates for formats without
  parser-provided source spans.
- All findings retain source locations and confidence classes. Unknown evidence
  is not promoted to a verified contract or defect.
