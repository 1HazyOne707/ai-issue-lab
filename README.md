# AI Issue Lab

A GitHub Actions project for evidence-linked issue analysis and repository activity monitoring.

## What it does

### Issue Analyzer

The Issue Analyzer workflow accepts an owner, repository, and issue number. It then:

1. Fetches issue metadata and the complete issue body.
2. Retrieves all issue comments using paginated GitHub API requests.
3. Extracts Markdown sections, proposed-work bullets, and acceptance criteria.
4. Summarizes discussion activity (comment count, commenters, and timestamps).
5. Writes `report.json` and `report.md`, retaining the source URLs and original issue/comment text.
6. Uploads both files as a downloadable GitHub Actions artifact.

The baseline analyzer is deterministic and does not require an external LLM or API. Its report distinguishes extracted source material from derived counts and metadata; it does not invent technical conclusions or modify the issue.

### Repository Watcher

The Repository Watcher runs every 10 minutes and can also be started manually from **Actions → Repository Watcher**. It discovers non-archived **public** repositories owned by the selected GitHub account and collects:

- Issue and pull-request updates
- Issue comments
- Pull-request reviews and inline review comments
- Failed GitHub Actions workflow runs (the newest 100 runs per repository; the report warns when the API has more)

Each scan writes `watch-report.json` and `watch-report.md`, listing the exact repositories scanned and including source URLs and any repository/API collection errors. The report is attached to the workflow run and added to its summary.

The watcher stores per-repository checkpoints and event-deduplication keys on the dedicated `watcher-state` branch. The first scan uses a 24-hour lookback; later scans overlap the previous checkpoint by five minutes to avoid missing events at scan boundaries. Incomplete repository scans do not advance that repository's checkpoint.

This repository is public, so the watcher deliberately excludes private repositories: reports can contain issue titles, comments, and review text, and must not publish private project content as public workflow artifacts. Private-repository monitoring is not enabled until a private report destination is selected.

For cross-repository Actions-run visibility, add a fine-grained repository secret named `WATCHER_GITHUB_TOKEN`, scoped to the public repositories being monitored with read access to Issues, Pull requests, and Actions. Without it, the workflow falls back to its repository-scoped `GITHUB_TOKEN`; the report will flag cross-repository Actions endpoints that token cannot read. The workflow's own token can write only the watcher checkpoint branch in this repository.

The initial watcher publishes reports and workflow summaries; it does not yet send direct messages or modify issues, pull requests, labels, or repository settings.

## Run an issue analysis

1. Open the repository's **Actions** tab.
2. Select **Issue Analyzer** and choose **Run workflow**.
3. Enter the target issue's owner, repository name, and issue number.
4. Open the completed run and download the `issue-analysis-*` artifact.

The workflow token needs permission to read the target issue. The default `GITHUB_TOKEN` can read this repository and public GitHub issues; analyzing a private issue in another repository requires a separately configured token with access to that repository.

## Issue report structure

`report.json` contains:

- Issue metadata: title, state, author, labels, assignees, milestone, and timestamps
- Parsed body sections and their bullet items
- Proposed-work and acceptance-criteria lists extracted from matching headings
- Paginated comments in chronological order
- Activity counts and a traceability list linking every source body/comment to its GitHub URL

`report.md` presents the same evidence in a readable format. Both outputs preserve the original issue and comment text so conclusions can be checked against their sources.

## Development

Run the local test suite with:

```bash
python -m unittest discover -s tests -v
```

Pull requests and pushes that change the analyzer, watcher, tests, workflow, or README run the Issue Analyzer test job.

## PR Review Evidence Packet

The **PR Review Evidence Packet** workflow is available under **Actions → PR Review Evidence Packet**. Run it manually with a repository owner, repository name, and pull-request number. It collects PR metadata and base/head SHAs, paginated changed-file metadata and available patches, commits, explicitly linked closing-keyword issues and acceptance-criteria bullets, check runs, combined commit status, reviews, inline review comments, and PR discussion comments.

The workflow uploads JSON and Markdown evidence artifacts and adds the Markdown packet to the Actions run summary. The collector is read-only: it does not check out or execute contributor code, run target-repository tests, post comments or reviews, approve, request changes, or merge.

### Optional semantic review

The manual workflow can send the collected packet to the Codex-Garden Software Engineering Agent API for a model-backed review. Add the GitHub Actions secrets `TESS_AGENT_API_URL` (the deployed chatbot base URL) and `TESS_AGENT_API_KEY` (the matching bearer key), then enable **semantic_review** when dispatching the workflow. If Vercel Deployment Protection/SSO is enabled for that URL, also add `VERCEL_AUTOMATION_BYPASS_SECRET`; the client sends it only as Vercel's protection-bypass header. The review JSON and Markdown are included in the same downloadable artifact and workflow summary.

The review returns evidence-linked findings, acceptance-criterion assessments, positive observations, and verification gaps. It treats repository content as untrusted, validates cited evidence IDs, and reports incomplete or unavailable analysis as partial. It does not post GitHub reviews/comments, approve, request changes, run contributor code, create branches, or merge. Semantic review is opt-in; packet collection remains usable without the API secrets.

The packet marks collection gaps rather than presenting incomplete evidence as complete. GitHub's pull-request-files API is capped at 300 files; GitHub may omit patches for binary or oversized files. The combined commit-status endpoint reports the latest status per context, not the complete status-event history. Only explicit closing-keyword references in the PR body are resolved; bare issue numbers are not treated as linked requirements.

The initial workflow is intended for public target repositories readable by the workflow token. Private cross-repository access is not enabled. The packet's assessment status remains not_performed: evidence collection is not a correctness, security, or quality verdict.
