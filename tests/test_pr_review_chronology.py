import contextlib
import io
import json
import os
import sys
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from scripts import build_pr_review_packet as collector, build_triage as triage

# Synthetic API responses exercise the actual collector and CLI.

A="a"*40;OLD="b"*40;BASE="c"*40
root="/repos/fixture-owner/fixture-repo";prpath=root+"/pulls/7";url="https://github.com/fixture-owner/fixture-repo/pull/7"
def review(i,state,commit,author="reviewer-one"):
 r={"id":i,"user":{"login":author},"state":state,"body":"Synthetic review","submitted_at":f"2026-01-01T00:{i:02}:00Z","html_url":url+f"#pullrequestreview-{i}"}
 if commit is not None:r["commit_id"]=commit
 return r

def mock(reviews):
 def fetch(req,timeout=30):
  path=urlsplit(req.full_url).path
  if path==prpath:payload={"title":"Fixture PR","body":"Synthetic description","html_url":url,"state":"open","draft":False,"merged":False,"head":{"sha":A,"ref":"test"},"base":{"sha":BASE,"ref":"main"},"changed_files":1,"commits":1}
  elif path==prpath+"/files":payload=[{"filename":"fixture.py","status":"modified","patch":"@@ -1 +1 @@\n-old\n+new","blob_url":"https://github.com/fixture-owner/fixture-repo/blob/"+A+"/fixture.py"}]
  elif path==prpath+"/commits":payload=[{"sha":A,"html_url":url+"/commit/"+A,"commit":{"message":"Fixture"}}]
  elif path==prpath+"/reviews":payload=reviews
  elif path in (prpath+"/comments",root+"/issues/7/comments"):payload=[]
  elif path==root+"/commits/"+A+"/check-runs":payload={"total_count":1,"check_runs":[{"id":1,"name":"tests","status":"completed","conclusion":"success","head_sha":A,"html_url":"https://example.test/tests"}]}
  elif path==root+"/commits/"+A+"/status":payload={"total_count":0,"statuses":[],"state":"success"}
  else:raise AssertionError(path)
  return io.BytesIO(json.dumps(payload).encode())
 return fetch

CASES = [
    ("none", [], "request_or_complete_review"),
    ("current", [review(1,"APPROVED",A)], None),
    ("old", [review(1,"APPROVED",OLD)], "request_or_complete_review"),
    ("missing-commit", [review(1,"APPROVED",None)], "request_or_complete_review"),
    ("dismissed", [review(1,"DISMISSED",A)], "request_or_complete_review"),
    ("superseded", [review(1,"CHANGES_REQUESTED",OLD),review(2,"APPROVED",A)], None),
    ("reverse-time", [review(2,"APPROVED",A),review(1,"CHANGES_REQUESTED",OLD)], None),
    ("current-change", [review(1,"APPROVED",A),review(2,"CHANGES_REQUESTED",A)], "address_requested_review_changes"),
    ("different-reviewer", [review(1,"APPROVED",A),review(2,"CHANGES_REQUESTED",A,"reviewer-two")], "address_requested_review_changes"),
    ("old-change", [review(1,"CHANGES_REQUESTED",OLD)], "address_requested_review_changes"),
    ("same-head-superseded", [review(1,"CHANGES_REQUESTED",A),review(2,"APPROVED",A)], None),
    ("comment-not-decisive", [review(1,"APPROVED",A),review(2,"COMMENTED",A)], None),
    ("dismissal-no-revival", [review(1,"CHANGES_REQUESTED",A),review(2,"DISMISSED",A)], "request_or_complete_review"),
    ("missing-author", [review(1,"APPROVED",A,None)], "verify_review_history"),
    ("missing-time", [review(1,"CHANGES_REQUESTED",A),dict(review(2,"APPROVED",A),submitted_at=None)], "verify_review_history"),
    ("tied-time", [review(1,"CHANGES_REQUESTED",A),dict(review(2,"APPROVED",A),submitted_at="2026-01-01T00:01:00Z")], "verify_review_history"),
    ("unknown-state", [review(1,"APPROVED",A),review(2,"UNKNOWN",A)], "verify_review_history"),
]

