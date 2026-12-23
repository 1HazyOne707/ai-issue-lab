
from unittest.mock import patch
import pytest
from scripts import watch_repositories as w

@pytest.mark.parametrize("attempt,mode", [(1,"older"), (None,"unknown"), (1,"unavailable"), (1,"mismatch"), (1,"paged")])
def test_attempt_specific_native_incident(attempt, mode):
    run={"id":42,"workflow_id":5,"name":"CI","head_branch":"main","head_sha":"abc123","created_at":"2026-12-07T10:00:00Z","html_url":"https://example.test/run/42","conclusion":"failure"}
    if attempt is not None: run["run_attempt"]=attempt
    older={"id":11,"name":"same-job","conclusion":"failure","run_attempt":1,"steps":[{"name":"Run tests","conclusion":"failure"}]}
    newer={"id":22,"name":"same-job","conclusion":"failure","run_attempt":2,"steps":[{"name":"Run tests","conclusion":"failure"}]}
    calls=[]; logs=[]
    def request(path, token, params=None):
        calls.append((path,params))
        if path.endswith("/runs/42/jobs"):
            return {"jobs":[newer]}
        if path.endswith("/runs/42/attempts/1/jobs"):
            if mode=="unavailable": raise w.GitHubAPIError("HTTP 503 fixture unavailable")
            if mode=="mismatch": return {"jobs":[newer]}
            if mode=="paged" and params["page"]==1: return {"jobs":[{"id":100+i,"conclusion":"success","run_attempt":1} for i in range(w.PAGE_SIZE)]}
            return {"jobs":[older]}
        raise AssertionError(path)
    def log(path, token):
        logs.append(path)
        return b"ERROR: historical synthetic test failed"
    with patch.object(w,"request_json", side_effect=request), patch.object(w,"request_bytes", side_effect=log), patch.object(w,"fetch_previous_successful_run", return_value=None), patch.object(w,"fetch_pull_request_base_for_commit", return_value=None), patch.object(w,"fetch_test_candidates", return_value={"status":"fixture"}), patch.object(w,"fetch_source_contexts", return_value=[]), patch.object(w,"collect_failed_investigation", return_value=({"status":"fixture"},None,None)), patch.object(w,"select_replay", return_value={"status":"fixture"}):
        incident=w.build_ci_incident("acme/project","fixture",run)
    if mode in {"unknown","unavailable","mismatch"}:
        assert incident["jobs_status"]=="failed"
        assert incident["failed_jobs"]==[]
        assert incident["logs_status"]=="not_attempted"
        assert logs==[]
        assert incident["evidence_errors"]
        if mode=="unknown": assert calls==[]
        else: assert all("/attempts/1/jobs" in path for path,_ in calls)
    else:
        assert incident["jobs_status"]=="retrieved"
        assert [j["job_id"] for j in incident["failed_jobs"]]==[11]
        assert incident["failed_jobs"][0]["run_attempt"]==1
        assert logs==["/repos/acme/project/actions/jobs/11/logs"]
        assert all("/attempts/1/jobs" in path for path,_ in calls)
        assert len(calls)==(2 if mode=="paged" else 1)


    assert incident.get("run_attempt")==attempt

@pytest.mark.parametrize("mode", ["older", "unknown", "mismatch", "unavailable"])
def test_replay_pins_later_success_attempt(mode):
    from scripts.replay_planning import select_replay
    repo="acme/project"; failed="a"*40; repaired="b"*40
    failed_tree="c"*40; repaired_tree="d"*40
    first={"id":7,"workflow_id":5,"head_branch":"main","head_sha":failed,
           "created_at":"2026-12-07T10:00:00Z","conclusion":"failure","run_attempt":1,
           "event":"push","head_repository":{"full_name":repo}}
    later={**first,"id":42,"head_sha":repaired,"created_at":"2026-12-07T11:00:00Z","conclusion":"success"}
    if mode=="unknown": later.pop("run_attempt")
    ctx=({"status":"ready_for_native_investigation","failed_head_sha":failed,
          "failed_tested_sha":failed,"failed_tree_sha":failed_tree,
          "cases":[{"test_file":"tests/test_sample.py","test_id":"test_sample.Sample.test_a",
                    "expected_signature":"AssertionError: historical"}]}, b"", {"job_id":8,"name":"tests"})
    calls=[]; logs=[]
    good={"id":11,"name":"tests","conclusion":"success","run_attempt":1}
    latest={"id":22,"name":"tests","conclusion":"success","run_attempt":2}
    def req(path, token, params=None):
        calls.append(path)
        if path.endswith("/workflows/5/runs"):
            return {"total_count":1,"workflow_runs":[later]}
        if "/compare/" in path:
            return {"status":"ahead","behind_by":0,"merge_base_commit":{"sha":failed},
                    "files":[{"filename":"src/sample.py","status":"modified"}]}
        if path.endswith("/runs/42/jobs"):
            return {"jobs":[latest]}
        if path.endswith("/runs/42/attempts/1/jobs"):
            if mode=="unavailable": raise w.GitHubAPIError("HTTP 503")
            return {"jobs":[latest if mode=="mismatch" else good]}
        if path.endswith(f"/git/commits/{repaired}"):
            return {"tree":{"sha":repaired_tree}}
        raise AssertionError(path)
    def read(path, token):
        logs.append(path)
        return (f"Syncing repository: {repo}\n[command]/usr/bin/git log -1 --format=%H\n{repaired}\n").encode()
    with patch.object(w,"request_json",side_effect=req):
        try:
            result=select_replay(repo,"fixture",first,{},req,w.fetch_workflow_jobs,read,str,failure_context=ctx)
        except w.GitHubAPIError:
            result={"status":"success_job_evidence_unavailable"}
    if mode=="older":
        assert result["status"]=="ready_for_isolated_replay"
        assert result["repaired_run_attempt"]==1 and result["repaired_job_id"]==11
        assert logs==[f"/repos/{repo}/actions/jobs/11/logs"]
    else:
        assert result["status"]=="awaiting_later_success" or result["status"]=="success_job_evidence_unavailable"
        assert logs==[]
    assert not any(path.endswith("/runs/42/jobs") for path in calls)
