"""Native CLI pagination and packet coverage using synthetic HTTP responses."""
import json
from pathlib import Path
from urllib.parse import urlsplit,parse_qs
from unittest.mock import patch
import pytest
from scripts import build_pr_review_packet as packet

MISSING=object()

class FakeResponse:
    def __init__(self,payload):self.payload=payload
    def __enter__(self):return self
    def __exit__(self,*args):return False
    def read(self):return json.dumps(self.payload).encode("utf-8")

def commits(n):
    return [{"sha":f"{i:040x}","html_url":f"https://example.test/commit/{i}",
             "commit":{"message":f"fixture change {i}"}} for i in range(1,n+1)]

def files(n):
    return [{"filename":f"src/file{i}.py","status":"modified","patch":"@@ -1 +1 @@",
             "blob_url":f"https://example.test/blob/head/src/file{i}.py"} for i in range(n)]

def run(tmp_path,*,commit_count=3,commit_rows=None,file_count=1,file_rows=None):
    commit_rows=commits(3) if commit_rows is None else commit_rows
    file_rows=files(1) if file_rows is None else file_rows
    payload={"title":"synthetic","body":"","base":{"sha":"base","ref":"main"},
             "head":{"sha":"head","ref":"feature"},"changed_files":file_count}
    if commit_count is not MISSING:payload["commits"]=commit_count
    root="/repos/acme/widget"
    paths={f"{root}/pulls/8":payload,
           f"{root}/pulls/8/commits":commit_rows,f"{root}/pulls/8/files":file_rows,
           f"{root}/pulls/8/reviews":[],f"{root}/pulls/8/comments":[],f"{root}/issues/8/comments":[],
           f"{root}/commits/head/check-runs":{"total_count":0,"check_runs":[]},
           f"{root}/commits/head/status":{"total_count":0,"state":"pending","statuses":[]}}
    requests=[]
    def response(request,timeout):
        url=urlsplit(request.full_url);assert url.netloc=="api.github.com"
        query=parse_qs(url.query);page=int(query.get("page",["1"])[0]);per=int(query.get("per_page",["100"])[0])
        requests.append((url.path,page))
        value=paths[url.path]
        if isinstance(value,list):value=value[(page-1)*per:page*per]
        return FakeResponse(value)
    with patch.object(packet,"urlopen",response),patch.dict(packet.os.environ,{"GITHUB_TOKEN":"synthetic-token"},clear=True),patch("sys.argv",["build_pr_review_packet","--owner","acme","--repo","widget","--pr","8","--output-dir",str(tmp_path)]):
        assert packet.main()==0
    data=json.loads((tmp_path/"pr-review-packet.json").read_text())
    md=(tmp_path/"pr-review-packet.md").read_text()
    assert data["assessment"]["status"]=="not_performed"
    assert f"Evidence complete: **{data['completeness']['complete']}**" in md
    return data,md,requests

@pytest.mark.parametrize("number",[3,250])
def test_complete_corroborated_commits_preserve_acceptance(tmp_path,number):
    data,_,calls=run(tmp_path,commit_count=number,commit_rows=commits(number))
    c=data["completeness"]
    assert c["complete"] and c["commits"]
    assert len(data["commits"])==number
    if number==250:
        assert [page for path,page in calls if path.endswith("/pulls/8/commits")]==[1,2,3]

@pytest.mark.parametrize("declared,returned,reason",[(251,250,"documented_endpoint_limit_reached"),(10,9,"count_mismatch"),(MISSING,3,"reported_count_missing_or_invalid"),(True,1,"reported_count_missing_or_invalid"),(-1,3,"reported_count_missing_or_invalid")])
def test_incomplete_or_uncorroborated_commit_collection_not_marked_complete(tmp_path,declared,returned,reason):
    data,_,_=run(tmp_path,commit_count=declared,commit_rows=commits(returned))
    assert not data["completeness"]["commits"]
    assert not data["completeness"]["complete"]
    assert len(data["commits"])==returned
    c=data["completeness"]
    assert c["commit_count_returned"]==c["commit_unique_count"]==returned
    assert c["commit_coverage_reason"]==reason

def test_duplicate_commit_identity_cannot_satisfy_declared_count(tmp_path):
    rows=commits(100)+[commits(100)[-1]]
    data,_,calls=run(tmp_path,commit_count=101,commit_rows=rows)
    assert not data["completeness"]["complete"]
    assert len(data["commits"])==101
    assert data["completeness"]["commit_duplicate_identity_count"]==1
    assert data["completeness"]["commit_unique_count"]==100
    assert [page for path,page in calls if path.endswith("/pulls/8/commits")]==[1,2]

def test_missing_commit_identity_still_writes_incomplete_evidence(tmp_path):
    rows=commits(2)+[{"commit":{"message":"missing identity"}}]
    data,md,_=run(tmp_path,commit_count=3,commit_rows=rows)
    assert not data["completeness"]["complete"]
    assert "commit identity unavailable" in md
    assert data["commits"][-1]["sha"] is None
    assert data["completeness"]["commit_missing_identity_count"]==1

@pytest.mark.parametrize("declared,returned,complete,at_limit",[(301,300,False,False),(3000,3000,True,True),(3001,3000,False,True)])
def test_actual_file_endpoint_cap_not_300(tmp_path,declared,returned,complete,at_limit):
    data,md,_=run(tmp_path,file_count=declared,file_rows=files(returned))
    c=data["completeness"]
    assert c["complete"] is complete
    assert c["github_300_file_api_limit_reached"] is False
    assert c["github_3000_file_api_limit_reached"] is at_limit
    assert "github_300_file_api_limit_reached" not in md
    assert c["changed_file_coverage_reason"]==("matched" if complete else "documented_endpoint_limit_reached" if at_limit else "count_mismatch")

def test_duplicate_file_identity_keeps_packet_incomplete(tmp_path):
    rows=files(100)+[files(100)[-1]]
    data,_,_=run(tmp_path,file_count=101,file_rows=rows)
    assert not data["completeness"]["changed_file_list"]
    assert not data["completeness"]["complete"]
    assert data["completeness"]["changed_file_duplicate_identity_count"]==1

def test_commit_count_diagnostics_and_limit_are_distinct_from_completeness(tmp_path):
    data,_,_=run(tmp_path,commit_count=250,commit_rows=commits(250))
    c=data["completeness"]
    assert c["commit_count_reported"]==250
    assert c["commit_count_returned"]==c["commit_unique_count"]==250
    assert c["commit_duplicate_identity_count"]==c["commit_missing_identity_count"]==0
    assert c["commit_coverage_reason"]=="matched" and c["github_250_commit_api_limit_reached"]
    assert c["complete"]
