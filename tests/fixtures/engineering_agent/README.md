# Isolated engineering-agent repository fixtures

These directories are source trees served by the local fake GitHub API in the integration tests. They are not real Git repositories and are never pushed to GitHub as test repositories. The fixture API runs on loopback only, uses a dummy token, and records/controls all requests and mutation attempts.

- `repositories/fixture-owner/success`: public repository with healthy CI.
- `repositories/fixture-owner/failure`: public repository with a deterministic failed workflow and source-linked log evidence.
- `repositories/fixture-owner/partial`: public repository whose second comment page fails.
- `repositories/fixture-owner/private`: private repository, excluded from public dashboard output.
- `repositories/fixture-owner/denied`: public repository whose Actions endpoint returns a permission-denied response.
