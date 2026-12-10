# End-to-end fixture environment

This suite exercises the repository-discovery, issue-analysis, CI evidence, dashboard, authorization, and GitHub mutation paths against a disposable local HTTP server that implements a small deterministic subset of the GitHub REST API.

## Isolation

- Fixture repositories are source trees under `tests/fixtures/engineering_agent/repositories/`; they are not real Git repositories and are never created in a GitHub account.
- The fixture API binds to loopback on an ephemeral port and accepts only the dummy token `fixture-token`.
- Tests patch the API roots in the watcher, issue analyzer, and dashboard clients to the local server.
- No GitHub credentials, repository secrets, or production API endpoints are used.
- Temporary output directories use `TemporaryDirectory`; the HTTP server is shut down, its socket closed, and its thread joined during test cleanup.

## Deterministic scenarios

| Fixture | Behavior | Expected boundary |
|---|---|---|
| `success` | Public repository, issue/PR data, successful workflow run | Complete scan; checkpoint advances |
| `failure` | Failed workflow, failed job/step, bounded log ZIP, previous successful run, compare diff, source file and test tree | Source-linked evidence and typed finding bundle are produced |
| `partial` | First comments page succeeds; second page returns HTTP 500 | Partial records retained; checkpoint does not advance |
| `denied` | Actions endpoint returns HTTP 403 without rate-limit guidance | Permission error is not retried; checkpoint does not advance |
| `private` | Repository metadata marks it private | Excluded from discovery and public dashboard output |

The failure scenario is passed through the dashboard by packaging the actual watcher event as a fixture artifact. The dashboard must preserve finding validation, evidence references, source links, and cached-artifact freshness.

## Authorization and mutation boundaries

- Discovery is owner-scoped; explicit selection rejects repositories outside the configured owner.
- Private repositories are excluded from public outputs.
- Wrong credentials fail closed.
- Discovery, issue analysis, watcher scans, and dashboard collection are asserted to use GET requests only.
- The mutation helper is tested separately against the fixture server: dry-run produces no POST; an explicitly enabled, allowlisted fixture target accepts a comment; a different target is rejected. No mutation reaches GitHub.
- The fixture server records all requests and accepted/denied mutation attempts for assertions.

## Running

Run the isolated suite:

```bash
python -m unittest discover -s tests -p "test_end_to_end_environment.py" -v
```

The `End-to-End Fixture Environment` GitHub Actions workflow runs this suite on relevant pushes and pull requests. It needs no secrets and makes no outbound GitHub API calls.
