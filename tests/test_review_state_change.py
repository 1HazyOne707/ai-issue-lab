import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from scripts import watch_repositories as watcher


def fixture():
    now = datetime(2026, 12, 23, 19, 40, tzinfo=timezone.utc)
    stamp = now.isoformat()
    pr = {"id": 11, "number": 3, "title": "PR", "state": "open", "updated_at": stamp,
          "created_at": stamp, "html_url": "https://example.test/pull/3",
          "pull_request": {"url": "https://example.test/pulls/3"}}
    review = {"id": 30, "submitted_at": stamp, "state": "APPROVED",
              "body": "Reviewed", "user": {"login": "reviewer"},
              "html_url": "https://example.test/review/30"}
    state = {"last_successful_scan": (now-timedelta(hours=1)).isoformat(), "seen": {}}
    return now, pr, [review], state


def scan(now, pr, reviews, state, failure=False, incomplete=False):
    def collection(path, token, params=None):
        if path.endswith("/issues"):
            return [pr]
        if path.endswith("/pulls/3/reviews"):
            if failure:
                raise watcher.GitHubAPIError("temporary review failure")
            return reviews
        if path.endswith("/issues/comments") or path.endswith("/pulls/comments"):
            return []
        raise AssertionError(path)

    def request(path, token, params=None):
        if path.endswith("/pulls/3"):
            return pr
        if path.endswith("/actions/runs"):
            return {"workflow_runs": []}
        raise AssertionError(path)

    with patch.object(watcher, "collection", side_effect=collection), patch.object(
        watcher, "request_json", side_effect=request
    ), patch.object(watcher, "utc_now", return_value=now):
        events, errors, warnings, complete = watcher.scan_repository("acme/project", "token", state, 24)
    assert complete is not (failure or incomplete)
    return [x for x in events if x["kind"] == "pull_request_review"]


def test_same_review_id_and_submission_emits_state_change_once_across_reload():
    now, pr, reviews, state = fixture()
    assert [e["summary"]["state"] for e in scan(now, pr, reviews, state)] == ["APPROVED"]
    assert scan(now+timedelta(minutes=1), pr, reviews, state) == []
    state = json.loads(json.dumps(state))
    reviews[0]["state"] = "DISMISSED"
    observed = now+timedelta(minutes=2)
    pr["updated_at"] = observed.isoformat()
    events = scan(observed, pr, reviews, state)
    assert len(events) == 1
    event = events[0]
    assert event["summary"]["previous_state"] == "APPROVED"
    assert event["summary"]["state"] == "DISMISSED"
    assert event["summary"]["submitted_at"] == reviews[0]["submitted_at"]
    assert event["summary"]["state_observed_at"] == observed.isoformat()
    assert event["occurred_at"] is None
    assert event["updated_at"] == observed.isoformat()
    assert scan(observed+timedelta(minutes=1), pr, reviews, state) == []
    report = watcher.render_markdown({"owner":"acme","generated_at":observed.isoformat(),
        "repository_count":1,"discovery_scope":"fixture","errors":{},"warnings":[],
        "repositories":["acme/project"],"events":events})
    assert "Previous state: APPROVED" in report and "State observed at:" in report


def test_legacy_seen_baselines_current_review_without_inventing_prior_state():
    now, pr, reviews, state = fixture()
    state["seen"]["acme/project:"+watcher.event_key("pull_request_review",30,reviews[0]["submitted_at"])] = now.isoformat()
    reviews[0]["state"] = "DISMISSED"
    assert scan(now,pr,reviews,state) == []
    reviews[0]["state"] = "APPROVED"
    events = scan(now+timedelta(minutes=1),pr,reviews,state)
    assert len(events)==1 and events[0]["summary"]["previous_state"]=="DISMISSED"


def test_failed_review_poll_does_not_discard_last_observation():
    now, pr, reviews, state = fixture()
    assert len(scan(now,pr,reviews,state))==1
    assert scan(now+timedelta(minutes=1),pr,reviews,state,failure=True)==[]
    reviews[0]["state"]="DISMISSED"
    events=scan(now+timedelta(minutes=2),pr,reviews,state)
    assert len(events)==1 and events[0]["summary"]["previous_state"]=="APPROVED"


def test_new_reviews_still_emit_as_submissions_and_repeat_deduplicates():
    now, pr, reviews, state=fixture()
    assert len(scan(now,pr,reviews,state))==1
    reviews.append(dict(reviews[0],id=31,state="CHANGES_REQUESTED"))
    events=scan(now+timedelta(minutes=1),pr,reviews,state)
    assert [e["id"] for e in events]==[31]
    assert events[0]["occurred_at"]==reviews[1]["submitted_at"]
    assert scan(now+timedelta(minutes=2),pr,reviews,state)==[]


def test_state_change_back_is_not_suppressed_by_historical_value():
    now,pr,reviews,state=fixture()
    assert len(scan(now,pr,reviews,state))==1
    reviews[0]["state"]="DISMISSED"
    assert len(scan(now+timedelta(minutes=1),pr,reviews,state))==1
    reviews[0]["state"]="APPROVED"
    events=scan(now+timedelta(minutes=2),pr,reviews,state)
    assert len(events)==1 and events[0]["summary"]["previous_state"]=="DISMISSED"


def test_conflicting_versions_in_same_collection_are_not_ordered_as_transitions():
    now, pr, reviews, state = fixture()
    assert len(scan(now,pr,reviews,state)) == 1
    contradictory = [reviews[0], dict(reviews[0],state="DISMISSED")]
    assert scan(now+timedelta(minutes=1),pr,contradictory,state,incomplete=True) == []
    assert state["last_successful_scan"] == now.isoformat()
    reviews[0]["state"]="DISMISSED"
    events=scan(now+timedelta(minutes=2),pr,reviews,state)
    assert len(events)==1 and events[0]["summary"]["previous_state"]=="APPROVED"
