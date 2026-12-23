"""Native CLI snapshot consistency; no GitHub network or writes."""
from copy import deepcopy
import json
from urllib.parse import urlsplit, parse_qs
from urllib.error import URLError
from unittest.mock import patch

import pytest
from scripts import build_pr_review_packet as packet

A, B, C, D, P = (ch * 40 for ch in "abcde")
ROOT = "/repos/acme/widget"
PR = ROOT + "/pulls/8"


class Response:
    def __init__(self, data): self.data = data
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self): return json.dumps(self.data).encode()


def metadata(head=A, base=C):
    return {"title": "synthetic", "body": "", "head": {"sha": head},
            "base": {"sha": base}, "changed_files": 101, "commits": 2}


def run(tmp_path, case):
    calls = []
    def fetch(request, timeout):
        url = urlsplit(request.full_url)
        assert url.netloc == "api.github.com" and request.get_method() == "GET"
        page = int(parse_qs(url.query).get("page", ["1"])[0])
        calls.append((url.path, page))
        if url.path == PR:
            if sum(p == PR for p, _ in calls) == 1:
                return Response(metadata())
            if case == "unavailable": raise URLError("synthetic unavailable")
            if case == "malformed": return Response({"head": {"sha": A}})
            if case in ("head_after_metadata", "head_between_pages"): return Response(metadata(head=B))
            if case == "base_between_pages": return Response(metadata(base=D))
            return Response(metadata())
        if url.path == PR + "/files":
            result = []
            for i in range(100*(page-1), min(101,100*page)):
                ref = B if case == "head_after_metadata" or (case in ("head_between_pages", "transient_head") and page == 2) else A
                row = {"filename": f"src/file{i}.py", "status": "modified", "patch": f"@@ {i} @@"}
                if not (case == "missing_ref" and i == 100):
                    row["blob_url"] = f"https://github.com/acme/widget/blob/{ref}/src/file{i}.py"
                if case == "removed" and i == 100:
                    row.update(status="removed",blob_url=f"https://github.com/acme/widget/blob/{C}/src/file{i}.py")
                if case == "conflicting_ref" and i == 100:
                    row["contents_url"] = f"https://api.github.com/repos/acme/widget/contents/src/file{i}.py?ref={B}"
                result.append(row)
            return Response(result)
        if url.path == PR + "/commits":
            end = B if case in ("head_after_metadata", "head_between_pages", "transient_commits") else A
            return Response([{"sha": P}, {"sha": end}])
        if url.path in (PR + "/reviews", PR + "/comments", ROOT + "/issues/8/comments"):
            return Response([])
        if url.path == ROOT + f"/commits/{A}/check-runs":
            return Response({"total_count": 1, "check_runs": [{"id": 1,"conclusion":"success"}]})
        if url.path == ROOT + f"/commits/{A}/status":
            return Response({"total_count": 0, "state": "success", "statuses":[]})
        raise AssertionError(url.path)

    with patch.object(packet,"urlopen",fetch), patch.dict(packet.os.environ,{"GITHUB_TOKEN":"synthetic-token"},clear=True), patch("sys.argv",["build_pr_review_packet","--owner","acme","--repo","widget","--pr","8","--output-dir",str(tmp_path)]):
        assert packet.main() == 0
    data = json.loads((tmp_path/"pr-review-packet.json").read_text())
    md = (tmp_path/"pr-review-packet.md").read_text()
    assert data["source"]["head_sha"] == A and data["source"]["base_sha"] == C
    assert data["ci"]["head_sha"] == A and data["assessment"]["status"] == "not_performed"
    assert len(data["changed_files"]) == 101 and len(data["commits"]) == 2
    assert f"Evidence complete: **{data['completeness']['complete']}**" in md
    return data, md, calls


@pytest.mark.parametrize("case",["stable","removed"])
def test_observed_stable_snapshot(tmp_path,case):
    data, md, calls = run(tmp_path,case)
    assert data["completeness"]["complete"] is True
    assert sum(p == PR for p,_ in calls) == 2
    assert data["snapshot"]["status"] == "observed_stable"
    assert "not an atomic snapshot" in md


@pytest.mark.parametrize("case,reason",[
    ("head_after_metadata","metadata_revision_changed"),
    ("head_between_pages","metadata_revision_changed"),
    ("base_between_pages","metadata_revision_changed"),
    ("unavailable","metadata_recheck_unavailable"),
    ("malformed","metadata_recheck_unavailable"),
    ("transient_head","file_revision_mismatch"),
    ("transient_commits","head_commit_not_returned"),
    ("missing_ref","file_revision_unavailable"),
    ("conflicting_ref","file_revision_mismatch"),
])
def test_changed_or_uncorroborated_evidence_is_incomplete(tmp_path,case,reason):
    data, md, calls = run(tmp_path,case)
    assert data["completeness"]["complete"] is False
    assert data["completeness"]["snapshot_consistent"] is False
    assert reason in data["snapshot"]["reasons"]
    assert reason in md
    assert sum(p == PR for p,_ in calls) == 2
