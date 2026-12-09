"""Submit a collected PR evidence packet to the read-only semantic reviewer."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

MAX_PACKET_BYTES = 900_000
MAX_RESPONSE_BYTES = 4_000_000


class AgentAPIError(RuntimeError):
    """Raised when the semantic review service cannot return a valid result."""


def normalize_api_url(value: str) -> str:
    parsed = urlsplit(value.strip())
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("TESS_AGENT_API_URL must be an HTTPS URL without query or fragment")
    path = parsed.path.rstrip("/")
    if not path.endswith("/api/agent/v1"):
        path = f"{path}/api/agent/v1" if path else "/api/agent/v1"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def validate_response(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or value.get("operation") != "pr.review":
        raise AgentAPIError("Semantic review API returned an unexpected response")
    if value.get("status") not in {"completed", "partial"}:
        raise AgentAPIError("Semantic review API returned an invalid assessment status")
    evidence = value.get("evidence")
    review = value.get("review")
    if not isinstance(evidence, dict) or not isinstance(review, dict):
        raise AgentAPIError("Semantic review API response is missing evidence or review data")
    references = evidence.get("references")
    if not isinstance(references, list):
        raise AgentAPIError("Semantic review API omitted its evidence-reference index")
    reference_ids = []
    for item in references:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise AgentAPIError("Semantic review API returned a malformed evidence reference")
        reference_ids.append(item["id"])
    if len(set(reference_ids)) != len(reference_ids):
        raise AgentAPIError("Semantic review API returned duplicate evidence IDs")

    reference_validation = review.get("referenceValidation")
    if not isinstance(reference_validation, dict):
        raise AgentAPIError("Semantic review API omitted reference-validation results")
    if review.get("status") not in {"completed", "unavailable"}:
        raise AgentAPIError("Semantic review API returned an invalid model status")
    if review.get("status") == "completed":
        assessment = review.get("assessment")
        if not isinstance(assessment, dict):
            raise AgentAPIError("Semantic review API omitted its completed assessment")
        if assessment.get("assessmentStatus") not in {"completed", "partial", "insufficient_evidence"}:
            raise AgentAPIError("Semantic review API returned an invalid semantic assessment status")
        if value["status"] == "completed" and assessment["assessmentStatus"] != "completed":
            raise AgentAPIError("Semantic review API marked an incomplete assessment as completed")
        allowed = set(reference_ids)
        for group_name in ("findings", "requirementAssessments", "positiveObservations"):
            group = assessment.get(group_name)
            if not isinstance(group, list):
                raise AgentAPIError("Semantic review API returned a malformed assessment list")
            for item in group:
                if not isinstance(item, dict) or not isinstance(item.get("evidenceRefs"), list):
                    raise AgentAPIError("Semantic review API returned a malformed evidence citation")
                if any(not isinstance(ref, str) or ref not in allowed for ref in item["evidenceRefs"]):
                    raise AgentAPIError("Semantic review API returned an unresolved evidence citation")
                if group_name == "requirementAssessments":
                    requirement_ref = item.get("requirementRef")
                    if not isinstance(requirement_ref, str) or requirement_ref not in allowed or requirement_ref not in item["evidenceRefs"]:
                        raise AgentAPIError("Semantic review API returned an unresolved acceptance-criterion reference")
    elif review.get("assessment") is not None:
        raise AgentAPIError("Semantic review API returned an assessment with unavailable model status")
    return value


def request_semantic_review(
    packet: dict[str, Any],
    api_url: str,
    api_key: str,
    opener: Callable[..., Any] = urlopen,
    bypass_secret: str = "",
) -> dict[str, Any]:
    if not api_key or len(api_key) < 32:
        raise ValueError("TESS_AGENT_API_KEY must contain at least 32 characters")
    source = packet.get("source")
    if packet.get("packet_type") != "github_pull_request_evidence" or not isinstance(source, dict):
        raise ValueError("Input is not a GitHub pull-request evidence packet")
    repository = source.get("repository")
    if not isinstance(repository, str) or "/" not in repository:
        raise ValueError("Evidence packet is missing its repository identity")

    body = json.dumps(
        {"operation": "pr.review", "repository": repository, "packet": packet},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(body) > MAX_PACKET_BYTES + 20_000:
        raise ValueError("Serialized semantic review request exceeds the request size limit")

    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "ai-issue-lab-semantic-pr-review",
    }
    if bypass_secret:
        headers["x-vercel-protection-bypass"] = bypass_secret
    request = Request(
        normalize_api_url(api_url),
        data=body,
        method="POST",
        headers=headers,
    )
    try:
        with opener(request, timeout=90) as response:
            final_url = getattr(response, "geturl", lambda: request.full_url)()
            if "vercel.com/sso-api" in final_url:
                raise AgentAPIError(
                    "Vercel deployment SSO blocked the API request; configure VERCEL_AUTOMATION_BYPASS_SECRET"
                )
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        detail = ""
        try:
            error_body = exc.read(16_384).decode("utf-8", errors="replace")
            parsed_error = json.loads(error_body)
            detail = str(parsed_error.get("error") or "") if isinstance(parsed_error, dict) else ""
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            detail = ""
        suffix = f" ({detail})" if detail else ""
        raise AgentAPIError(f"Semantic review API returned HTTP {exc.code}{suffix}") from exc
    except (URLError, TimeoutError) as exc:
        raise AgentAPIError("Semantic review API request failed or timed out") from exc

    if len(raw) > MAX_RESPONSE_BYTES:
        raise AgentAPIError("Semantic review API response exceeded the 4 MB limit")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AgentAPIError("Semantic review API returned invalid JSON") from exc
    result = validate_response(parsed)
    returned_evidence = result["evidence"]
    if (
        returned_evidence.get("repository", "").casefold() != repository.casefold()
        or returned_evidence.get("pullRequestNumber") != source.get("pull_request_number")
        or returned_evidence.get("headSha") != source.get("head_sha")
    ):
        raise AgentAPIError("Semantic review API response does not match the submitted pull request")
    return result


def markdown_text(value: Any) -> str:
    text = str(value or "")
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_markdown(result: dict[str, Any]) -> str:
    evidence = result["evidence"]
    review = result["review"]
    assessment = review.get("assessment")
    lines = [
        "# Semantic pull-request review",
        "",
        f"- Repository: `{markdown_text(evidence.get('repository'))}`",
        f"- Pull request: [#{evidence.get('pullRequestNumber')}]({evidence.get('pullRequestUrl')})",
        f"- Head SHA: `{markdown_text(evidence.get('headSha'))}`",
        f"- API result: **{markdown_text(result.get('status'))}**",
        f"- Model result: **{markdown_text(review.get('status'))}**",
        f"- Model: `{markdown_text(review.get('modelId'))}`",
        "",
    ]
    if not isinstance(assessment, dict):
        lines.extend(["## Assessment unavailable", "The evidence packet was submitted, but the model did not return a review.", ""])
    else:
        lines.extend([
            f"## {markdown_text(assessment.get('overallRecommendation'))}",
            markdown_text(assessment.get("summary")),
            "",
            "This is an advisory report. It is not an approval, requested-changes review, or merge decision. No contributor code was executed and no tests were run by this operation.",
            "",
            "## Findings",
            "",
        ])
        findings = assessment.get("findings", [])
        if not findings:
            lines.append("No findings were returned by the model.")
        for finding in findings:
            refs = ", ".join(f"`{markdown_text(ref)}`" for ref in finding.get("evidenceRefs", [])) or "No validated references"
            lines.extend([
                f"### {markdown_text(finding.get('id'))} — {markdown_text(finding.get('title'))}",
                f"- Category: {markdown_text(finding.get('category'))}; severity: {markdown_text(finding.get('severity'))}; confidence: {markdown_text(finding.get('confidence'))}",
                f"- Support: {markdown_text(finding.get('supportStatus'))}",
                f"- Observed: {markdown_text(finding.get('observedFact'))}",
                f"- Interpretation: {markdown_text(finding.get('interpretation'))}",
                f"- Recommendation: {markdown_text(finding.get('recommendation'))}",
                f"- Evidence: {refs}",
                "",
            ])
        lines.extend(["## Acceptance criteria", ""])
        requirements = assessment.get("requirementAssessments", [])
        if not requirements:
            lines.append("No acceptance criteria were supplied or assessed.")
        for item in requirements:
            refs = ", ".join(f"`{markdown_text(ref)}`" for ref in item.get("evidenceRefs", [])) or "No validated references"
            lines.append(f"- **{markdown_text(item.get('status'))}** — {markdown_text(item.get('requirement'))} ({refs})")
            lines.append(f"  - {markdown_text(item.get('explanation'))}")
        lines.extend(["", "## Positive observations", ""])
        positives = assessment.get("positiveObservations", [])
        lines.extend(
            f"- {markdown_text(item.get('observation'))} — {', '.join(f'`{markdown_text(ref)}`' for ref in item.get('evidenceRefs', []))}"
            for item in positives
        )
        if not positives:
            lines.append("No positive observations were returned.")
        lines.extend(["", "## Verification gaps", ""])
        gaps = assessment.get("verificationGaps", [])
        lines.extend(f"- {markdown_text(gap)}" for gap in gaps)
        if not gaps:
            lines.append("No verification gaps were returned.")

    validation = review.get("referenceValidation", {})
    lines.extend([
        "",
        "## Evidence-reference validation",
        "",
        f"- Unsupported findings: {len(validation.get('unsupportedFindingIds', []))}",
        f"- Unsupported requirement assessments: {validation.get('unsupportedRequirementCount', 0)}",
        f"- Unassessed acceptance criteria: {len(validation.get('unassessedRequirementRefs', []))}",
        f"- Unknown reference IDs: {', '.join(markdown_text(item) for item in validation.get('invalidReferences', [])) or 'None'}",
        "",
        "## Evidence limitations",
        "",
    ])
    lines.extend(f"- {markdown_text(item)}" for item in evidence.get("limitations", []))
    lines.extend(["", "## Evidence references", ""])
    for reference in evidence.get("references", []):
        label = markdown_text(reference.get("label"))
        ref_id = markdown_text(reference.get("id"))
        url = reference.get("url")
        if isinstance(url, str) and url.startswith("https://github.com/"):
            lines.append(f"- [`{ref_id}`]({url}) — {label}")
        else:
            lines.append(f"- `{ref_id}` — {label}")
    return "\n".join(lines).rstrip() + "\n"


def write_review(result: dict[str, Any], output_dir: Path) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "semantic-review.json"
    markdown_path = output_dir / "semantic-review.md"
    json_path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    markdown_path.write_text(render_markdown(result), encoding="utf-8")
    return json_path, markdown_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packet", type=Path, default=Path("pr-review-packet/pr-review-packet.json"))
    parser.add_argument("--output-dir", type=Path, default=Path("pr-review-packet"))
    args = parser.parse_args()
    api_url = os.getenv("TESS_AGENT_API_URL", "")
    api_key = os.getenv("TESS_AGENT_API_KEY", "")
    if not api_url or not api_key:
        parser.error("TESS_AGENT_API_URL and TESS_AGENT_API_KEY secrets are required for semantic review")
    packet = json.loads(args.packet.read_text(encoding="utf-8"))
    if not isinstance(packet, dict):
        parser.error("Evidence packet must be a JSON object")
    result = request_semantic_review(
        packet,
        api_url,
        api_key,
        bypass_secret=os.getenv("VERCEL_AUTOMATION_BYPASS_SECRET", ""),
    )
    json_path, markdown_path = write_review(result, args.output_dir)
    print(f"Semantic review result: {result['status']} ({result['review']['status']})")
    print(f"Wrote {json_path} and {markdown_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
