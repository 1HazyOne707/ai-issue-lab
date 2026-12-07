# AI Issue Lab

A small GitHub Actions project that turns a GitHub issue and its discussion into a structured, source-linked report.

## What it does

The Issue Analyzer workflow accepts an owner, repository, and issue number. It then:

1. Fetches issue metadata and the complete issue body.
2. Retrieves all issue comments using paginated GitHub API requests.
3. Extracts Markdown sections, proposed-work bullets, and acceptance criteria.
4. Summarizes discussion activity (comment count, commenters, and timestamps).
5. Writes `report.json` and `report.md`, retaining the source URLs and original issue/comment text.
6. Uploads both files as a downloadable GitHub Actions artifact.

The baseline analyzer is deterministic and does not require an external LLM or API. Its report distinguishes extracted source material from derived counts and metadata; it does not invent technical conclusions or modify the issue.

## Run an analysis

1. Open the repository's **Actions** tab.
2. Select **Issue Analyzer** and choose **Run workflow**.
3. Enter the target issue's owner, repository name, and issue number.
4. Open the completed run and download the `issue-analysis-*` artifact.

The workflow token needs permission to read the target issue. The default `GITHUB_TOKEN` can read this repository and public GitHub issues; analyzing a private issue in another repository requires a separately configured token with access to that repository.

## Report structure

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

Pull requests and pushes that change the analyzer, tests, workflow, or README run the test job. Manual workflow dispatch runs the tests first, then generates and uploads the report.