def collect_and_triage(tmp_path, reviews, incomplete=False, inconsistent=False):
    with patch.object(collector,"urlopen",mock(reviews)), patch.dict(os.environ,{"GITHUB_TOKEN":"synthetic-token"},clear=True), patch.object(sys,"argv",["build_pr_review_packet","--owner","fixture-owner","--repo","fixture-repo","--pr","7","--output-dir",str(tmp_path/"packet")]), contextlib.redirect_stdout(io.StringIO()):
        assert collector.main() == 0
    packet_path=tmp_path/"packet/pr-review-packet.json"
    packet=json.loads(packet_path.read_text())
    if incomplete:
        packet["completeness"]["reviews"]=False
        packet["completeness"]["complete"]=False
    if inconsistent:
        packet["completeness"]["snapshot_consistent"]=False
    if incomplete or inconsistent:
        packet_path.write_text(json.dumps(packet))
    with patch.object(sys,"argv",["build_triage","--input",str(packet_path),"--output-dir",str(tmp_path/"triage")]),contextlib.redirect_stdout(io.StringIO()):
        assert triage.main() == 0
    output=json.loads((tmp_path/"triage/triage.json").read_text())
    assert len(packet["discussion"]["reviews"]) == len(reviews)
    assert output["actions_applied"] == []
    assert "Recommendations are advisory" in (tmp_path/"triage/triage.md").read_text()
    return output

@pytest.mark.parametrize("name,reviews,expected",CASES,ids=[x[0] for x in CASES])
def test_review_recommendations(tmp_path,name,reviews,expected):
    output=collect_and_triage(tmp_path,reviews)
    actions=[r["action"] for r in output["recommendations"]]
    assert actions == ([expected] if expected else [])

def test_keep_history_and_head_scope(tmp_path):
    output=collect_and_triage(tmp_path,[review(1,"CHANGES_REQUESTED",OLD),review(2,"APPROVED",A)])
    attributes=output["item"]["attributes"]
    assert attributes["review_states"] == ["CHANGES_REQUESTED","APPROVED"]
    historical,current=attributes["review_history"]
    assert historical["head_relation"] == "other_revision"
    assert historical["disposition"] == "superseded"
    assert current["head_relation"] == "current_head"
    assert current["disposition"] == "latest"
    assert current["author"] == "reviewer-one"
    assert current["submitted_at"] == "2026-01-01T00:02:00Z"
    refs={e["ref"] for e in output["evidence"]}
    assert historical["evidence_ref"] in refs and current["evidence_ref"] in refs
    assert output["coverage"]["review_assessment"] == "current_head_approval_recorded"

def test_incomplete_reviews_do_not_infer_approval(tmp_path):
    output=collect_and_triage(tmp_path,[review(1,"APPROVED",A)],incomplete=True)
    assert output["recommendations"] == []
    assert output["coverage"]["review_assessment"] == "unknown"
    assert output["item"]["attributes"]["review_history"][0]["disposition"] == "unknown"

def test_earlier_changes_are_advisory_not_current_requirement(tmp_path):
    output=collect_and_triage(tmp_path,[review(1,"CHANGES_REQUESTED",OLD)])
    rec=output["recommendations"][0]
    assert "other revision" in rec["rationale"]
    assert any("branch" in item.lower() for item in rec["limitations"])


def test_inconsistent_snapshot_cannot_establish_current_head_approval(tmp_path):
    output=collect_and_triage(tmp_path,[review(1,"APPROVED",A)],inconsistent=True)
    assert output["recommendations"] == []
    assert output["coverage"]["review_assessment"] == "unknown"
