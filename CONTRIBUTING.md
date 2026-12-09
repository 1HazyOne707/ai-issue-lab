# Contributing

Thanks for your interest in contributing. Please read this page before opening a pull request.

## How to contribute

1. Look for an open issue. Issues labelled `tier:1` and `good first issue` are the best place to start; `tier:2` issues are larger.
2. Comment on the issue to say you are working on it, so work is not duplicated.
3. Fork the repository, create a branch, and make a focused change.
4. Open a pull request that links the issue and describes how you tested the change.

First-time contributors' workflows need maintainer approval before they run, so CI results may appear after a short delay.

## Development and tests

Run `python -m unittest discover -s tests -v` from the repository root (Python 3.12). The same suite runs in GitHub Actions.

## Sign off your commits (DCO)

Every commit in an external pull request must carry a `Signed-off-by` line matching the commit author or committer. It certifies the [Developer Certificate of Origin](https://developercertificate.org/). Add it with:

```bash
git commit -s -m "your message"
```

To add sign-offs to commits you already made: `git rebase --signoff main`, then `git push --force-with-lease`. The `dco` check fails until every commit is signed off.

## Contribution terms

By submitting a contribution you (1) certify the Developer Certificate of Origin by signing off your commits, and (2) agree that your contribution is licensed under the Apache-2.0 License, the same license as this project.

As that license allows, the maintainer may modify, sublicense, and include contributions in other works, including proprietary ones, and may change, rewrite or remove any code at any time without further consent from the contributor. Contributing does not create any employment, partnership, ownership or access rights, and does not grant access to any private repository.

## AI-assisted contributions

AI assistance is welcome, including in this project's own development. You remain responsible for everything you submit:

- A human must have read and understood the change and be able to respond to review.
- Mention significant AI assistance in the pull request description.
- Fully automated submissions with no human review or follow-up will be closed.

## Reporting security issues

Do not open a public issue for a vulnerability. See [SECURITY.md](SECURITY.md).
