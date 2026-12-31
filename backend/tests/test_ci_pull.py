"""A box behind NAT pulls `suite_green` from GitHub check-runs (GRPH-1822).

The loop writes the attestation itself. Zero check-runs is not a green suite, a
still-running head writes nothing, and a missing or rejected token is a sentence
on the done refusal and on `/health` — not silence.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import pathlib
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from app.config import settings
from app.models import utcnow
from app.services import ci_pull, items as items_svc

PR = "https://github.com/asc-me/graphban/pull/1822"
ROOT = pathlib.Path(__file__).resolve().parents[2]


def _sha(tag: str) -> str:
    return hashlib.sha1(tag.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _quiet_pull(monkeypatch):
    """Observations are process-global. A leaked sentence would change a later
    file's refusal for the same commit, and a real token would call GitHub."""
    ci_pull.reset_state()
    monkeypatch.setattr(settings, "github_token", "test-token", raising=False)
    monkeypatch.setattr(settings, "pr_cooldown_seconds", 60, raising=False)
    yield
    ci_pull.reset_state()


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


class _Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = {} if body is None else body
        self.headers = headers or {}

    def json(self):
        return self._body


class _Calls(list):
    """The calls a test's responder answered. `owed` holds the ones answered here."""

    def __init__(self):
        super().__init__()
        self.owed = []


def _github(monkeypatch, responder, *, owed=True):
    """Serve GitHub from `responder`.

    A green head is asked what it still owes before a pass is written (GRPH-3031): its
    workflow runs, the pull request's base, and what that branch requires. With `owed` left
    True those are answered here, as a head that owes nothing, and kept out of the returned
    calls, so a test about something else states only its own route. The tests of that read
    pass `owed=False` and answer all of it.
    """
    calls = _Calls()
    green: set[str] = set()   # heads whose check-runs route answered 200
    last = {"runs": False}

    def nothing_owed(url):
        after_runs, last["runs"] = last["runs"], False
        if "/actions/runs?head_sha=" in url:
            if url.split("head_sha=")[1].split("&")[0] not in green:
                return None   # the Actions fallback: the responder's
            last["runs"] = True
            return _Resp(200, {"total_count": 0, "workflow_runs": []})
        if "/pulls/" in url and after_runs:
            return _Resp(200, {"base": {"ref": "main"}})
        if "/branches/" in url:
            return _Resp(200, {"name": "main", "protection": {"enabled": False}})
        return None

    def get(url, headers=None, timeout=None):
        call = {"url": url, "headers": headers or {}, "timeout": timeout}
        answer = nothing_owed(url) if owed else None
        if answer is not None:
            calls.owed.append(call)
            return answer
        calls.append(call)
        answer = responder(url, headers or {})
        if "/check-runs" in url and answer.status_code == 200:
            green.add(url.split("/commits/")[1].split("/")[0])
        return answer

    monkeypatch.setattr(ci_pull.httpx, "get", get)
    return calls


def _check(name, status="completed", conclusion="success", url="https://github.com/runs/1"):
    return {"name": name, "status": status, "conclusion": conclusion, "html_url": url}


def _body(*runs, total=None):
    return {"total_count": len(runs) if total is None else total, "check_runs": list(runs)}


def _item(db, *, status="review", head=None, github_url=PR, evidence=None):
    item = items_svc.create_item(db, project_id="core", title="pull me", status=status)
    fields = {"head_commit": head or _sha("default"), "github_url": github_url or ""}
    if evidence:
        fields["evidence"] = evidence
    # Commit the head through the service. Setting it on the object and then calling
    # update_item would commit a freshly loaded row and drop the uncommitted head.
    item = items_svc.update_item(db, item.id, **fields)
    item.pr_linked_at = utcnow() - timedelta(hours=2)
    db.commit()
    db.refresh(item)
    return item


def _suite(item):
    out = []
    for receipt in items_svc.attestation_receipts(item.evidence):
        preds = [p for p in receipt.get("predicates") or []
                 if isinstance(p, dict) and p.get("name") == items_svc.CI_PREDICATE]
        if preds:
            out.append((receipt, preds))
    return out


def _ok(url, headers, runs):
    return _Resp(200, _body(*runs))


# ---- a finished green head -----------------------------------------------------------

def test_all_green_writes_one_pass_and_the_item_can_reach_done(db, monkeypatch):
    head = "AbCdEf12" + "a" * 32
    item = _item(db, head=head)
    calls = _github(monkeypatch, lambda url, headers: _ok(
        url, headers, [_check("test", url="https://github.com/asc-me/graphban/runs/9")]))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    [(receipt, preds)] = _suite(item)
    assert receipt["adapter"] == "github-checks"
    assert receipt["commit"] == head  # the gate matches the recorded string, not a lowercased sha
    assert receipt["branch"] == ""
    assert preds == [{"name": "suite_green", "passed": True,
                      "detail": "all 1 check-runs completed and none failed"}]
    assert receipt["run_ref"] == "https://github.com/asc-me/graphban/runs/9"
    assert calls[0]["headers"]["Authorization"] == "Bearer test-token"
    assert f"/commits/{head.lower()}/check-runs" in calls[0]["url"]
    assert "scans_clean" not in str(receipt["predicates"])
    done = items_svc.update_item(db, item.id, status="done")
    assert done.status == "done"
    assert items_svc.CI_PREDICATE in items_svc.attested_predicates(done.evidence, commit=head)
    # A pass is the answer. A later wake does not ask for its checks again (the done item's
    # PR is now asked whether it merged, GRPH-3035, which is not a checks read).
    ci_pull.run_once(db, now=10_000)
    assert len([c for c in calls if "/pulls/" not in c["url"]]) == 1


def test_one_fetch_covers_every_review_item_at_that_head(db, monkeypatch):
    head = _sha("shared")
    first = _item(db, head=head)
    second = _item(db, head=head)
    calls = _github(monkeypatch, lambda url, headers: _ok(url, headers, [_check("test")]))
    ci_pull.run_once(db, now=0)
    assert len(calls) == 1
    for item in (first, second):
        db.refresh(item)
        assert _suite(item)[0][1][0]["passed"] is True


@pytest.mark.parametrize("conclusion", [
    "failure", "cancelled", "timed_out", "action_required", "startup_failure",
])
def test_a_completed_failure_is_suite_green_failed_and_names_the_check(db, monkeypatch, conclusion):
    head = _sha(conclusion)
    item = _item(db, head=head)
    calls = _github(monkeypatch, lambda url, headers: _ok(url, headers, [
        _check("unit", conclusion=conclusion, url=f"https://github.com/runs/{conclusion}"),
        _check("lint", conclusion="success"),
    ]))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    [(receipt, preds)] = _suite(item)
    assert preds[0]["passed"] is False
    assert preds[0]["name"] == "suite_green"
    assert f"failing check: unit ({conclusion})" in preds[0]["detail"]
    assert receipt["run_ref"] == f"https://github.com/runs/{conclusion}"
    # The bounce a reviewer hits (GRPH-1410): the failed receipt is the answer,
    # and the check's name is the reason. `update_item` stops earlier, on the
    # failing attestation, once any passing receipt is absent.
    with pytest.raises(items_svc.PRCINotGreen) as exc:
        items_svc.refuse_if_pr_cooling_down(db, item, [], commit=head)
    assert f"unit ({conclusion})" in str(exc.value)
    assert "BOUNCE" in str(exc.value)


def test_a_rerun_that_passes_at_the_same_head_is_pulled(db, monkeypatch):
    """GRPH-2745. A recorded failure keeps the head on the poll gap. The later
    green attempt is written, and sign_off's suite_green check reads that pass.
    A pass is not polled again. A still-red re-read does not append a second
    failure — evidence would grow once a minute for a PR that stays red."""
    head = _sha("rerun-green")
    item = _item(db, head=head)
    state = {"conclusion": "failure"}

    def responder(url, headers):
        return _ok(url, headers, [_check(
            "e2e", conclusion=state["conclusion"],
            url="https://github.com/asc-me/graphban/actions/runs/51159757791")])

    calls = _github(monkeypatch, responder)
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert [p["passed"] for _, preds in _suite(item) for p in preds] == [False]
    with pytest.raises(items_svc.PRCINotGreen) as exc:
        items_svc.refuse_if_pr_cooling_down(db, item, [], commit=head)
    assert "e2e (failure)" in str(exc.value)

    # Inside the gap the failed head is not fetched again.
    ci_pull.run_once(db, now=59)
    assert len(calls) == 1
    # A re-read that is still red polls, and does not write the failure twice.
    ci_pull.run_once(db, now=60)
    db.refresh(item)
    assert len(calls) == 2
    assert [p["passed"] for _, preds in _suite(item) for p in preds] == [False]

    state["conclusion"] = "success"
    ci_pull.run_once(db, now=120)
    db.refresh(item)
    assert len(calls) == 3
    flags = [p["passed"] for _, preds in _suite(item) for p in preds]
    assert flags == [False, True]
    # The check sign_off calls. The earlier failure stays on the item; the
    # newer pass is what the gate reads, so this does not raise.
    assert items_svc.refuse_if_pr_cooling_down(db, item, [], commit=head) == []
    assert items_svc.CI_PREDICATE in items_svc.attested_predicates(
        item.evidence, commit=head)

    ci_pull.run_once(db, now=10_000)
    assert len(calls) == 3


def test_skipped_beside_success_is_still_a_pass(db, monkeypatch):
    item = _item(db, head=_sha("skipped"))
    _github(monkeypatch, lambda url, headers: _ok(url, headers, [
        _check("test"), _check("optional", conclusion="skipped"),
        _check("note", conclusion="neutral"),
    ]))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item)[0][1][0]["passed"] is True


# ---- not an answer yet ---------------------------------------------------------------

def test_checks_still_running_write_nothing(db, monkeypatch):
    item = _item(db, head=_sha("running"))
    before = list(item.evidence or [])
    _github(monkeypatch, lambda url, headers: _ok(url, headers, [
        _check("test", status="in_progress", conclusion=""),
    ]))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert list(item.evidence or []) == before
    assert ci_pull.last_error() == ""
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert "GitHub checks for this head are still running" in str(exc.value)
    assert "in progress" not in str(exc.value)
    with pytest.raises(items_svc.PRCINotGreen) as cooled:
        items_svc.refuse_if_pr_cooling_down(db, item, [], commit=item.head_commit)
    assert "still running" in str(cooled.value)
    assert "in progress" not in str(cooled.value)


def test_a_running_check_blocks_a_verdict_even_when_another_check_failed(db, monkeypatch):
    """The acceptance rule is that a still-running head writes nothing, including when
    a sibling has already failed. The failure is recorded once every check has finished."""
    item = _item(db, head=_sha("mixed"))
    before = list(item.evidence or [])
    _github(monkeypatch, lambda url, headers: _ok(url, headers, [
        _check("unit", conclusion="failure"),
        _check("lint", status="in_progress", conclusion=""),
    ]))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert list(item.evidence or []) == before
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert "still running" in str(exc.value)
    assert "failing check" not in str(exc.value)


def test_zero_check_runs_is_not_a_green_suite(db, monkeypatch):
    item = _item(db, head=_sha("empty"))
    _github(monkeypatch, lambda url, headers: _Resp(200, {"total_count": 0, "check_runs": []}))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    assert items_svc.has_valid_attestation(item.evidence, commit=item.head_commit) is False
    assert ci_pull.last_error() == ""
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert "no check-runs were found" in str(exc.value)
    with pytest.raises(items_svc.PRCINotGreen) as cooled:
        items_svc.refuse_if_pr_cooling_down(db, item, [], commit=item.head_commit)
    assert "no check-runs were found" in str(cooled.value)
    assert "no CI run has reported suite_green" in str(cooled.value)


def test_a_head_is_not_polled_more_than_once_a_minute(db, monkeypatch):
    item = _item(db, head=_sha("floor"))
    calls = _github(monkeypatch, lambda url, headers: _ok(url, headers, [
        _check("test", status="queued", conclusion=""),
    ]))
    ci_pull.run_once(db, now=0)
    ci_pull.run_once(db, now=59)
    assert len(calls) == 1
    ci_pull.run_once(db, now=60)
    assert len(calls) == 2
    db.refresh(item)
    assert _suite(item) == []


def test_a_slower_setting_slows_the_poll(db, monkeypatch):
    monkeypatch.setattr(settings, "ci_pull_seconds", 300, raising=False)
    _item(db, head=_sha("slow"))
    calls = _github(monkeypatch, lambda url, headers: _ok(url, headers, [
        _check("test", status="queued", conclusion=""),
    ]))
    ci_pull.run_once(db, now=0)
    ci_pull.run_once(db, now=60)
    assert len(calls) == 1
    ci_pull.run_once(db, now=300)
    assert len(calls) == 2


# ---- the token, and a list that is not the whole list --------------------------------

def test_github_401_writes_nothing_and_names_the_token(db, client, monkeypatch):
    item = _item(db, head=_sha("denied"))
    _github(monkeypatch, lambda url, headers: _Resp(401, {}))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    error = client.get("/health").json()["ci_pull"]["last_error"]
    assert error == "the box could not read GitHub checks: GitHub answered 401"
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert error in str(exc.value)


def test_no_token_makes_no_request_and_says_so(db, client, monkeypatch):
    monkeypatch.setattr(settings, "github_token", "", raising=False)
    item = _item(db, head=_sha("notoken"))
    calls = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("test"))))
    ci_pull.run_once(db, now=0)
    assert calls == []
    db.refresh(item)
    assert _suite(item) == []
    error = client.get("/health").json()["ci_pull"]["last_error"]
    assert error == ci_pull.NO_TOKEN
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert error in str(exc.value)


def _as_another_worker():
    """A non-leader has none of the leader's locals. Plant that emptiness so a
    read that consults this process, instead of `ci_pull_notes`, fails closed."""
    ci_pull._last_error = None
    ci_pull._observations = {}


@pytest.mark.parametrize("case,sentence,on_health", [
    ("401", "GitHub answered 401", True),
    ("404", "GitHub answered 404", True),
    ("notoken", "no token is set", True),
    ("zero", "no check-runs were found", False),
    ("running", "still running", False),
    ("truncated", "truncated", True),
])
def test_a_worker_that_did_not_run_the_loop_still_names_why(
        db, client, monkeypatch, case, sentence, on_health):
    """Compose runs N workers. The loop is the leader's. `/health` and the done
    refusal land on whichever worker the request hits, and that worker's module
    globals are empty. The sentence has to be the row."""
    if case == "notoken":
        monkeypatch.setattr(settings, "github_token", "", raising=False)
    if case == "truncated":
        monkeypatch.setattr(ci_pull, "MAX_PAGES", 1)
    item = _item(db, head=_sha(f"worker-{case}"))

    def responder(url, headers):
        if case == "401":
            return _Resp(401, {})
        if case == "404":
            return _Resp(404, {})
        if case == "zero":
            return _Resp(200, {"total_count": 0, "check_runs": []})
        if case == "running":
            return _Resp(200, _body(_check("test", status="in_progress", conclusion="")))
        if case == "truncated":
            return _Resp(200, {"total_count": 150, "check_runs": [_check("only")]})
        return _Resp(200, _body(_check("test")))

    _github(monkeypatch, responder)
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    _as_another_worker()
    error = client.get("/health").json()["ci_pull"]["last_error"]
    if on_health:
        assert sentence in (error or "")
    else:
        assert error == ""
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert sentence in str(exc.value)
    assert "nothing has attested it" in str(exc.value)


def test_github_404_writes_nothing_and_names_the_miss(db, client, monkeypatch):
    item = _item(db, head=_sha("missing"))
    _github(monkeypatch, lambda url, headers: _Resp(404, {}))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    error = client.get("/health").json()["ci_pull"]["last_error"]
    assert error == "the box could not read GitHub checks: GitHub answered 404"
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert error in str(exc.value)


def test_a_401_does_not_keep_calling_the_heads_after_it(db, monkeypatch):
    _item(db, head=_sha("first-401"), github_url="https://github.com/one/alpha/pull/1")
    _item(db, head=_sha("second-401"), github_url="https://github.com/two/beta/pull/2")
    calls = _github(monkeypatch, lambda url, headers: _Resp(401, {}))
    ci_pull.run_once(db, now=0)
    assert len(calls) == 1
    assert "401" in (ci_pull.last_error() or "")


def test_a_404_does_not_stop_the_next_repository(db, monkeypatch):
    _item(db, head=_sha("gone"), github_url="https://github.com/one/alpha/pull/1")
    kept = _item(db, head=_sha("kept"), github_url="https://github.com/two/beta/pull/2")

    def responder(url, headers):
        if "/one/alpha/" in url:
            return _Resp(404, {})
        return _Resp(200, _body(_check("test")))

    calls = _github(monkeypatch, responder)
    ci_pull.run_once(db, now=0)
    assert len(calls) == 2
    db.refresh(kept)
    assert _suite(kept)[0][1][0]["passed"] is True


def test_a_rate_limit_records_one_github_rate_limited_event(db, monkeypatch):
    from sqlalchemy import select
    from app.models import Event
    _item(db, head=_sha("limited-event"))
    calls = _github(monkeypatch, lambda url, headers: _Resp(
        403, {}, {"Retry-After": "120", "X-RateLimit-Limit": "5000",
                  "X-RateLimit-Remaining": "0"}))
    ci_pull.run_once(db, now=0)
    ci_pull.run_once(db, now=30)
    assert len(calls) == 1
    rows = db.scalars(select(Event).where(Event.action == "github_rate_limited")).all()
    assert len(rows) == 1
    meta = rows[0].meta
    assert meta["limit"] == 5000 and meta["identity"] and meta["reset_at"].endswith("Z")
    assert "token" not in str(meta).lower()


def test_rate_limit_backs_off_and_then_attests(db, monkeypatch):
    item = _item(db, head=_sha("limited"))
    seen = {"n": 0}

    def responder(url, headers):
        seen["n"] += 1
        if seen["n"] == 1:
            return _Resp(429, {}, {"Retry-After": "120"})
        return _Resp(200, _body(_check("test")))

    calls = _github(monkeypatch, responder)
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert len(calls) == 1 and _suite(item) == []
    assert "rate limited" in (ci_pull.last_error() or "")
    ci_pull.run_once(db, now=30)
    assert len(calls) == 1
    ci_pull.run_once(db, now=121)
    db.refresh(item)
    assert len(calls) == 2
    assert _suite(item)[0][1][0]["passed"] is True


def test_a_failure_on_page_two_is_not_a_pass(db, monkeypatch):
    item = _item(db, head=_sha("paged"))

    def responder(url, headers):
        if url.endswith("page=1"):
            return _Resp(200, {"total_count": 2, "check_runs": [_check("unit")]})
        return _Resp(200, {"total_count": 2, "check_runs": [
            _check("lint", conclusion="failure", url="https://github.com/runs/lint")]})

    _github(monkeypatch, responder)
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    pred = _suite(item)[0][1][0]
    assert pred["passed"] is False
    assert "lint (failure)" in pred["detail"]


def test_a_truncated_list_is_not_a_green_suite(db, monkeypatch):
    monkeypatch.setattr(ci_pull, "MAX_PAGES", 1)
    item = _item(db, head=_sha("cut"))
    _github(monkeypatch, lambda url, headers: _Resp(
        200, {"total_count": 150, "check_runs": [_check("only")]}))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    assert items_svc.has_valid_attestation(item.evidence, commit=item.head_commit) is False
    error = ci_pull.last_error()
    assert error == "the box could not read GitHub checks: the check-run list was truncated"
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert error in str(exc.value)


# ---- who gets polled -----------------------------------------------------------------

def test_backlog_already_answered_and_gitlab_are_not_fetched(db, monkeypatch):
    """An answered head is not read for a verdict. Since GRPH-3036 it gets one timing-only
    read (after the verdict reads), which writes nothing on the item."""
    _item(db, status="backlog", head=_sha("backlog"))
    answered = _sha("answered")
    answered_item = _item(db, head=answered, evidence=[{
        "kind": "attestation", "adapter": "github-actions", "commit": answered,
        "predicates": [{"name": "suite_green", "passed": True, "detail": "ok"}],
    }])
    _item(db, head=_sha("gitlab"),
          github_url="https://gitlab.com/acme/widget/-/merge_requests/4")
    wanted = _item(db, head=_sha("wanted"))
    calls = _github(monkeypatch, lambda url, headers: _ok(url, headers, [_check("test")]))
    before = list(answered_item.evidence)
    ci_pull.run_once(db, now=0)
    assert len(calls) == 2
    assert wanted.head_commit in calls[0]["url"]
    assert answered in calls[1]["url"]
    db.refresh(answered_item)
    assert answered_item.evidence == before


def test_a_pull_request_url_in_evidence_is_enough(db, monkeypatch):
    head = _sha("evidence-url")
    item = _item(db, head=head, github_url="", evidence=[{
        "kind": "url", "url": PR, "detail": "PR",
    }])
    calls = _github(monkeypatch, lambda url, headers: _ok(url, headers, [_check("test")]))
    ci_pull.run_once(db, now=0)
    assert len(calls) == 1 and "asc-me/graphban" in calls[0]["url"]
    db.refresh(item)
    assert _suite(item)[0][1][0]["passed"] is True


def test_a_recorded_github_url_with_no_evidence_is_enough(db, monkeypatch):
    item = _item(db, head=_sha("recorded"), github_url=PR, evidence=None)
    calls = _github(monkeypatch, lambda url, headers: _ok(url, headers, [_check("test")]))
    ci_pull.run_once(db, now=0)
    assert len(calls) == 1
    db.refresh(item)
    assert _suite(item)[0][1][0]["passed"] is True


def test_health_says_the_loop_has_not_looked_until_a_pass_finishes(client):
    assert client.get("/health").json()["ci_pull"]["last_error"] is None


def test_a_pass_with_nothing_to_pull_clears_the_error(db, client, monkeypatch):
    ci_pull.run_once(db, now=0)
    assert client.get("/health").json()["ci_pull"]["last_error"] == ""


# ---- a token that cannot read check-runs (GRPH-1921) ---------------------------------
#
# A fine-grained token has no Checks permission GitHub will grant it, so
# `commits/{sha}/check-runs` answers 403 whatever else it can read. The head is
# then read from Actions instead: `actions/runs?head_sha=` plus each run's
# `/jobs`. Same judge, same attestation, same adapter.

RUN_URL = "https://github.com/asc-me/graphban/actions/runs/77"


def _run(run_id=77, name="ci", status="completed", conclusion="success", url=RUN_URL):
    return {"id": run_id, "name": name, "status": status, "conclusion": conclusion,
            "html_url": url}


def _runs_body(*runs, total=None):
    return {"total_count": len(runs) if total is None else total,
            "workflow_runs": list(runs)}


def _jobs_body(*jobs, total=None):
    return {"total_count": len(jobs) if total is None else total, "jobs": list(jobs)}


def _actions(monkeypatch, jobs_by_run, *, runs=None, checks_status=403):
    """Route check-runs to `checks_status` and serve Actions from `jobs_by_run`.

    `jobs_by_run` maps a run id to that run's jobs. `runs` defaults to one
    completed run per id, so a test states only the jobs it cares about.
    """
    ids = list(jobs_by_run)
    if runs is None:
        runs = [_run(rid) for rid in ids]

    def responder(url, headers):
        if "/check-runs" in url:
            return _Resp(checks_status, {})
        if "/actions/runs?" in url:
            return _Resp(200, _runs_body(*runs))
        for rid in ids:
            if f"/actions/runs/{rid}/jobs" in url:
                return _Resp(200, _jobs_body(*jobs_by_run[rid]))
        return _Resp(404, {})

    return _github(monkeypatch, responder)


def test_a_403_on_check_runs_falls_through_to_actions_and_attests_green(db, monkeypatch):
    head = "AbCdEf34" + "b" * 32
    item = _item(db, head=head)
    calls = _actions(monkeypatch, {
        77: [_check("test", url=f"{RUN_URL}/job/1")],
    })
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    [(receipt, preds)] = _suite(item)
    assert receipt["adapter"] == "github-checks"
    assert receipt["commit"] == head
    assert preds == [{"name": "suite_green", "passed": True,
                      "detail": "all 1 jobs completed and none failed"}]
    # The run URL points at the Actions run, not at the job inside it.
    assert receipt["run_ref"] == RUN_URL
    # Check-runs is still tried first; Actions is the fallback, not the route.
    assert "/check-runs" in calls[0]["url"]
    assert f"/actions/runs?head_sha={head.lower()}" in calls[1]["url"]
    assert f"/actions/runs/77/jobs" in calls[2]["url"]
    assert calls[2]["headers"]["Authorization"] == "Bearer test-token"
    # The 403 that fell through is not a problem to report: Actions answered.
    assert ci_pull.last_error() == ""
    done = items_svc.update_item(db, item.id, status="done")
    assert done.status == "done"
    assert items_svc.CI_PREDICATE in items_svc.attested_predicates(done.evidence, commit=head)


def test_a_token_that_reads_check_runs_never_reads_actions_jobs(db, monkeypatch):
    item = _item(db, head=_sha("classic-token"))
    calls = _github(monkeypatch, lambda url, headers: _ok(url, headers, [_check("test")]))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    [(_, preds)] = _suite(item)
    assert preds == [{"name": "suite_green", "passed": True,
                      "detail": "all 1 check-runs completed and none failed"}]
    assert len(calls) == 1
    assert "actions" not in calls[0]["url"]
    # The head's runs are listed (GRPH-3031); no run is opened for its jobs.
    assert any("/actions/runs?head_sha=" in call["url"] for call in calls.owed)
    assert not any("/jobs" in call["url"] for call in calls.owed)


@pytest.mark.parametrize("conclusion", sorted(ci_pull.FAIL_CONCLUSIONS))
def test_a_completed_actions_job_that_failed_names_that_job(db, monkeypatch, conclusion):
    item = _item(db, head=_sha(f"actions-{conclusion}"))
    _actions(monkeypatch, {77: [
        _check("postgres"),
        _check("test", conclusion=conclusion, url=f"{RUN_URL}/job/2"),
    ]})
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    [(receipt, preds)] = _suite(item)
    assert preds == [{"name": "suite_green", "passed": False,
                      "detail": f"failing job: test ({conclusion})"}]
    assert receipt["run_ref"] == RUN_URL
    assert ci_pull.last_error() == ""


def test_an_actions_job_still_running_writes_nothing(db, monkeypatch):
    item = _item(db, head=_sha("actions-running"))
    _actions(monkeypatch, {77: [
        _check("test"),
        _check("lint", status="in_progress", conclusion=""),
    ]})
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    assert items_svc.has_valid_attestation(item.evidence, commit=item.head_commit) is False
    assert ci_pull.last_error() == ""
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert "still running" in str(exc.value)


def test_a_queued_run_with_no_jobs_yet_writes_nothing(db, monkeypatch):
    """A run that has not produced a job is not an empty, therefore green, list."""
    item = _item(db, head=_sha("actions-queued"))
    _actions(monkeypatch, {77: []}, runs=[_run(77, status="queued", conclusion="")])
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert "still running" in str(exc.value)


def test_zero_actions_runs_is_not_a_green_suite(db, monkeypatch):
    item = _item(db, head=_sha("actions-noruns"))
    calls = _actions(monkeypatch, {}, runs=[])
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    assert items_svc.has_valid_attestation(item.evidence, commit=item.head_commit) is False
    # An absent head is not a fault in the token, so it is not on `/health`.
    assert ci_pull.last_error() == ""
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert "no workflow runs were found" in str(exc.value)
    # The runs list was read and answered empty; the jobs call needs a run id.
    assert any("/actions/runs?" in call["url"] for call in calls)
    assert not any("/jobs" in call["url"] for call in calls)


def test_a_failure_in_a_later_run_names_that_run(db, monkeypatch):
    """Two workflows at one head: the green one must not hide the red one."""
    item = _item(db, head=_sha("actions-two-runs"))
    _actions(monkeypatch, {
        77: [_check("test")],
        88: [_check("lint", conclusion="failure", url="https://github.com/r/88/job/1")],
    }, runs=[
        _run(77, url="https://github.com/asc-me/graphban/actions/runs/77"),
        _run(88, name="lint", url="https://github.com/asc-me/graphban/actions/runs/88"),
    ])
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    [(receipt, preds)] = _suite(item)
    assert preds == [{"name": "suite_green", "passed": False,
                      "detail": "failing job: lint (failure)"}]
    assert receipt["run_ref"] == "https://github.com/asc-me/graphban/actions/runs/88"


def test_a_rate_limited_403_does_not_fall_through_to_actions(db, monkeypatch):
    """A spent budget is not a missing permission: retrying Actions would spend
    the same budget twice and report a green head that was never read."""
    item = _item(db, head=_sha("actions-ratelimit"))
    calls = _github(monkeypatch, lambda url, headers: _Resp(
        403, {}, headers={"retry-after": "30"}))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    assert all("/actions/" not in call["url"] for call in calls)
    assert "rate limited" in (ci_pull.last_error() or "")


def test_a_truncated_workflow_run_list_is_not_a_green_suite(db, monkeypatch):
    monkeypatch.setattr(ci_pull, "MAX_PAGES", 1)
    item = _item(db, head=_sha("actions-truncated"))

    def responder(url, headers):
        if "/check-runs" in url:
            return _Resp(403, {})
        return _Resp(200, _runs_body(_run(1), total=150))

    _github(monkeypatch, responder)
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    assert "truncated" in (ci_pull.last_error() or "")


def test_a_token_that_can_read_neither_route_names_the_permission(db, client, monkeypatch):
    item = _item(db, head=_sha("actions-both-403"))
    calls = _github(monkeypatch, lambda url, headers: _Resp(403, {}))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    error = client.get("/health").json()["ci_pull"]["last_error"]
    assert "neither check-runs nor Actions runs" in error
    assert "Actions: Read" in error
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert "Actions: Read" in str(exc.value)
    # Both routes were tried, so the sentence is about the token and not a guess.
    assert any("/check-runs" in call["url"] for call in calls)
    assert any("/actions/runs?" in call["url"] for call in calls)


# ---- what a green-looking head still owes (GRPH-3031) --------------------------------
#
# The head shows the entries that have registered, not the ones it owes. `overlap` can
# finish before the CI workflow has created a job, and that head is not green.

OVERLAP_URL = "https://github.com/asc-me/graphban/actions/runs/66"


def _listed(run, *, number=1822, base="main"):
    """A workflow run that lists the pull request it ran for, with its base."""
    return {**run, "pull_requests": [{"number": number, "base": {"ref": base}}]}


def _owing(monkeypatch, *, checks=None, runs=(), jobs=None, required=("CI",), statuses=(),
           refuse=(), status=403, base="main"):
    """Every route the owed read uses. `checks` None is a token that cannot read check-runs,
    so `jobs` (run id -> jobs) is read. `refuse` names routes that answer `status`."""
    def responder(url, headers):
        path = url.split("api.github.com/repos/asc-me/graphban")[1].split("?")[0]
        route = next((name for name, hit in (
            ("checks", path.endswith("/check-runs")),
            ("statuses", path.endswith("/status")),
            ("jobs", path.endswith("/jobs")),
            ("runs", path == "/actions/runs"),
            ("pulls", path.startswith("/pulls/")),
            ("branches", path.startswith("/branches/"))) if hit), None)
        assert route, f"unexpected call {url}"
        if route in refuse:
            return _Resp(status, {})
        if route == "checks":
            return _Resp(403, {}) if checks is None else _Resp(200, _body(*checks))
        if route == "statuses":
            return _Resp(200, {"state": "pending", "statuses": list(statuses)})
        if route == "jobs":
            # Paged as GitHub pages it: 100 a page, `total_count` the whole run (GRPH-3231).
            listed = jobs[int(path.split("/")[-2])]
            page = int(parse_qs(urlsplit(url).query).get("page", ["1"])[0])
            return _Resp(200, _jobs_body(*listed[(page - 1) * 100:page * 100],
                                         total=len(listed)))
        if route == "runs":
            return _Resp(200, _runs_body(*runs))
        if route == "pulls":
            return _Resp(200, {"base": {"ref": base}})
        assert path == f"/branches/{base}"
        return _Resp(200, {"name": base, "protection": {
            "enabled": bool(required),
            "required_status_checks": {"contexts": list(required), "checks": []}}})

    return _github(monkeypatch, responder, owed=False)


def _refusal(db, item) -> str:
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    return str(exc.value)


def _pulled(db, item, now=0):
    ci_pull.run_once(db, now=now)
    db.refresh(item)
    return [preds[0] for _, preds in _suite(item)]


def test_a_lone_overlap_check_waits_for_the_required_ci(db, monkeypatch):
    item = _item(db, head=_sha("owed-overlap"))
    _owing(monkeypatch, checks=[_check("overlap")], runs=[_run(66, name="overlap")])
    assert _pulled(db, item) == []
    assert "waiting for required check CI" in _refusal(db, item)
    # A head that is waiting is not a fault in the token.
    assert ci_pull.last_error() == ""


def test_the_actions_route_waits_for_the_required_ci_too(db, monkeypatch):
    item = _item(db, head=_sha("owed-overlap-actions"))
    _owing(monkeypatch, runs=[_run(66, name="overlap")], jobs={66: [_check("overlap")]})
    assert _pulled(db, item) == []
    refusal = _refusal(db, item)
    assert "waiting for required check CI" in refusal
    # A check posted by another app is invisible to this token, so the wait says so.
    assert "Checks: Read" in refusal


@pytest.mark.parametrize("state", ["queued", "pending", "waiting", "requested", "in_progress"])
def test_a_workflow_run_with_no_jobs_yet_holds_the_pass(db, monkeypatch, state):
    item = _item(db, head=_sha(f"owed-{state}"))
    _owing(monkeypatch, checks=[_check("overlap")], required=(), runs=[
        _run(66, name="overlap"), _run(77, status=state, conclusion=None)])
    assert _pulled(db, item) == []
    assert f"waiting for workflow run ci ({state})" in _refusal(db, item)


def test_an_actions_run_whose_visible_jobs_are_done_but_is_still_going_holds_the_pass(
        db, monkeypatch):
    """A job behind `needs:` is not listed until what it needs has finished."""
    item = _item(db, head=_sha("owed-needs"))
    _owing(monkeypatch, required=(), jobs={77: [_check("changes")]},
           runs=[_run(77, status="in_progress", conclusion=None)])
    assert _pulled(db, item) == []
    assert "waiting for workflow run ci (in_progress)" in _refusal(db, item)


@pytest.mark.parametrize("route", ["checks", "actions"])
def test_a_head_that_owes_nothing_is_written_as_before(db, monkeypatch, route):
    item = _item(db, head=_sha(f"owed-none-{route}"))
    entries = [_check("overlap"), _check("CI")]
    runs = [_listed(_run(66, name="overlap", url=OVERLAP_URL)), _listed(_run(77))]
    if route == "checks":
        calls = _owing(monkeypatch, checks=entries, runs=runs)
        noun = "check-runs"
    else:
        calls = _owing(monkeypatch, runs=runs, jobs={66: entries[:1], 77: entries[1:]})
        noun = "jobs"
    assert _pulled(db, item) == [{"name": "suite_green", "passed": True,
                                  "detail": f"all 2 {noun} completed and none failed"}]
    assert ci_pull.last_error() == ""
    # The runs named the base, so the pull request was not asked for it, and the runs the
    # Actions route had already listed were not listed twice.
    assert not any("/pulls/" in call["url"] for call in calls)
    assert sum("/actions/runs?" in call["url"] for call in calls) == 1
    assert items_svc.update_item(db, item.id, status="done").status == "done"


def test_the_pass_is_written_once_ci_registers_and_finishes(db, monkeypatch):
    item = _item(db, head=_sha("owed-then-green"))
    _owing(monkeypatch, checks=[_check("overlap")], runs=[_run(66, name="overlap")])
    assert _pulled(db, item) == []
    _owing(monkeypatch, checks=[_check("overlap"), _check("CI")],
           runs=[_run(66, name="overlap"), _run(77)])
    assert [p["passed"] for p in _pulled(db, item, now=60)] == [True]


def test_neither_read_writes_nothing_and_names_the_permission(db, client, monkeypatch):
    item = _item(db, head=_sha("owed-unread"))
    _owing(monkeypatch, checks=[_check("overlap")], refuse=("runs", "branches"))
    assert _pulled(db, item) == []
    error = client.get("/health").json()["ci_pull"]["last_error"]
    assert "Actions: Read" in error and "Contents: Read" in error
    assert error in _refusal(db, item)


def test_a_base_nobody_can_name_is_a_named_permission(db, monkeypatch):
    item = _item(db, head=_sha("owed-no-base"))
    _owing(monkeypatch, checks=[_check("overlap")], refuse=("runs", "pulls"))
    assert _pulled(db, item) == []
    assert "Actions: Read" in ci_pull.last_error()
    assert "Pull requests: Read" in ci_pull.last_error()


def test_an_unprotected_base_does_not_vouch_for_a_head_whose_runs_are_unread(db, monkeypatch):
    """Requiring nothing is not evidence that nothing is missing."""
    item = _item(db, head=_sha("owed-unprotected"))
    _owing(monkeypatch, checks=[_check("overlap")], required=(), refuse=("runs",))
    assert _pulled(db, item) == []
    assert "Actions: Read" in ci_pull.last_error()


@pytest.mark.parametrize("refused", ["runs", "branches", "pulls"])
def test_one_readable_source_is_enough(db, monkeypatch, refused):
    item = _item(db, head=_sha(f"owed-one-{refused}"))
    _owing(monkeypatch, checks=[_check("overlap"), _check("CI")], refuse=(refused,),
           runs=[_run(66, name="overlap"), _run(77)])
    assert [p["passed"] for p in _pulled(db, item)] == [True]
    assert ci_pull.last_error() == ""


def test_the_projects_base_branch_answers_when_the_pull_request_is_unread(db, monkeypatch):
    from app.models import Project
    item = _item(db, head=_sha("owed-project-base"))
    db.get(Project, "core").gitops_base_branch = "stable"
    db.commit()
    calls = _owing(monkeypatch, checks=[_check("overlap")], refuse=("pulls",), base="stable",
                   runs=[_run(66, name="overlap")])
    assert _pulled(db, item) == []
    assert any(call["url"].endswith("/branches/stable") for call in calls)
    assert "waiting for required check CI" in _refusal(db, item)


@pytest.mark.parametrize("route", ["checks", "actions"])
def test_a_failed_required_check_is_still_a_failed_suite(db, monkeypatch, route):
    item = _item(db, head=_sha(f"owed-red-{route}"))
    red = [_check("overlap"), _check("CI", conclusion="failure")]
    runs = [_run(77, conclusion="failure")]
    if route == "checks":
        _owing(monkeypatch, checks=red, runs=runs)
    else:
        _owing(monkeypatch, runs=runs, jobs={77: red})
    [pred] = _pulled(db, item)
    assert pred["passed"] is False and "CI (failure)" in pred["detail"]


def test_a_workflow_that_failed_without_a_job_is_a_failed_suite(db, monkeypatch):
    item = _item(db, head=_sha("owed-startup"))
    _owing(monkeypatch, checks=[_check("overlap")], required=(), runs=[
        _run(66, name="overlap"), _run(77, conclusion="startup_failure")])
    [pred] = _pulled(db, item)
    assert pred == {"name": "suite_green", "passed": False,
                    "detail": "failing workflow run: ci (startup_failure)"}


@pytest.mark.parametrize("state,passed", [
    ("success", [True]), ("failure", [False]), ("error", [False]), ("pending", [])])
def test_a_required_commit_status_is_read_where_it_lives(db, monkeypatch, state, passed):
    """A required context can be a commit status, which no check-run carries. Without this
    read such a head would wait forever."""
    item = _item(db, head=_sha(f"owed-status-{state}"))
    _owing(monkeypatch, checks=[_check("overlap")], runs=[_run(66, name="overlap")],
           required=("ci/circle",), statuses=[{"context": "ci/circle", "state": state}])
    assert [p["passed"] for p in _pulled(db, item)] == passed


@pytest.mark.parametrize("route", ["runs", "pulls", "branches", "statuses"])
def test_a_fault_that_is_not_a_permission_waits_for_the_next_poll(db, monkeypatch, route):
    item = _item(db, head=_sha(f"owed-502-{route}"))
    _owing(monkeypatch, checks=[_check("overlap")], refuse=(route,), status=502,
           runs=[_run(66, name="overlap")])
    assert _pulled(db, item) == []
    assert "502" in ci_pull.last_error()


def test_a_budget_spent_on_the_check_runs_page_is_not_a_pass(db, monkeypatch):
    item = _item(db, head=_sha("owed-budget"))
    calls = _github(monkeypatch, lambda url, headers: _Resp(
        200, _body(_check("overlap")), {"Retry-After": "120"}), owed=False)
    assert _pulled(db, item) == []
    assert len(calls) == 1
    assert "rate limited" in ci_pull.last_error()


def test_heads_on_one_base_read_its_required_checks_once(db, monkeypatch):
    items = [_item(db, head=_sha(f"owed-shared-{n}")) for n in range(3)]
    calls = _owing(monkeypatch, checks=[_check("CI")], runs=[_listed(_run(77))])
    ci_pull.run_once(db, now=0)
    for item in items:
        db.refresh(item)
        assert len(_suite(item)) == 1
    assert sum("/branches/" in call["url"] for call in calls) == 1


def test_what_a_head_owes_is_documented():
    flat = " ".join((ROOT / "docs" / "ci-runners.md").read_text().split())
    config = (ROOT / "docs" / "configuration.md").read_text()
    assert "required status checks" in flat and "Contents: Read" in flat
    assert "required status checks" in config


# ---- a PR whose head the server was never told (GRPH-1925) ---------------------------
#
# `_head` answers "" for an item with no `head_commit` and no commit on its PR
# receipt, and `_candidates` used to drop it: a PR that would NEVER be polled
# looked exactly like one waiting for CI. The loop asks GitHub for the head
# instead — `GET /pulls/{n}` first, and the `event=pull_request` Actions runs for
# the branch when the token cannot read pulls.

PULL_URL = "https://github.com/asc-me/p74-walk/pull/1"
BRANCH = "gb/p74w2-1"


def _headless(db, *, branch=BRANCH, github_url=PULL_URL, evidence=None):
    """A review item with a linked GitHub PR and no head the server was told.

    `_item` cannot build one: its `head` default fills a sha in, and the empty
    `head_commit` is the whole point here.
    """
    item = items_svc.create_item(db, project_id="core", title="pull me", status="review")
    fields = {"head_commit": "", "github_url": github_url, "branch": branch}
    if evidence:
        fields["evidence"] = evidence
    item = items_svc.update_item(db, item.id, **fields)
    item.pr_linked_at = utcnow() - timedelta(hours=2)
    db.commit()
    db.refresh(item)
    return item


def _pull_body(sha):
    return {"number": 1, "head": {"ref": BRANCH, "sha": sha}}


def _pr_run(number, sha, run_id=77, url=RUN_URL):
    """A workflow run opened by a pull request: it lists the PRs it ran for, each
    with its own head. That list is what tells one PR's head from another's."""
    return {"id": run_id, "name": "ci", "status": "completed", "conclusion": "success",
            "html_url": url,
            "pull_requests": [{
                "number": number,
                "url": f"https://api.github.com/repos/asc-me/p74-walk/pulls/{number}",
                "head": {"ref": BRANCH, "sha": sha}}]}


def _github_head(monkeypatch, *, head, pulls_status=200, pr_runs=(), checks_status=200,
                 checks=None, jobs=None):
    """Serve the head lookup for PR #1, then the check read at whatever head it answers.

    `pr_runs` is the `event=pull_request` list the lookup falls back to when
    `pulls_status` is not 200. `checks` serves the check-runs route and `jobs`
    the Actions one, so a test states only the half it cares about.
    """
    def responder(url, headers):
        if url.endswith("/pulls/1"):
            return _Resp(pulls_status, _pull_body(head) if pulls_status == 200 else {})
        if "/actions/runs?" in url and "event=pull_request" in url:
            return _Resp(200, _runs_body(*pr_runs))
        if "/check-runs" in url:
            if checks_status != 200:
                return _Resp(checks_status, {})
            return _Resp(200, _body(*(checks if checks is not None else [_check("test")])))
        if "/actions/runs?" in url:
            return _Resp(200, _runs_body(_run(77)))
        if "/actions/runs/77/jobs" in url:
            return _Resp(200, _jobs_body(*(jobs if jobs is not None else [_check("test")])))
        return _Resp(404, {})

    return _github(monkeypatch, responder)


def test_a_pr_head_the_server_was_never_told_is_read_from_pulls_and_attested(db, monkeypatch):
    head = _sha("p74w-1")
    item = _headless(db, github_url="", evidence=[
        {"kind": "url", "url": PULL_URL, "detail": "PR"},   # a PR receipt with NO commit
    ])
    assert ci_pull._head(item) == ""   # the state that used to be dropped, silently
    calls = _github_head(monkeypatch, head=head)
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    [(receipt, preds)] = _suite(item)
    assert receipt["adapter"] == "github-checks"
    assert receipt["commit"] == head
    assert preds == [{"name": "suite_green", "passed": True,
                      "detail": "all 1 check-runs completed and none failed"}]
    urls = [call["url"] for call in calls]
    assert urls[0] == "https://api.github.com/repos/asc-me/p74-walk/pulls/1"
    assert calls[0]["headers"]["Authorization"] == "Bearer test-token"
    assert len(urls) == 2 and f"/commits/{head}/check-runs" in urls[1]
    assert ci_pull.last_error() == ""
    done = items_svc.update_item(db, item.id, status="done")
    assert done.status == "done"


def test_two_items_on_one_unrecorded_pr_share_the_lookup_and_both_are_attested(db, monkeypatch):
    """One PR can close two items. The head is looked up once and BOTH are
    attested: a per-item lookup would mark the PR polled on the first and leave
    the second waiting on a key that is never due again."""
    head = _sha("shared-pr")
    first = _headless(db)
    second = _headless(db)
    calls = _github_head(monkeypatch, head=head)
    ci_pull.run_once(db, now=0)
    for item in (first, second):
        db.refresh(item)
        [(receipt, preds)] = _suite(item)
        assert receipt["commit"] == head
        assert preds[0]["passed"] is True
    assert len([call for call in calls if call["url"].endswith("/pulls/1")]) == 1
    assert len([call for call in calls if "/check-runs" in call["url"]]) == 1


def test_a_token_that_cannot_read_pulls_reads_the_head_from_the_actions_run(db, monkeypatch):
    head = _sha("p74w-5")
    item = _headless(db)
    calls = _github_head(monkeypatch, head=head, pulls_status=403,
                         pr_runs=[_pr_run(1, head)], checks_status=403,
                         jobs=[_check("suite", url=f"{RUN_URL}/job/1")])
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    [(receipt, preds)] = _suite(item)
    assert receipt["adapter"] == "github-checks"
    assert receipt["commit"] == head
    assert preds == [{"name": "suite_green", "passed": True,
                      "detail": "all 1 jobs completed and none failed"}]
    assert receipt["run_ref"] == RUN_URL
    urls = [call["url"] for call in calls]
    assert urls[0].endswith("/repos/asc-me/p74-walk/pulls/1")
    # The branch narrows the run list, and `event=pull_request` is what makes a
    # run carry the PRs it was opened for.
    assert urls[1] == ("https://api.github.com/repos/asc-me/p74-walk/actions/runs"
                       f"?event=pull_request&per_page=100&branch={BRANCH}")
    assert "/check-runs" in urls[2]
    assert f"/actions/runs?head_sha={head}" in urls[3]
    assert urls[4].endswith("/actions/runs/77/jobs?per_page=100")
    assert ci_pull.last_error() == ""


def test_a_head_that_cannot_be_found_is_a_stated_reason_not_a_skip(db, client, monkeypatch):
    item = _headless(db)
    calls = _github_head(monkeypatch, head="", pulls_status=403, pr_runs=[], checks_status=403)
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    assert items_svc.has_valid_attestation(item.evidence, commit=None) is False
    # It never polled a head it does not have.
    assert not any("/check-runs" in call["url"] for call in calls)
    assert not any("head_sha=" in call["url"] for call in calls)
    _as_another_worker()
    error = client.get("/health").json()["ci_pull"]["last_error"]
    assert ci_pull.HEAD_NOT_FOUND in error
    assert "GitHub answered 403 on GET /pulls/1" in error
    assert f"no pull_request Actions run on branch {BRANCH} listed it" in error
    assert PULL_URL in error
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert ci_pull.HEAD_NOT_FOUND in str(exc.value)
    assert "nothing has attested it" in str(exc.value)
    # The bounce a reviewer hits reads the same sentence.
    with pytest.raises(items_svc.PRCINotGreen) as cooled:
        items_svc.refuse_if_pr_cooling_down(db, item, [])
    assert ci_pull.HEAD_NOT_FOUND in str(cooled.value)


def test_a_run_for_a_different_pull_request_on_the_same_branch_is_not_its_head(db, monkeypatch):
    other = _sha("another-pr")
    item = _headless(db)
    calls = _github_head(monkeypatch, head="", pulls_status=403, pr_runs=[_pr_run(3, other)],
                         checks_status=403)
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    # The other PR's head is neither polled nor written.
    assert not any(other in call["url"] for call in calls)
    error = ci_pull.last_error()
    assert ci_pull.HEAD_NOT_FOUND in error
    assert f"no pull_request Actions run on branch {BRANCH} listed it" in error
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert ci_pull.HEAD_NOT_FOUND in str(exc.value)


def test_an_item_with_a_recorded_head_never_looks_one_up(db, monkeypatch):
    item = _item(db, head=_sha("head-on-record"))
    calls = _github(monkeypatch, lambda url, headers: _ok(url, headers, [_check("test")]))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item)[0][1][0]["passed"] is True
    assert len(calls) == 1
    assert not any("/pulls/" in call["url"] for call in calls)
    assert not any("event=pull_request" in call["url"] for call in calls)


def test_the_head_lookup_keeps_the_poll_floor_and_an_answered_head_is_not_re_polled(
        db, monkeypatch):
    head = _sha("lookup-floor")
    item = _headless(db)
    calls = _github_head(monkeypatch, head=head)
    ci_pull.run_once(db, now=0)
    ci_pull.run_once(db, now=59)
    assert len(calls) == 2                      # one lookup, one check read
    ci_pull.run_once(db, now=60)
    db.refresh(item)
    pulls = [call for call in calls if call["url"].endswith("/pulls/1")]
    checks = [call for call in calls if "/check-runs" in call["url"]]
    assert len(pulls) == 2                      # asked again on the next gap
    assert len(checks) == 1                     # the answered head is not polled again
    assert len(_suite(item)) == 1


def test_a_push_after_a_red_run_is_polled_at_the_new_head(db, monkeypatch):
    first, second = _sha("push-1"), _sha("push-2")
    item = _headless(db)
    state = {"head": first}

    def responder(url, headers):
        if url.endswith("/pulls/1"):
            return _Resp(200, _pull_body(state["head"]))
        return _Resp(200, _body(_check("test", conclusion="failure")))

    calls = _github(monkeypatch, responder)
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert [(r["commit"], p[0]["passed"]) for r, p in _suite(item)] == [(first, False)]
    state["head"] = second
    ci_pull.run_once(db, now=60)
    db.refresh(item)
    assert [(r["commit"], p[0]["passed"]) for r, p in _suite(item)] == [
        (first, False), (second, False)]
    assert len([call for call in calls if call["url"].endswith("/pulls/1")]) == 2


def test_a_rate_limited_head_lookup_backs_off_instead_of_guessing(db, monkeypatch):
    item = _headless(db)
    calls = _github(monkeypatch, lambda url, headers: _Resp(429, {}, {"Retry-After": "120"}))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    assert "rate limited" in (ci_pull.last_error() or "")
    ci_pull.run_once(db, now=30)
    assert len(calls) == 1
    ci_pull.run_once(db, now=121)
    assert len(calls) == 2
    assert calls[1]["url"].endswith("/pulls/1")


def test_a_headless_pr_with_no_token_is_told_the_token_is_missing(db, client, monkeypatch):
    monkeypatch.setattr(settings, "github_token", "", raising=False)
    item = _headless(db)
    calls = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("test"))))
    ci_pull.run_once(db, now=0)
    assert calls == []
    db.refresh(item)
    assert _suite(item) == []
    error = client.get("/health").json()["ci_pull"]["last_error"]
    assert error == ci_pull.NO_TOKEN
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert error in str(exc.value)


def _seed_pull_note(db, owner, repo, number, body):
    from app.models import CiPullNote
    db.add(CiPullNote(key=ci_pull._pull_key(owner, repo, number), body=body,
                      updated_at=utcnow()))
    db.commit()


def test_a_headless_refusal_names_only_its_own_pull_requests_note(db):
    """GRPH-1944: other items' PR notes on the box are not this refusal's reason."""
    item = _headless(db)
    _seed_pull_note(db, "asc-me", "super-arc", "1053",
                    "GitHub answered 403 on GET /pulls/1053 for asc-me/super-arc/pull/1053")
    _seed_pull_note(db, "asc-me", "republiq", "731",
                    "GitHub answered 403 on GET /pulls/731 for asc-me/republiq/pull/731")
    _seed_pull_note(db, "asc-me", "p74-walk", "1",
                    f"{ci_pull.HEAD_NOT_FOUND}: own note for {PULL_URL}")
    assert ci_pull.refusal_clause([], db, item=item) == (
        f"{ci_pull.HEAD_NOT_FOUND}: own note for {PULL_URL}")
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    text = str(exc.value)
    assert f"own note for {PULL_URL}" in text
    assert "super-arc" not in text and "republiq" not in text


def test_an_item_with_no_pr_and_no_head_gets_no_ci_pull_clause(db):
    item = items_svc.create_item(db, project_id="core", title="no pr", status="review")
    _seed_pull_note(db, "asc-me", "super-arc", "1053",
                    f"{ci_pull.HEAD_NOT_FOUND}: asc-me/super-arc/pull/1053")
    _seed_pull_note(db, "asc-me", "graphban-control", "319",
                    f"{ci_pull.HEAD_NOT_FOUND}: asc-me/graphban-control/pull/319")
    assert ci_pull.refusal_clause([], db, item=item) == ""
    assert ci_pull.refusal_clause([], db) == ""
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    text = str(exc.value)
    assert "nothing has attested it." in text
    assert ci_pull.HEAD_NOT_FOUND not in text
    assert "pull/1053" not in text and "pull/319" not in text


def test_the_head_lookup_and_its_optional_permission_are_documented():
    flat = " ".join((ROOT / "docs" / "ci-runners.md").read_text().split())
    assert "never told is polled all the same" in flat
    assert "The loop looks the head up instead" in flat
    assert "event=pull_request&branch={branch}" in flat
    assert "Pull requests: Read is optional" in flat
    assert ci_pull.HEAD_NOT_FOUND in flat


# ---- the loop, and the docs ----------------------------------------------------------

def test_lifespan_starts_and_stops_the_pull_loop():
    from app import main
    src = inspect.getsource(main.lifespan)
    assert "_ci_pull_loop" in src
    assert "ci_pull_seconds" in src
    assert "ci_pull_task" in src


def test_a_raising_pass_does_not_end_the_loop(monkeypatch):
    import app.main as main

    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        raise RuntimeError("boom")

    monkeypatch.setattr(main, "_ci_pull_pass", boom)
    monkeypatch.setattr(main.settings, "ci_pull_seconds", 0.01, raising=False)

    async def drive():
        task = asyncio.create_task(main._ci_pull_loop())
        deadline = asyncio.get_event_loop().time() + 2
        while calls["n"] < 2 and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(drive())
    assert calls["n"] >= 2


def test_the_pull_route_and_its_token_scope_are_documented():
    runners = (ROOT / "docs" / "ci-runners.md").read_text()
    exposure = (ROOT / "docs" / "self-host-exposure.md").read_text()
    config = (ROOT / "docs" / "configuration.md").read_text()
    flat = " ".join(runners.split())
    assert "behind NAT" in runners
    assert "api.github.com" in runners
    assert "github-checks" in runners
    assert "Actions: Read" in runners
    assert "no Checks permission" in runners
    assert "classic personal access token with the `repo` scope" in runners
    assert "Zero check-runs is not a green suite" in flat
    assert "CI_PULL_SECONDS" in runners
    assert "outbound HTTPS to" in exposure and "api.github.com" in exposure
    assert "Actions: Read" in exposure
    assert "Do not open a tunnel" in exposure
    assert "CI_PULL_SECONDS" in config
    assert "does not fall through" in config


# ---- Origin (GRPH-2872) ----------------------------------------------------------------

def _set_repo(db, project_id, url):
    from app.models import Project
    from app.services import projects as projects_svc
    project = db.get(Project, project_id)
    projects_svc.set_repo_url(project, url)
    db.commit()


def test_an_origin_repository_never_calls_github_even_with_a_mirror_link(db, monkeypatch):
    from app.services import projects as projects_svc
    _set_repo(db, "core", "https://cursor.com/codebase/graphban")
    assert projects_svc.is_origin_repo("cursor.com/codebase/graphban")
    item = _item(db, head=_sha("origin"))
    _headless(db)
    calls = _github(monkeypatch, lambda url, headers: _ok(url, headers, [_check("test")]))
    ci_pull.run_once(db, now=0)
    assert calls == []
    db.refresh(item)
    assert _suite(item) == []


def test_a_mirrored_github_repository_stays_on_the_github_connector(db, monkeypatch):
    from app.services import projects as projects_svc
    _set_repo(db, "core", "git@github.com:asc-me/graphban.git")
    assert not projects_svc.is_origin_repo("github.com/asc-me/graphban")
    assert projects_svc.repo_host("https://GitHub.com/a/b.git") == "github.com"
    item = _item(db, head=_sha("mirror"))
    calls = _github(monkeypatch, lambda url, headers: _ok(url, headers, [_check("test")]))
    ci_pull.run_once(db, now=0)
    assert len(calls) == 1 and "asc-me/graphban" in calls[0]["url"]
    db.refresh(item)
    assert _suite(item)[0][1][0]["passed"] is True


# ---- Cursor Origin (GRPH-2871) ---------------------------------------------------------

ORIGIN_REPO = "cursor.com/codebase/acme/app"
ORIGIN_PR = "https://cursor.com/codebase/acme/app/pull/7"


def _origin_item(db, *, head, github_url=ORIGIN_PR, repo=None):
    item = _item(db, head=head, github_url=github_url)
    if repo is not None:
        item.repo = repo
        db.commit()
        db.refresh(item)
    return item


def _install_origin(db, repo=ORIGIN_REPO, project_id="core", ins_id="ins_origin"):
    from app.models import Installation, InstallationGrant
    inst = Installation(id=ins_id, shelf="forge", connector="origin", holder="org")
    db.add(inst)
    db.flush()
    db.add(InstallationGrant(installation_id=ins_id, project_id=project_id, repo_url=repo))
    db.commit()
    return inst


def _mint(monkeypatch, result=None):
    from app.services import installation_sync
    calls = []

    def fake(db, *, installation_id, repo, transport=None):
        calls.append((installation_id, repo))
        return result or installation_sync.TokenResult(
            status="ok", token="oit_test", expires_at="2026-12-24T00:15:00Z", forge="origin")

    monkeypatch.setattr(installation_sync, "installation_token", fake)
    return calls


def test_origin_head_reads_origin_check_runs_and_never_github(db, monkeypatch):
    head = _sha("origin-green")
    item = _origin_item(db, head=head)
    _install_origin(db)
    mints = _mint(monkeypatch)
    calls = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("ci"))))
    ci_pull.run_once(db, now=0)
    assert mints == [("ins_origin", ORIGIN_REPO)]
    assert [c["url"] for c in calls] == [
        f"https://api.cursor.com/v1/origin/repos/acme/app/commits/{head}/check-runs"]
    assert calls[0]["headers"]["Authorization"] == "Bearer oit_test"
    db.refresh(item)
    [(receipt, preds)] = _suite(item)
    assert receipt["adapter"] == "origin-checks"
    assert preds[0]["passed"] is True
    assert preds[0]["detail"] == "all 1 Origin check-runs completed and none failed"


def test_a_github_pr_on_a_cursor_repo_is_not_attested_by_github_actions(db, monkeypatch):
    """The person moved `repo_url` to Origin: GitHub's green run does not attest the head."""
    head = _sha("moved-to-origin")
    item = _origin_item(db, head=head, github_url=PR, repo=ORIGIN_REPO)
    calls = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("test"))))
    mints = _mint(monkeypatch)
    ci_pull.run_once(db, now=0)
    assert calls == [] and mints == []
    db.refresh(item)
    assert _suite(item) == []
    clause = ci_pull.refusal_clause([head], db)
    assert "hosted on Cursor Origin" in clause and ORIGIN_REPO in clause
    with pytest.raises(items_svc.MissingAttestation):
        items_svc.update_item(db, item.id, status="done")


def test_project_repo_url_on_cursor_routes_its_items_to_origin(db, monkeypatch):
    from app.models import Project
    project = db.get(Project, "core")
    before = project.repo_url
    project.repo_url = ORIGIN_REPO
    db.commit()
    try:
        head = _sha("project-origin")
        item = _item(db, head=head, github_url=PR)
        calls = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("test"))))
        ci_pull.run_once(db, now=0)
        assert calls == []
        db.refresh(item)
        assert _suite(item) == []
    finally:
        project.repo_url = before
        db.commit()


def test_origin_without_a_token_writes_nothing_and_names_why(db, monkeypatch):
    from app.services import installation_sync
    head = _sha("origin-notoken")
    item = _origin_item(db, head=head)
    _install_origin(db)
    _mint(monkeypatch, installation_sync.TokenResult(status="unknown",
                                                    reason="the console is not linked"))
    calls = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("ci"))))
    ci_pull.run_once(db, now=0)
    assert calls == []
    db.refresh(item)
    assert _suite(item) == []
    assert "the console is not linked" in ci_pull.refusal_clause([head], db)


def test_origin_rate_limit_holds_further_calls_until_the_reset(db, monkeypatch):
    head = _sha("origin-limited")
    item = _origin_item(db, head=head)
    _install_origin(db)
    _mint(monkeypatch)
    calls = _github(monkeypatch, lambda url, headers: _Resp(429, {}, {"retry-after": "600"}))
    ci_pull.run_once(db, now=0)
    assert len(calls) == 1
    assert "origin_rate_limited until" in ci_pull.refusal_clause([head], db)
    ci_pull.run_once(db, now=120)  # past the poll floor, inside the reset
    assert len(calls) == 1
    ci_pull.run_once(db, now=700)
    assert len(calls) == 2
    db.refresh(item)
    assert _suite(item) == []


def test_origin_red_check_is_a_failed_suite(db, monkeypatch):
    head = _sha("origin-red")
    item = _origin_item(db, head=head)
    _install_origin(db)
    _mint(monkeypatch)
    _github(monkeypatch, lambda url, headers: _Resp(
        200, {"check_runs": [_check("lint", conclusion="failure")]}))
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    [(receipt, preds)] = _suite(item)
    assert receipt["adapter"] == "origin-checks"
    assert preds[0]["passed"] is False and "lint (failure)" in preds[0]["detail"]


# ---- the Origin token across an expiry (GRPH-2870) -------------------------------------

def _origin_clock(monkeypatch):
    """A wall clock the test moves, and a holder that mints a 15-minute `oit_` token per ask."""
    from datetime import datetime, timedelta, timezone

    from app.services import installation_sync
    wall = {"now": datetime(2026, 12, 24, 14, 0, tzinfo=timezone.utc)}
    minted: list[str] = []

    def mint(db, *, installation_id, repo, transport=None):
        minted.append(f"oit_mint_{len(minted) + 1}")
        expires = wall["now"] + timedelta(minutes=15)
        return installation_sync.TokenResult(
            status="ok", token=minted[-1], forge="origin",
            expires_at=expires.isoformat().replace("+00:00", "Z"))

    def advance(minutes):
        wall["now"] += timedelta(minutes=minutes)

    monkeypatch.setattr(installation_sync, "utcnow", lambda: wall["now"])
    monkeypatch.setattr(installation_sync, "installation_token", mint)
    return minted, advance


def test_a_drain_that_outlives_its_origin_token_mints_again_and_keeps_reading_checks(
        db, monkeypatch):
    """Acceptance: a drain whose Origin token expires mid-run mints a new token on its next
    Origin call and does not abort. The CI pull is that drain's Origin caller: three heads
    over twenty minutes, one token for the first two, a second mint for the third."""
    _install_origin(db)
    minted, advance = _origin_clock(monkeypatch)
    calls = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("ci"))))
    bearer = lambda: [c["headers"]["Authorization"] for c in calls]  # noqa: E731

    first = _origin_item(db, head=_sha("origin-drain-1"))
    ci_pull.run_once(db, now=0)
    assert minted == ["oit_mint_1"] and bearer() == ["Bearer oit_mint_1"]

    # Ten minutes in, inside the token's life: the next Origin call reuses it. No mint.
    advance(10)
    second = _origin_item(db, head=_sha("origin-drain-2"))
    ci_pull.run_once(db, now=600)
    assert minted == ["oit_mint_1"]
    assert bearer() == ["Bearer oit_mint_1", "Bearer oit_mint_1"]

    # Twenty minutes in, past `expires_at`: the next Origin call mints and the read goes on.
    advance(10)
    third = _origin_item(db, head=_sha("origin-drain-3"))
    ci_pull.run_once(db, now=1200)
    assert minted == ["oit_mint_1", "oit_mint_2"]
    assert bearer()[-1] == "Bearer oit_mint_2" and len(calls) == 3

    for item in (first, second, third):
        db.refresh(item)
        [(receipt, preds)] = _suite(item)
        assert receipt["adapter"] == "origin-checks" and preds[0]["passed"] is True
    assert ci_pull.refusal_clause([third.head_commit], db) == ""


def test_a_failed_mint_after_the_origin_token_expired_writes_nothing_for_that_head(
        db, monkeypatch):
    """Past expiry with a holder that cannot be reached: no expired token is sent to Origin,
    the head gets no verdict, and the heads read before it keep theirs."""
    from app.services import installation_sync
    _install_origin(db)
    minted, advance = _origin_clock(monkeypatch)
    calls = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("ci"))))
    first = _origin_item(db, head=_sha("origin-expired-1"))
    ci_pull.run_once(db, now=0)

    advance(20)
    monkeypatch.setattr(
        installation_sync, "installation_token",
        lambda db, *, installation_id, repo, transport=None: installation_sync.TokenResult(
            status="unknown", reason="the console is not linked"))
    late = _origin_item(db, head=_sha("origin-expired-2"))
    ci_pull.run_once(db, now=1200)

    assert len(calls) == 1  # nothing was sent with the expired token
    db.refresh(first)
    db.refresh(late)
    assert len(_suite(first)) == 1 and _suite(late) == []
    assert "the console is not linked" in ci_pull.refusal_clause([late.head_commit], db)


def test_a_cached_origin_token_origin_refuses_is_dropped_so_the_next_poll_mints(
        db, monkeypatch):
    _install_origin(db)
    minted, advance = _origin_clock(monkeypatch)
    answers = [_Resp(200, _body(_check("ci"))), _Resp(401, {}), _Resp(200, _body(_check("ci")))]
    calls = _github(monkeypatch, lambda url, headers: answers[len(calls) - 1])
    _origin_item(db, head=_sha("origin-401-1"))
    ci_pull.run_once(db, now=0)

    advance(2)  # the cache calls the token live; Origin answers 401 to it
    item = _origin_item(db, head=_sha("origin-401-2"))
    ci_pull.run_once(db, now=120)
    db.refresh(item)
    assert minted == ["oit_mint_1"] and _suite(item) == []
    assert "Origin answered 401" in ci_pull.refusal_clause([item.head_commit], db)

    advance(2)
    ci_pull.run_once(db, now=240)
    db.refresh(item)
    assert minted == ["oit_mint_1", "oit_mint_2"]
    assert calls[-1]["headers"]["Authorization"] == "Bearer oit_mint_2"
    assert _suite(item)[0][1][0]["passed"] is True


# ---- the GitHub holder (GRPH-2857) ------------------------------------------------------
#
# A repository-scoped token from whoever holds the GitHub key: this box's App mints, an
# org-held installation is pulled. Once a holder exists, a missing token is a sentence and no
# call — never `GITHUB_TOKEN`, never the unauthenticated budget.

GH_REPO = "github.com/asc-me/graphban"


def _install_github(db, *, holder="org", repo=GH_REPO, project_id="core", ins_id="ins_github"):
    from app.models import Installation, InstallationGrant
    from app.services.registration import deployment_id
    inst = Installation(id=ins_id, shelf="forge", connector="github", holder=holder,
                        holder_deployment_id=deployment_id(db) if holder == "box" else None)
    db.add(inst)
    db.flush()
    db.add(InstallationGrant(installation_id=ins_id, project_id=project_id, repo_url=repo))
    db.commit()
    return inst


def _pull_token(monkeypatch, result=None):
    from app.services import installation_sync
    calls = []

    def fake(db, *, installation_id, repo, transport=None):
        calls.append((installation_id, repo))
        return result or installation_sync.TokenResult(
            status="ok", token="ghs_org", expires_at="2099-01-01T00:00:00Z", forge="github")

    monkeypatch.setattr(installation_sync, "installation_token", fake)
    return calls


def _connect_app(db, monkeypatch):
    """This box holds the App's key. Signing is faked: the JWT is not what is under test."""
    from app.models import GitHubApp
    from app.services import github_app
    db.add(GitHubApp(id=github_app.SINGLETON_ID, app_id="42", slug="gb", owner="asc-me",
                     private_key="sealed-key"))
    db.commit()
    monkeypatch.setattr(github_app, "app_jwt", lambda row: "app-jwt")
    posts = []

    def post(url, headers=None, json=None, timeout=None):
        posts.append({"url": url, "headers": headers or {}, "json": json})
        return _Resp(201, {"token": f"ghs_box_{len(posts)}", "expires_at": "2099-01-01T00:00:00Z"})

    monkeypatch.setattr(ci_pull.httpx, "post", post)
    return posts


def _app_responder(checks):
    def responder(url, headers):
        if url.endswith("/repos/asc-me/graphban/installation"):
            assert headers["Authorization"] == "Bearer app-jwt"
            return _Resp(200, {"id": 777})
        return checks(url, headers)
    return responder


def test_an_org_held_installation_is_pulled_and_its_token_reads_the_checks(db, monkeypatch):
    """Removing the token call fails this: the box-wide `GITHUB_TOKEN` would be sent."""
    head = _sha("holder-org-green")
    item = _item(db, head=head)
    _install_github(db)
    pulls = _pull_token(monkeypatch)
    calls = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("ci"))))
    ci_pull.run_once(db, now=0)
    assert pulls == [("ins_github", GH_REPO)]
    assert [c["headers"]["Authorization"] for c in calls] == ["Bearer ghs_org"]
    db.refresh(item)
    [(receipt, preds)] = _suite(item)
    assert receipt["adapter"] == "github-checks"
    assert preds[0]["passed"] is True


def test_with_the_token_removed_from_the_holder_nothing_is_written_and_the_holder_is_named(
        db, client, monkeypatch):
    """Acceptance: `ci_pull` with the token removed from the holder writes no `suite_green`
    and names the missing holder. `GITHUB_TOKEN` is set and is not the fallback."""
    from app.services import installation_sync
    item = _item(db, head=_sha("holder-org-gone"))
    _install_github(db)
    _pull_token(monkeypatch, installation_sync.TokenResult(
        status="refused", reason="org_secret_missing", org_secret_gone=True))
    calls = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("ci"))))
    ci_pull.run_once(db, now=0)
    assert calls == []  # no GitHub call at all, authenticated or not
    db.refresh(item)
    assert _suite(item) == []
    error = client.get("/health").json()["ci_pull"]["last_error"]
    assert "no token from the holder (the org)" in error
    assert "org_secret_missing" in error
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert "the holder (the org)" in str(exc.value)


def test_a_holder_that_answers_403_is_named_and_github_token_is_not_the_fallback(
        db, client, monkeypatch):
    """GRPH-2876: the holder cannot be reached (the console answers 403). No GitHub call is
    made — not with `GITHUB_TOKEN`, not unauthenticated — nothing is written, and the
    sentence names the holder and the last error."""
    from app.services import installation_sync
    item = _item(db, head=_sha("holder-org-403"))
    _install_github(db)
    pulls = _pull_token(monkeypatch, installation_sync.TokenResult(
        status="unknown", reason="the console answered 403"))
    calls = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("ci"))))
    ci_pull.run_once(db, now=0)
    assert pulls == [("ins_github", GH_REPO)]
    assert calls == []
    db.refresh(item)
    assert _suite(item) == []
    error = client.get("/health").json()["ci_pull"]["last_error"]
    assert "no token from the holder (the org)" in error
    assert "the console answered 403" in error


def test_a_box_that_holds_the_app_mints_a_repository_scoped_token_and_reuses_it(
        db, monkeypatch):
    posts = _connect_app(db, monkeypatch)
    first = _item(db, head=_sha("holder-box-1"))
    calls = _github(monkeypatch, _app_responder(
        lambda url, headers: _Resp(200, _body(_check("ci")))))
    ci_pull.run_once(db, now=0)
    assert len(posts) == 1
    assert posts[0]["url"] == "https://api.github.com/app/installations/777/access_tokens"
    assert posts[0]["json"]["repositories"] == ["graphban"]
    assert set(posts[0]["json"]["permissions"].values()) == {"read"}
    assert posts[0]["json"]["permissions"]["statuses"] == "read"  # GRPH-3382
    checks = [c for c in calls if "/check-runs" in c["url"]]
    assert [c["headers"]["Authorization"] for c in checks] == ["Bearer ghs_box_1"]
    db.refresh(first)
    assert _suite(first)[0][1][0]["passed"] is True

    # A second head inside the token's hour: no second mint.
    second = _item(db, head=_sha("holder-box-2"))
    ci_pull.run_once(db, now=120)
    assert len(posts) == 1
    db.refresh(second)
    assert _suite(second)[0][1][0]["passed"] is True


def test_a_401_on_a_minted_token_drops_it_and_the_next_pass_mints(db, monkeypatch):
    posts = _connect_app(db, monkeypatch)
    item = _item(db, head=_sha("holder-box-401"))
    answers = iter([_Resp(401, {}), _Resp(200, _body(_check("ci")))])
    _github(monkeypatch, _app_responder(lambda url, headers: next(answers)))
    ci_pull.run_once(db, now=0)
    assert len(posts) == 1 and _suite(item) == []
    ci_pull.run_once(db, now=120)
    assert len(posts) == 2
    db.refresh(item)
    assert _suite(item)[0][1][0]["passed"] is True


def test_the_box_seat_without_its_key_names_this_box_and_makes_no_call(db, monkeypatch):
    item = _item(db, head=_sha("holder-box-keyless"))
    _install_github(db, holder="box")
    calls = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("ci"))))
    ci_pull.run_once(db, now=0)
    assert calls == []
    db.refresh(item)
    assert _suite(item) == []
    assert "the holder for asc-me/graphban is this box, and it holds no GitHub App key" in (
        ci_pull.last_error() or "")


def test_the_app_not_installed_on_the_repository_is_named_and_no_token_is_spent(
        db, monkeypatch):
    posts = _connect_app(db, monkeypatch)
    item = _item(db, head=_sha("holder-box-absent"))
    calls = _github(monkeypatch, lambda url, headers: _Resp(404, {}))
    ci_pull.run_once(db, now=0)
    assert posts == []
    assert [c["url"] for c in calls] == [
        "https://api.github.com/repos/asc-me/graphban/installation"]
    db.refresh(item)
    assert _suite(item) == []
    assert "is not installed on asc-me/graphban" in (ci_pull.last_error() or "")


def test_a_repository_no_installation_grants_is_not_read_with_github_token(db, monkeypatch):
    item = _item(db, head=_sha("holder-ungranted"))
    _install_github(db, repo="github.com/someone/else")
    pulls = _pull_token(monkeypatch)
    calls = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("ci"))))
    ci_pull.run_once(db, now=0)
    assert calls == [] and pulls == []
    db.refresh(item)
    assert _suite(item) == []
    assert "no GitHub installation is granted on asc-me/graphban" in (ci_pull.last_error() or "")


@pytest.mark.parametrize("headers,body", [
    ({"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1"}, {}),
    ({}, {"message": "You have exceeded a secondary rate limit."}),
])
def test_every_kind_of_rate_limited_403_stays_off_the_actions_route(db, monkeypatch, headers,
                                                                    body):
    """A primary limit whose reset already passed, and a secondary limit that sends no
    header, are budgets too: neither is a route this token cannot read."""
    item = _item(db, head=_sha(f"limited-{sorted(headers)}"))
    _install_github(db)
    _pull_token(monkeypatch)
    calls = _github(monkeypatch, lambda url, headers_: _Resp(403, body, headers=headers))
    ci_pull.run_once(db, now=0)
    assert all("/actions/" not in c["url"] for c in calls)
    db.refresh(item)
    assert _suite(item) == []
    assert "rate limited" in (ci_pull.last_error() or "")


def test_a_holder_rate_limit_makes_no_github_call(db, monkeypatch):
    from app.services import installation_sync
    item = _item(db, head=_sha("holder-backoff"))
    _install_github(db)
    _pull_token(monkeypatch, installation_sync.TokenResult(
        status="refused", reason="rate_limited", reset_at="2099-01-01T00:00:00Z"))
    calls = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("ci"))))
    ci_pull.run_once(db, now=0)
    assert calls == []
    db.refresh(item)
    assert _suite(item) == []
    assert "rate_limited" in (ci_pull.last_error() or "")


# ---- an Origin repository, beyond GRPH-2871/2872 (GRPH-2873) ---------------------------

@pytest.mark.parametrize("token", ["test-token", ""])
def test_changing_repo_url_to_cursor_com_makes_no_github_call_with_or_without_a_token(
        db, monkeypatch, token):
    monkeypatch.setattr(settings, "github_token", token, raising=False)
    _set_repo(db, "core", "https://cursor.com/codebase/graphban.git")
    head = _sha("origin-head")
    item = _item(db, head=head)
    _headless(db)
    calls = _github(monkeypatch, lambda url, headers: _ok(url, headers, [_check("test")]))
    ci_pull.run_once(db, now=0)
    assert calls == []
    db.refresh(item)
    assert _suite(item) == []
    assert "hosted on Cursor Origin" in ci_pull.refusal_clause([head], db)
    with pytest.raises(items_svc.MissingAttestation):
        items_svc.update_item(db, item.id, status="done")


def test_an_item_naming_an_origin_repo_is_skipped_while_its_neighbour_is_polled(db, monkeypatch):
    origin = _item(db, head=_sha("on-origin"))
    origin.repo = "cursor.com/codebase/graphban"
    db.commit()
    github = _item(db, head=_sha("on-github"))
    calls = _github(monkeypatch, lambda url, headers: _ok(url, headers, [_check("test")]))
    ci_pull.run_once(db, now=0)
    assert [c["url"] for c in calls if _sha("on-origin") in c["url"]] == []
    assert any(_sha("on-github") in c["url"] for c in calls)
    db.refresh(github)
    assert _suite(github)


@pytest.mark.parametrize("url,origin", [
    ("cursor.com/codebase/app", True),
    ("https://cursor.com/codebase/app.git", True),
    ("git@cursor.com:codebase/app", True),
    ("github.com/acme/app", False),
    ("notcursor.com/acme/app", False),
    ("", False),
    (None, False),
    ("not a url", False),
])
def test_is_origin_repo(url, origin):
    from app.services import projects as projects_svc
    assert projects_svc.is_origin_repo(url) is origin


# ---- GitLab (GRPH-2862) ----------------------------------------------------------------

LAB_REPO = "gitlab.com/acme/app"


def _install_gitlab(db, *, holder="box", repo=LAB_REPO, ins_id="ins_lab"):
    from app.models import Installation, InstallationGrant
    db.add(Installation(id=ins_id, shelf="forge", connector="gitlab", holder=holder))
    db.flush()
    db.add(InstallationGrant(installation_id=ins_id, project_id="core", repo_url=repo))
    db.commit()


def _lab_item(db, head):
    item = _item(db, head=head, github_url="")
    item.repo = LAB_REPO
    db.commit()
    db.refresh(item)
    return item


class _Lab:
    """GitLab's pipelines API for one commit, as a transport. Records every request."""

    def __init__(self, jobs, *, token="glpat-project-token"):
        self.jobs, self.token, self.calls = jobs, token, []

    def handler(self, request):
        import httpx
        self.calls.append((request.url.raw_path.decode(), request.headers.get("private-token")))
        if request.headers.get("private-token") != self.token:
            return httpx.Response(401, json={"message": "401 Unauthorized"})
        path = request.url.raw_path.decode().split("?")[0]
        if path.endswith("/pipelines"):
            return httpx.Response(200, json=[{"id": 9, "web_url": "https://gitlab.com/p/9"},
                                             {"id": 4}])
        if path.endswith("/pipelines/9/jobs"):
            return httpx.Response(200, json=self.jobs)
        return httpx.Response(404, json={"message": "404"})

    def install(self, monkeypatch):
        import httpx

        from app.services import gitlab
        real = httpx.Client

        def _client(*a, **kw):
            kw["transport"] = httpx.MockTransport(self.handler)
            return real(*a, **kw)
        monkeypatch.setattr(gitlab.httpx, "Client", _client)
        return self


def test_a_gitlab_head_reads_its_pipeline_with_the_holders_token_and_writes_suite_green(
        db, monkeypatch):
    head = _sha("lab-green")
    item = _lab_item(db, head)
    _install_gitlab(db, holder="org")
    from app.services import installation_sync
    mints = _mint(monkeypatch, installation_sync.TokenResult(
        status="ok", token="glpat-project-token", expires_at="2099-01-01T00:00:00Z",
        forge="gitlab"))
    lab = _Lab([{"name": "test", "status": "success"},
                {"name": "lint", "status": "failed", "allow_failure": True}]).install(monkeypatch)
    github = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("ci"))))
    ci_pull.run_once(db, now=0)
    assert mints == [("ins_lab", LAB_REPO)]
    assert github == []
    paths = [p for p, _ in lab.calls]
    assert paths[0].startswith(f"/api/v4/projects/acme%2Fapp/pipelines?sha={head}")
    assert paths[1].startswith("/api/v4/projects/acme%2Fapp/pipelines/9/jobs")
    db.refresh(item)
    [(receipt, preds)] = _suite(item)
    assert receipt["adapter"] == "gitlab" and receipt["commit"] == head
    assert receipt["run_ref"] == "https://gitlab.com/p/9"
    assert preds[0]["passed"] is True


def test_a_failed_gitlab_job_writes_a_failing_suite_green(db, monkeypatch):
    head = _sha("lab-red")
    item = _lab_item(db, head)
    _install_gitlab(db, holder="org")
    from app.services import installation_sync
    _mint(monkeypatch, installation_sync.TokenResult(
        status="ok", token="glpat-project-token", expires_at="2099-01-01T00:00:00Z"))
    _Lab([{"name": "test", "status": "failed"}]).install(monkeypatch)
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    [(receipt, preds)] = _suite(item)
    assert receipt["adapter"] == "gitlab" and preds[0]["passed"] is False
    assert "test (failure)" in preds[0]["detail"]


def test_a_running_gitlab_pipeline_writes_nothing(db, monkeypatch):
    head = _sha("lab-running")
    item = _lab_item(db, head)
    _install_gitlab(db, holder="org")
    from app.services import installation_sync
    _mint(monkeypatch, installation_sync.TokenResult(
        status="ok", token="glpat-project-token", expires_at="2099-01-01T00:00:00Z"))
    _Lab([{"name": "test", "status": "success"},
          {"name": "e2e", "status": "running"}]).install(monkeypatch)
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []


def test_a_gitlab_pipeline_read_with_the_token_removed_writes_nothing_and_names_the_holder(
        db, monkeypatch):
    """Acceptance: the box is the holder and its service-account token is gone. No pipeline
    is read, no attestation is written, the refusal names the holder, and neither the
    console nor GitHub nor `gh` is asked in its place."""
    from app.services import installation_sync
    head = _sha("lab-no-token")
    item = _lab_item(db, head)
    _install_gitlab(db, holder="box")

    def no_console(*a, **k):
        raise AssertionError("the console was asked for a box-held GitLab token")
    monkeypatch.setattr(installation_sync, "_send", no_console)
    lab = _Lab([{"name": "test", "status": "success"}]).install(monkeypatch)
    github = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("ci"))))
    ci_pull.run_once(db, now=0)
    assert lab.calls == [] and github == []
    db.refresh(item)
    assert _suite(item) == []
    clause = ci_pull.refusal_clause([head], db)
    assert "no token from the holder (this box)" in clause
    assert "gitlab_token_missing" in clause and LAB_REPO in clause


def test_a_gitlab_repository_with_no_installation_makes_no_call_and_says_so(db, monkeypatch):
    head = _sha("lab-uninstalled")
    item = _lab_item(db, head)
    mints = _mint(monkeypatch)
    github = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("ci"))))
    ci_pull.run_once(db, now=0)
    assert mints == [] and github == []
    db.refresh(item)
    assert _suite(item) == []
    assert "no GitLab installation is granted" in ci_pull.refusal_clause([head], db)


def test_a_github_pr_on_a_gitlab_repo_is_not_attested_by_github(db, monkeypatch):
    head = _sha("lab-mirror")
    item = _item(db, head=head, github_url=PR)
    item.repo = LAB_REPO
    db.commit()
    github = _github(monkeypatch, lambda url, headers: _Resp(200, _body(_check("ci"))))
    ci_pull.run_once(db, now=0)
    assert github == []
    db.refresh(item)
    assert _suite(item) == []


def test_a_self_hosted_gitlab_host_named_on_an_installation_uses_the_connector(db, monkeypatch):
    from app.services import installation_sync
    head = _sha("lab-self-hosted")
    item = _item(db, head=head, github_url="")
    item.repo = "git.acme.dev/platform/app"
    db.commit()
    _install_gitlab(db, holder="org", repo="git.acme.dev/platform/app")
    mints = _mint(monkeypatch, installation_sync.TokenResult(
        status="ok", token="glpat-project-token", expires_at="2099-01-01T00:00:00Z"))
    lab = _Lab([{"name": "test", "status": "success"}]).install(monkeypatch)
    ci_pull.run_once(db, now=0)
    assert mints == [("ins_lab", "git.acme.dev/platform/app")]
    assert lab.calls and lab.calls[0][0].startswith("/api/v4/projects/platform%2Fapp/")
    db.refresh(item)
    assert _suite(item)[0][0]["adapter"] == "gitlab"


# ---- merges made outside the drain (GRPH-3035) ---------------------------------------------

def _waiting(db, *, number=3035, evidence=None):
    """A done item whose recorded PR the drain did not merge: one open waiting_to_merge row,
    started two days ago."""
    from app.models import FlowStage
    from app.services import flow_stages as fs

    url = f"https://github.com/asc-me/graphban/pull/{number}"
    item = items_svc.create_item(db, project_id="core", title=f"merge me {number}",
                                 status="next")
    item = items_svc.update_item(db, item.id, github_url=url, evidence=evidence or [])
    # Past the done gate by hand: what is under test is the stage record, not sign-off.
    item.status = "done"
    db.commit()
    db.query(FlowStage).filter(FlowStage.item_id == item.id,
                               FlowStage.stage != fs.WAITING_TO_MERGE).delete()
    db.commit()
    rows = fs.rows_for(db, item.id)
    assert [(r.stage, r.ended_at) for r in rows] == [(fs.WAITING_TO_MERGE, None)]
    rows[0].started_at = utcnow() - timedelta(days=2)
    db.commit()
    assert db.get(FlowStage, rows[0].id).ended_at is None
    return item


def _pulls(answers, calls=None):
    """Answer `GET /pulls/{n}` from `answers` (number -> _Resp); anything else is a fault."""
    def responder(url, headers):
        if calls is not None:
            calls.append(url)
        number = url.rsplit("/pulls/", 1)[-1] if "/pulls/" in url else ""
        return answers.get(number) or _Resp(500)
    return responder


def _merged_body(at):
    return {"state": "closed", "merged_at": at.isoformat().replace("+00:00", "Z"),
            "closed_at": at.isoformat().replace("+00:00", "Z")}


def _flow(db, **kw):
    from app.services import flow
    db.expire_all()
    return flow.page(db, "core", start=utcnow() - timedelta(days=7), end=utcnow(), **kw)


def _w2m_hours(page):
    return next(s["hours"] for s in page["stage_bar"]["stages"]
                if s["stage"] == "waiting_to_merge")


def test_a_pr_merged_on_github_records_github_merge_commit_with_no_extra_call(db, monkeypatch):
    from app.services import audit_export as ax
    from app.services import flow_stages as fs

    item = _waiting(db)
    merged_at = (utcnow() - timedelta(days=1)).replace(microsecond=0)
    body = dict(_merged_body(merged_at), merge_commit_sha="c0ffee" * 6 + "abcd")
    calls = _github(monkeypatch, _pulls({"3035": _Resp(200, body)}))
    ci_pull.run_once(db, now=1000.0)
    assert len(calls) == 1
    db.expire_all()
    it = db.get(type(item), item.id)
    assert ax.merge_commit(it) == "c0ffee" * 6 + "abcd"
    assert fs.forge_commit(it) == "c0ffee" * 6 + "abcd"


def test_a_pr_closed_without_merging_records_no_merge_commit(db, monkeypatch):
    from app.services import audit_export as ax

    item = _waiting(db)
    at = (utcnow() - timedelta(days=1)).replace(microsecond=0)
    body = {"state": "closed", "merged_at": None, "merge_commit_sha": "ab" * 20,
            "closed_at": at.isoformat().replace("+00:00", "Z")}
    _github(monkeypatch, _pulls({"3035": _Resp(200, body)}))
    ci_pull.run_once(db, now=1000.0)
    db.expire_all()
    assert ax.merge_commit(db.get(type(item), item.id)) == ""


def test_a_pr_merged_by_a_person_closes_the_wait_at_merged_at(db, monkeypatch):
    from app.services import fleet as fleet_svc
    from app.services import flow_stages as fs

    item = _waiting(db)
    merged_at = (utcnow() - timedelta(days=1)).replace(microsecond=0)
    calls = _github(monkeypatch, _pulls({"3035": _Resp(200, _merged_body(merged_at))}))
    ci_pull.run_once(db, now=1000.0)

    assert [c["url"] for c in calls] == [
        "https://api.github.com/repos/asc-me/graphban/pulls/3035"]
    db.expire_all()
    rows = fs.rows_for(db, item.id)
    assert len(rows) == 1 and rows[0].stage == fs.WAITING_TO_MERGE
    assert fs._aware(rows[0].ended_at) == merged_at
    it = db.get(type(item), item.id)
    # The note says what GitHub answered; it is not the drain's merge receipt.
    assert fs.forge_outcome(it) == (fs.FORGE_MERGED, merged_at)
    assert not fleet_svc.merge_landed(it)
    page = _flow(db)
    assert page["headline"]["items_merged"] == 1
    assert page["merged"][0]["ready_to_merged_hours"] == pytest.approx(24.0, abs=0.01)
    assert page["merge_wait_left_out"] is None

    # A later write to the item does not reopen the wait.
    items_svc.update_item(db, item.id, evidence=[{"kind": "note", "detail": "later"}])
    db.commit()
    db.expire_all()
    assert [r.ended_at is not None for r in fs.rows_for(db, item.id)] == [True]


def test_open_rows_close_over_several_passes_within_the_per_pass_limit(db, monkeypatch):
    from app.services import flow_stages as fs

    monkeypatch.setattr(ci_pull, "MERGE_READS_PER_PASS", 3)
    items = [_waiting(db, number=4000 + n) for n in range(7)]
    merged_at = (utcnow() - timedelta(hours=30)).replace(microsecond=0)
    answers = {str(4000 + n): _Resp(200, _merged_body(merged_at)) for n in range(7)}
    seen = []
    _github(monkeypatch, _pulls(answers, seen))

    reads = []
    for clock in (1000.0, 1001.0, 1002.0):
        before = len(seen)
        ci_pull.run_once(db, now=clock)
        reads.append(len(seen) - before)
    assert reads == [3, 3, 1]
    db.expire_all()
    for it in items:
        rows = fs.rows_for(db, it.id)
        assert [fs._aware(r.ended_at) for r in rows] == [merged_at]


# ---- a renamed repository answers 301 (GRPH-3083) ------------------------------------------

def _renamed(routes, calls):
    """Answer by exact URL from `routes`; record every URL and the token it carried."""
    def responder(url, headers):
        calls.append((url, headers.get("Authorization")))
        return routes.get(url) or _Resp(500)
    return responder


_OLD = "https://api.github.com/repos/asc-me/graphban/pulls/3035"
_NEW = "https://api.github.com/repositories/42/pulls/3035"


def test_a_merge_read_follows_githubs_301_for_a_renamed_repository(db, monkeypatch):
    from app.services import flow_stages as fs

    item = _waiting(db)
    merged_at = (utcnow() - timedelta(hours=30)).replace(microsecond=0)
    calls = []
    _github(monkeypatch, _renamed({
        _OLD: _Resp(301, headers={"Location": _NEW}),
        _NEW: _Resp(200, _merged_body(merged_at)),
    }, calls))
    ci_pull.run_once(db, now=1000.0)

    assert [u for u, _ in calls] == [_OLD, _NEW]
    # The same token went to the new path: it is api.github.com.
    assert calls[0][1] and calls[1][1] == calls[0][1]
    db.expire_all()
    assert [fs._aware(r.ended_at) for r in fs.rows_for(db, item.id)] == [merged_at]
    assert _flow(db)["merge_wait_left_out"] is None


@pytest.mark.parametrize("location", [
    "https://evil.example.com/repositories/42/pulls/3035",
    "http://api.github.com/repositories/42/pulls/3035",
    "https://api.github.com.evil.example/x",
])
def test_a_redirect_off_api_github_is_not_followed_and_is_noted(db, monkeypatch, location):
    from app.services import flow_stages as fs

    item = _waiting(db)
    calls = []
    _github(monkeypatch, _renamed({_OLD: _Resp(301, headers={"Location": location})}, calls))
    ci_pull.run_once(db, now=1000.0)

    # Only the first request was made: the token never left api.github.com.
    assert [u for u, _ in calls] == [_OLD]
    db.expire_all()
    assert [r.ended_at for r in fs.rows_for(db, item.id)] == [None]
    left = _flow(db)["merge_wait_left_out"]
    assert left["reasons"] == [{"reason": f"{ci_pull.MERGE_PREFIX}: GitHub answered 301",
                                "count": 1}]


def test_a_redirect_chain_is_bounded_and_the_pass_goes_on(db, monkeypatch):
    from app.services import flow_stages as fs

    looping = _waiting(db)
    other = _waiting(db, number=3036)
    merged_at = (utcnow() - timedelta(hours=30)).replace(microsecond=0)
    hop = "https://api.github.com/repositories/42/pulls/3035?hop="
    routes = {_OLD: _Resp(301, headers={"Location": hop + "1"})}
    for n in range(1, 10):
        routes[hop + str(n)] = _Resp(301, headers={"Location": hop + str(n + 1)})
    routes["https://api.github.com/repos/asc-me/graphban/pulls/3036"] = _Resp(
        200, _merged_body(merged_at))
    calls = []
    _github(monkeypatch, _renamed(routes, calls))
    ci_pull.run_once(db, now=1000.0)

    chased = [u for u, _ in calls if "3035" in u]
    assert len(chased) == ci_pull.MAX_REDIRECTS + 1
    db.expire_all()
    assert [r.ended_at for r in fs.rows_for(db, looping.id)] == [None]
    assert [fs._aware(r.ended_at) for r in fs.rows_for(db, other.id)] == [merged_at]
    left = _flow(db)["merge_wait_left_out"]
    assert left["reasons"] == [{
        "reason": f"{ci_pull.MERGE_PREFIX}: GitHub redirected more than "
                  f"{ci_pull.MAX_REDIRECTS} times", "count": 1}]


def test_requests_spent_on_redirects_count_toward_the_per_pass_limit(db, monkeypatch):
    from app.services import flow_stages as fs

    monkeypatch.setattr(ci_pull, "MERGE_READS_PER_PASS", 3)
    merged_at = (utcnow() - timedelta(hours=30)).replace(microsecond=0)
    routes = {}
    items = []
    for n in range(3):
        number = 5000 + n
        items.append(_waiting(db, number=number))
        old = f"https://api.github.com/repos/asc-me/graphban/pulls/{number}"
        new = f"https://api.github.com/repositories/42/pulls/{number}"
        routes[old] = _Resp(301, headers={"Location": new})
        routes[new] = _Resp(200, _merged_body(merged_at))
    calls = []
    _github(monkeypatch, _renamed(routes, calls))

    spent = []
    for clock in (1000.0, 1001.0, 1002.0):
        before = len(calls)
        ci_pull.run_once(db, now=clock)
        spent.append(len(calls) - before)
    # Two requests an item: the first pass closes one and is cut short on the second, which
    # is noted nothing and asked whole in the next pass.
    assert spent == [3, 3, 2]
    assert all(n <= 3 for n in spent)
    db.expire_all()
    for it in items:
        assert [fs._aware(r.ended_at) for r in fs.rows_for(db, it.id)] == [merged_at]


def test_a_pr_closed_without_merging_ends_the_stage_and_is_not_merged(db, monkeypatch):
    from app.services import flow_stages as fs

    item = _waiting(db)
    closed_at = (utcnow() - timedelta(days=1)).replace(microsecond=0)
    _github(monkeypatch, _pulls({"3035": _Resp(200, {
        "state": "closed", "merged_at": None,
        "closed_at": closed_at.isoformat().replace("+00:00", "Z")})}))
    ci_pull.run_once(db, now=1000.0)

    db.expire_all()
    rows = fs.rows_for(db, item.id)
    assert [fs._aware(r.ended_at) for r in rows] == [closed_at]
    page = _flow(db)
    assert page["headline"]["items_merged"] == 0
    assert page["merged"] == []
    # Its wait up to the close is still time it spent waiting.
    assert _w2m_hours(page) == pytest.approx(24.0, abs=0.01)


@pytest.mark.parametrize("status", [403, 404])
def test_a_pr_github_will_not_show_adds_no_merge_wait_and_is_counted(db, monkeypatch, status):
    item = _waiting(db)
    _github(monkeypatch, _pulls({"3035": _Resp(status)}))
    assert _w2m_hours(_flow(db)) == pytest.approx(48.0, abs=0.01)  # before any pass
    ci_pull.run_once(db, now=1000.0)

    page = _flow(db)
    assert _w2m_hours(page) == 0
    left = page["merge_wait_left_out"]
    assert left["count"] == 1
    assert len(left["items"]) == 1
    assert left["reasons"] == [{"reason": f"{ci_pull.MERGE_PREFIX}: GitHub answered {status}",
                                "count": 1}]
    assert "1 item is left out of Waiting to merge" in left["sentence"]
    # Nothing on the item claims a merge.
    from app.services import flow_stages as fs
    db.expire_all()
    assert fs.forge_outcome(db.get(type(item), item.id)) is None


def test_no_token_asks_nothing_and_leaves_the_wait_out(db, monkeypatch):
    _waiting(db)
    monkeypatch.setattr(settings, "github_token", "", raising=False)
    calls = _github(monkeypatch, _pulls({}))
    ci_pull.run_once(db, now=1000.0)

    assert calls == []
    page = _flow(db)
    assert _w2m_hours(page) == 0
    assert page["merge_wait_left_out"]["reasons"][0]["reason"].startswith(ci_pull.MERGE_PREFIX)
    assert "no token" in page["merge_wait_left_out"]["reasons"][0]["reason"]


def test_a_pr_still_open_keeps_its_wait_and_is_asked_again_later(db, monkeypatch):
    from app.services import flow_stages as fs

    item = _waiting(db)
    seen = []
    _github(monkeypatch, _pulls({"3035": _Resp(200, {"state": "open", "merged_at": None})},
                                seen))
    ci_pull.run_once(db, now=1000.0)
    ci_pull.run_once(db, now=1100.0)   # inside the gap: not asked again
    assert len(seen) == 1

    db.expire_all()
    assert [r.ended_at for r in fs.rows_for(db, item.id)] == [None]
    page = _flow(db)
    assert _w2m_hours(page) == pytest.approx(48.0, abs=0.01)
    assert page["merge_wait_left_out"] is None
    ci_pull.run_once(db, now=1000.0 + ci_pull.MERGE_POLL_SECONDS)
    assert len(seen) == 2


def test_a_later_readable_answer_drops_the_left_out_note(db, monkeypatch):
    item = _waiting(db)
    answers = {"3035": _Resp(404)}
    _github(monkeypatch, _pulls(answers))
    ci_pull.run_once(db, now=1000.0)
    assert _flow(db)["merge_wait_left_out"]["count"] == 1
    answers["3035"] = _Resp(200, {"state": "open", "merged_at": None})
    ci_pull.run_once(db, now=1000.0 + ci_pull.REFUSED_FIRST_SECONDS)
    assert _flow(db)["merge_wait_left_out"] is None
    assert item.id


def test_a_drain_merge_is_recorded_as_today_with_no_second_row(db, monkeypatch):
    from app.services import fleet as fleet_svc
    from app.services import flow_stages as fs

    item = _waiting(db)
    items_svc.update_item(db, item.id, evidence=[{
        "kind": "url", "detail": f"{fleet_svc.MERGE_RECEIPT_PREFIX} abc", "commit": "e" * 40,
        "url": "https://github.com/asc-me/graphban/commit/eee"}])
    db.commit()
    seen = []
    _github(monkeypatch, _pulls({}, seen))
    ci_pull.run_once(db, now=1000.0)

    assert seen == []
    db.expire_all()
    rows = fs.rows_for(db, item.id)
    assert len(rows) == 1 and rows[0].ended_at is not None
    assert fs.forge_outcome(db.get(type(item), item.id)) is None


def test_one_pass_stores_the_timings_and_closes_the_merge_wait_of_one_item(db, monkeypatch):
    """A done item can be owed both reads: its CI timings (GRPH-3036) and its PR's merge."""
    from app.services import flow_ci
    from app.services import flow_stages as fs

    head = _sha("both-reads")
    item = _waiting(db, evidence=[{
        "kind": "attestation", "adapter": "github-actions", "commit": head,
        "predicates": [{"name": "suite_green", "passed": True, "detail": "ok"}]}])
    item.head_commit = head
    item.done_at = utcnow()
    db.commit()
    merged_at = (utcnow() - timedelta(days=1)).replace(microsecond=0)
    check = dict(_check("test"), id=1, started_at="2026-12-24T10:00:00Z",
                 completed_at="2026-12-24T10:04:00Z")
    pulls = _pulls({"3035": _Resp(200, _merged_body(merged_at))})
    _github(monkeypatch, lambda url, headers: (
        pulls(url, headers) if "/pulls/" in url else _ok(url, headers, [check])))
    ci_pull.run_once(db, now=1000.0)

    db.expire_all()
    [run] = flow_ci.item_runs(db, item.id)
    assert run["elapsed_seconds"] == 240
    [row] = fs.rows_for(db, item.id)
    assert fs._aware(row.ended_at) == merged_at


# ---- a note is about one pull request (GRPH-3035, review of 1113e44e) -----------------------

def _closed_body(at):
    return {"state": "closed", "merged_at": None,
            "closed_at": at.isoformat().replace("+00:00", "Z")}


def _redeliver(db, item, url):
    """Send a done item back, then deliver it again on another pull request."""
    items_svc.update_item(db, item.id, status="next")
    it = db.get(type(item), item.id)
    it.github_url = url
    it.status = "done"
    db.commit()
    db.expire_all()
    return db.get(type(item), item.id)


def _closed_then_redelivered(db, monkeypatch, url, answers, seen):
    """PR #3035 closed unmerged and noted; the item is then redelivered on `url`."""
    item = _waiting(db)
    closed_at = (utcnow() - timedelta(days=1)).replace(microsecond=0)
    answers["3035"] = _Resp(200, _closed_body(closed_at))
    _github(monkeypatch, _pulls(answers, seen))
    ci_pull.run_once(db, now=1000.0)
    db.expire_all()
    from app.services import flow_stages as fs
    assert fs.forge_outcome(db.get(type(item), item.id)) == (fs.FORGE_CLOSED, closed_at)
    return _redelivered_open(db, _redeliver(db, item, url))


def _redelivered_open(db, item):
    from app.services import flow_stages as fs
    rows = fs.rows_for(db, item.id)
    # The old PR's note says nothing about the new PR: its wait is open and measured.
    assert fs.forge_outcome(item) is None
    assert (rows[-1].stage, rows[-1].ended_at) == (fs.WAITING_TO_MERGE, None)
    assert len([r for r in rows if r.stage == fs.WAITING_TO_MERGE]) == 2
    return item


def test_a_note_about_the_old_pr_does_not_end_the_wait_of_the_new_one(db, monkeypatch):
    from app.services import flow_stages as fs

    answers, seen = {"3099": _Resp(200, {"state": "open", "merged_at": None})}, []
    item = _closed_then_redelivered(
        db, monkeypatch, "https://github.com/asc-me/graphban/pull/3099", answers, seen)
    later = 1000.0 + ci_pull.MERGE_POLL_SECONDS
    ci_pull.run_once(db, now=later)
    # The pull asks about the PR the item records now, and an open PR keeps its wait.
    assert seen[-1] == "https://api.github.com/repos/asc-me/graphban/pulls/3099"
    assert len(seen) == 2
    db.expire_all()
    assert fs.rows_for(db, item.id)[-1].ended_at is None
    assert _flow(db)["headline"]["items_merged"] == 0

    merged_at = utcnow().replace(microsecond=0) + timedelta(seconds=1)
    answers["3099"] = _Resp(200, _merged_body(merged_at))
    ci_pull.run_once(db, now=later + ci_pull.MERGE_POLL_SECONDS)
    db.expire_all()
    it = db.get(type(item), item.id)
    assert fs.forge_outcome(it) == (fs.FORGE_MERGED, merged_at)
    assert fs._aware(fs.rows_for(db, item.id)[-1].ended_at) == merged_at
    assert fs.stage_for(db, it) is None


def test_a_drain_merge_of_the_new_pr_is_merged_whatever_the_old_pr_s_note_says(
        db, monkeypatch):
    from app.services import fleet as fleet_svc
    from app.services import flow_stages as fs

    item = _closed_then_redelivered(
        db, monkeypatch, "https://github.com/asc-me/graphban/pull/3099", {}, [])
    items_svc.update_item(db, item.id, evidence=[{
        "kind": "url", "detail": f"{fleet_svc.MERGE_RECEIPT_PREFIX} abc", "commit": "e" * 40,
        "url": "https://github.com/asc-me/graphban/commit/eee"}])
    db.commit()
    db.expire_all()
    assert fleet_svc.merge_landed(db.get(type(item), item.id))
    assert all(r.ended_at is not None for r in fs.rows_for(db, item.id))
    page = _flow(db)
    assert page["headline"]["items_merged"] == 1
    assert [m["item"] for m in page["merged"]] == [item.key]


def test_a_drain_merge_receipt_wins_over_a_closed_note_about_the_same_pr(db, monkeypatch):
    """GitHub showed the PR closed before the drain's receipt landed: the receipt decides."""
    from app.services import fleet as fleet_svc

    item = _waiting(db)
    closed_at = (utcnow() - timedelta(days=1)).replace(microsecond=0)
    _github(monkeypatch, _pulls({"3035": _Resp(200, _closed_body(closed_at))}))
    ci_pull.run_once(db, now=1000.0)
    assert _flow(db)["headline"]["items_merged"] == 0
    items_svc.update_item(db, item.id, evidence=[{
        "kind": "url", "detail": f"{fleet_svc.MERGE_RECEIPT_PREFIX} abc", "commit": "e" * 40,
        "url": "https://github.com/asc-me/graphban/commit/eee"}])
    db.commit()
    assert _flow(db)["headline"]["items_merged"] == 1


def test_the_same_number_in_another_repository_is_another_pull_request(db, monkeypatch):
    from app.services import flow_stages as fs

    seen = []
    item = _closed_then_redelivered(
        db, monkeypatch, "https://github.com/asc-me/other/pull/3035", {}, seen)
    ci_pull.run_once(db, now=1000.0 + ci_pull.MERGE_POLL_SECONDS)
    assert seen == ["https://api.github.com/repos/asc-me/graphban/pulls/3035",
                    "https://api.github.com/repos/asc-me/other/pulls/3035"]
    # GitHub says the same of the second one: a note of its own ends its wait.
    db.expire_all()
    it = db.get(type(item), item.id)
    assert fs.forge_outcome(it) is not None and fs.forge_outcome(it)[0] == fs.FORGE_CLOSED
    assert all(r.ended_at is not None for r in fs.rows_for(db, item.id))


def test_a_second_pr_recorded_only_as_evidence_is_the_one_asked_about(db, monkeypatch):
    """What a drain leaves: no `github_url`, one `draft PR opened` row per pull request."""
    from app.services import fleet as fleet_svc
    from app.services import flow_stages as fs

    def opened(number):
        return {"kind": "url", "detail": f"{fleet_svc.PR_RECEIPT_PREFIX} for b{number}",
                "url": f"https://github.com/asc-me/graphban/pull/{number}"}

    def deliver(item, number):
        items_svc.update_item(db, item.id, evidence=[opened(number)])
        it = db.get(type(item), item.id)
        it.status = "done"
        db.commit()
        db.expire_all()
        return db.get(type(item), item.id)

    item = items_svc.create_item(db, project_id="core", title="two PRs", status="next")
    item = deliver(item, 501)
    assert fs.rows_for(db, item.id)[-1].stage == fs.WAITING_TO_MERGE
    closed_at = utcnow().replace(microsecond=0) + timedelta(seconds=1)
    answers = {"501": _Resp(200, _closed_body(closed_at)),
               "502": _Resp(200, {"state": "open", "merged_at": None})}
    seen = []
    _github(monkeypatch, _pulls(answers, seen))
    ci_pull.run_once(db, now=1000.0)
    db.expire_all()
    assert fs.stage_for(db, db.get(type(item), item.id)) is None

    it = db.get(type(item), item.id)
    it.status = "next"
    db.commit()
    item = deliver(item, 502)
    assert fs.waited_pr_url(item).endswith("/pull/502")
    assert (fs.rows_for(db, item.id)[-1].stage, fs.rows_for(db, item.id)[-1].ended_at) == (
        fs.WAITING_TO_MERGE, None)
    ci_pull.run_once(db, now=1000.0 + ci_pull.MERGE_POLL_SECONDS)
    assert [u.rsplit("/", 1)[-1] for u in seen] == ["501", "502"]
    db.expire_all()
    assert fs.rows_for(db, item.id)[-1].ended_at is None


def _numbers(urls):
    return [u.rsplit("/", 1)[-1] for u in urls]


def _refused_wait_the_merge_gap(monkeypatch):
    """Hold the wait of a refused PR (GRPH-3144) at the merge gap: these tests are about the
    order of the queue, and need its rows due again at one steady interval."""
    monkeypatch.setattr(ci_pull, "REFUSED_FIRST_SECONDS", float(ci_pull.MERGE_POLL_SECONDS))
    monkeypatch.setattr(ci_pull, "REFUSED_MAX_SECONDS", float(ci_pull.MERGE_POLL_SECONDS))


def test_rows_that_never_resolve_do_not_keep_the_rows_behind_them_from_being_asked(
        db, monkeypatch):
    """More unresolved rows than one MERGE_POLL_SECONDS window of passes can read: at one
    read a pass, 60 s apart, a window reads 10 items. With 12 older PRs GitHub answers 404
    for, the oldest are due again at pass 11. A pass that takes the oldest due row first
    gives them every read from then on and never asks the 13th."""
    from app.services import flow_stages as fs

    monkeypatch.setattr(ci_pull, "MERGE_READS_PER_PASS", 1)
    _refused_wait_the_merge_gap(monkeypatch)
    assert ci_pull.MERGE_POLL_SECONDS // 60 < 12
    lost = [_waiting(db, number=7000 + n) for n in range(12)]
    merged = _waiting(db, number=7100)
    merged_at = (utcnow() - timedelta(hours=20)).replace(microsecond=0)
    answers = {str(7000 + n): _Resp(404) for n in range(12)}
    answers["7100"] = _Resp(200, _merged_body(merged_at))
    seen = []
    _github(monkeypatch, _pulls(answers, seen))

    for n in range(13):
        ci_pull.run_once(db, now=1000.0 + 60.0 * n)
    # One read a pass, and every PR was asked once before any was asked twice.
    assert _numbers(seen) == [str(7000 + n) for n in range(12)] + ["7100"]
    db.expire_all()
    assert [fs._aware(r.ended_at) for r in fs.rows_for(db, merged.id)] == [merged_at]

    # The rows that stay unreadable are asked again in turn, longest ago first.
    del seen[:]
    for n in range(13, 37):
        ci_pull.run_once(db, now=1000.0 + 60.0 * n)
    assert len(seen) == 24
    assert _numbers(seen[:12]) == [str(7000 + n) for n in range(12)]
    assert _numbers(seen[12:]) == [str(7000 + n) for n in range(12)]
    page = _flow(db)
    assert page["merge_wait_left_out"]["count"] == len(lost)
    # Only the merged PR's wait is counted: two days ago to 20 hours ago.
    assert _w2m_hours(page) == pytest.approx(28.0, abs=0.01)


def test_an_item_with_no_token_is_noted_without_spending_one_of_the_pass_s_reads(
        db, monkeypatch):
    """No token costs no request, so it is not charged against MERGE_READS_PER_PASS: every
    such item is left out after one pass, however many there are."""
    monkeypatch.setattr(ci_pull, "MERGE_READS_PER_PASS", 2)
    for n in range(7):
        _waiting(db, number=7200 + n)
    monkeypatch.setattr(settings, "github_token", "", raising=False)
    calls = _github(monkeypatch, _pulls({}))
    ci_pull.run_once(db, now=1000.0)

    assert calls == []
    page = _flow(db)
    assert page["merge_wait_left_out"]["count"] == 7
    assert _w2m_hours(page) == 0


def test_the_items_one_pass_looks_at_are_bounded_and_the_rest_follow(db, monkeypatch):
    monkeypatch.setattr(ci_pull, "MERGE_LOOKS_PER_PASS", 3)
    for n in range(7):
        _waiting(db, number=7300 + n)
    monkeypatch.setattr(settings, "github_token", "", raising=False)
    _github(monkeypatch, _pulls({}))

    counts = []
    for n in range(3):
        ci_pull.run_once(db, now=1000.0 + 60.0 * n)
        counts.append(_flow(db)["merge_wait_left_out"]["count"])
    assert counts == [3, 6, 7]


def test_a_pr_that_is_not_on_github_does_not_take_a_read_from_one_that_is(db, monkeypatch):
    from app.services import flow_stages as fs

    monkeypatch.setattr(ci_pull, "MERGE_READS_PER_PASS", 1)
    elsewhere = []
    for n in range(3):
        item = _waiting(db, number=7400 + n)
        item.github_url = f"https://gitlab.com/asc-me/graphban/-/merge_requests/{7400 + n}"
        db.commit()
        elsewhere.append(item)
    merged = _waiting(db, number=7500)
    merged_at = (utcnow() - timedelta(hours=20)).replace(microsecond=0)
    seen = []
    _github(monkeypatch, _pulls({"7500": _Resp(200, _merged_body(merged_at))}, seen))
    ci_pull.run_once(db, now=1000.0)

    assert _numbers(seen) == ["7500"]
    db.expire_all()
    assert [fs._aware(r.ended_at) for r in fs.rows_for(db, merged.id)] == [merged_at]
    left = _flow(db)["merge_wait_left_out"]
    assert left["count"] == 3
    assert left["reasons"][0]["reason"] == ci_pull.NOT_ON_GITHUB


def test_after_a_restart_an_item_never_noted_is_asked_before_the_noted_ones(db, monkeypatch):
    """`_next_poll` dies with the process; the `merge/{item}` notes do not. A new leader
    asks the item with no note first, then the noted ones, the oldest note first, and not
    the oldest row first."""
    from app.services import flow_stages as fs

    monkeypatch.setattr(ci_pull, "MERGE_READS_PER_PASS", 1)
    _refused_wait_the_merge_gap(monkeypatch)
    _waiting(db, number=7600)
    _waiting(db, number=7601)
    answers = {"7600": _Resp(404), "7601": _Resp(404)}
    seen = []
    _github(monkeypatch, _pulls(answers, seen))
    ci_pull.run_once(db, now=1000.0)
    ci_pull.run_once(db, now=1060.0)
    # 7600 is due again before 7601 is, so its note becomes the newer of the two.
    ci_pull.run_once(db, now=1000.0 + ci_pull.MERGE_POLL_SECONDS)
    assert _numbers(seen) == ["7600", "7601", "7600"]

    merged = _waiting(db, number=7602)
    merged_at = (utcnow() - timedelta(hours=20)).replace(microsecond=0)
    answers["7602"] = _Resp(200, _merged_body(merged_at))
    with ci_pull._lock:
        ci_pull._next_poll.clear()      # a new leader: no memory of what was asked
        ci_pull._refused.clear()
    del seen[:]
    for n in range(3):
        ci_pull.run_once(db, now=5.0 + 60.0 * n)
    assert _numbers(seen) == ["7602", "7601", "7600"]
    db.expire_all()
    assert [fs._aware(r.ended_at) for r in fs.rows_for(db, merged.id)] == [merged_at]


def test_a_rate_limit_leaves_the_item_first_in_the_queue(db, monkeypatch):
    """A spent budget asks nothing more and notes nothing; the item it stopped on was not
    answered, so it is asked first once the budget is back, not MERGE_POLL_SECONDS later."""
    monkeypatch.setattr(ci_pull, "MERGE_READS_PER_PASS", 1)
    _waiting(db, number=7700)
    _waiting(db, number=7701)
    answers = {"7700": _Resp(429, headers={"Retry-After": "120"}),
               "7701": _Resp(200, {"state": "open", "merged_at": None})}
    seen = []
    _github(monkeypatch, _pulls(answers, seen))
    ci_pull.run_once(db, now=1000.0)
    ci_pull.run_once(db, now=1060.0)        # inside the backoff: nothing is asked
    assert _numbers(seen) == ["7700"]
    assert _flow(db)["merge_wait_left_out"] is None

    answers["7700"] = _Resp(200, {"state": "open", "merged_at": None})
    ci_pull.run_once(db, now=1121.0)
    ci_pull.run_once(db, now=1181.0)
    assert _numbers(seen) == ["7700", "7700", "7701"]


def test_a_gitlab_project_the_token_cannot_see_is_unreachable_not_an_empty_pipeline_list(
        db, monkeypatch):
    """GRPH-2863 acceptance: GitLab answers the pipeline read with 404 — the project is not
    visible to the token. Nothing is written, the reason says `unreachable` (never an empty
    list judged absent), and the grant is stored `unreachable`."""
    import httpx

    from app.models import InstallationGrant
    from app.services import installation_sync
    head = _sha("lab-unreachable")
    item = _lab_item(db, head)
    _install_gitlab(db, holder="org")
    _mint(monkeypatch, installation_sync.TokenResult(
        status="ok", token="glpat-project-token", expires_at="2099-01-01T00:00:00Z"))
    lab = _Lab([])
    lab.handler = lambda request: httpx.Response(404, json={"message": "404 Project Not Found"})
    lab.install(monkeypatch)
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    assert _suite(item) == []
    clause = ci_pull.refusal_clause([head], db)
    assert f"{LAB_REPO} is unreachable" in clause and "not an empty pipeline list" in clause
    grant = db.query(InstallationGrant).filter_by(installation_id="ins_lab").one()
    assert grant.reach == "unreachable"


# ---- a cancelled run a newer one replaced (GRPH-3227) ---------------------------------------
# One workflow started twice on one head, the first run cancelled: the commit keeps both
# runs' jobs, and only the newer run may decide.


def _attempt(run_id, *, status="completed", conclusion="success", workflow=5):
    return {**_run(run_id, status=status, conclusion=conclusion,
                   url=f"https://github.com/asc-me/graphban/actions/runs/{run_id}"),
            "workflow_id": workflow, "run_number": run_id, "check_suite_id": 1000 + run_id}


def _job(run_id, status="completed", conclusion="success", name="CI"):
    return {**_check(name, status, conclusion), "check_suite": {"id": 1000 + run_id}}


def _twice(monkeypatch, route, old, new, old_jobs, new_jobs, **kwargs):
    """`old` and `new` served over the check-runs route or the Actions fallback."""
    checks = [*old_jobs, *new_jobs] if route == "checks" else None
    return _owing(monkeypatch, checks=kwargs.pop("listed", checks), runs=[new, old],
                  jobs={old["id"]: old_jobs, new["id"]: new_jobs}, **kwargs)


ROUTES = pytest.mark.parametrize("route", ["checks", "actions"])


@ROUTES
def test_a_replaced_cancelled_run_does_not_fail_a_head_the_newer_run_passes(
        db, monkeypatch, route):
    item = _item(db, head=_sha(f"twice-pass-{route}"))
    _twice(monkeypatch, route, _attempt(1, conclusion="cancelled"), _attempt(2),
           [_job(1, conclusion="cancelled")], [_job(2)])
    assert [pred["passed"] for pred in _pulled(db, item)] == [True]


@ROUTES
@pytest.mark.parametrize("jobs", [True, False], ids=["jobs", "no-jobs-yet"])
def test_a_replaced_cancelled_run_waits_while_the_newer_run_runs(db, monkeypatch, route, jobs):
    item = _item(db, head=_sha(f"twice-wait-{route}-{jobs}"))
    _twice(monkeypatch, route, _attempt(1, conclusion="cancelled"),
           _attempt(2, status="in_progress", conclusion=None),
           [_job(1, conclusion="cancelled")],
           [_job(2, status="in_progress", conclusion=None)] if jobs else [])
    assert _pulled(db, item) == []
    assert "still running" in _refusal(db, item)


@ROUTES
def test_a_replaced_cancelled_run_leaves_the_newer_runs_failure(db, monkeypatch, route):
    item = _item(db, head=_sha(f"twice-fail-{route}"))
    _twice(monkeypatch, route, _attempt(1, conclusion="cancelled"),
           _attempt(2, conclusion="failure"),
           [_job(1, conclusion="cancelled", name="old")], [_job(2, conclusion="failure")])
    [pred] = _pulled(db, item)
    assert pred["passed"] is False
    assert "CI (failure)" in pred["detail"]
    assert "cancelled" not in pred["detail"]


@ROUTES
def test_a_cancelled_run_with_no_newer_run_of_its_workflow_is_a_failure(db, monkeypatch, route):
    item = _item(db, head=_sha(f"twice-other-{route}"))
    _twice(monkeypatch, route, _attempt(1, conclusion="cancelled"),
           _attempt(2, workflow=6), [_job(1, conclusion="cancelled")], [_job(2)])
    [pred] = _pulled(db, item)
    assert pred["passed"] is False
    assert "cancelled" in pred["detail"]


def test_a_token_that_cannot_list_runs_keeps_the_cancelled_check(db, monkeypatch):
    item = _item(db, head=_sha("twice-unlisted"))
    _twice(monkeypatch, "checks", _attempt(1, conclusion="cancelled"), _attempt(2),
           [_job(1, conclusion="cancelled")], [_job(2)], refuse=("runs",))
    assert [pred["passed"] for pred in _pulled(db, item)] == [False]


def test_a_server_fault_listing_runs_writes_nothing(db, monkeypatch):
    item = _item(db, head=_sha("twice-fault"))
    _twice(monkeypatch, "checks", _attempt(1, conclusion="cancelled"), _attempt(2),
           [_job(1, conclusion="cancelled")], [_job(2)], refuse=("runs",), status=502)
    assert _pulled(db, item) == []
    assert "GitHub answered 502" in _refusal(db, item)


def _at(job, minute):
    return {**job, "completed_at": f"2026-12-27T10:{minute:02d}:00Z"}


@ROUTES
def test_an_older_run_that_really_failed_is_not_hidden_by_a_newer_pass(db, monkeypatch, route):
    """Its sibling was cancelled by fail-fast, after the failure, and the gate failed last."""
    item = _item(db, head=_sha(f"twice-failfast-{route}"))
    _twice(monkeypatch, route, _attempt(1, conclusion="failure"), _attempt(2),
           [_at(_job(1, conclusion="failure", name="Backend (1/3)"), 1),
            _at(_job(1, conclusion="cancelled", name="Backend (2/3)"), 2),
            _at(_job(1, conclusion="failure"), 3)], [_job(2)])
    [pred] = _pulled(db, item)
    assert pred["passed"] is False
    assert "Backend (1/3) (failure)" in pred["detail"]


@ROUTES
@pytest.mark.parametrize("cancelled", ["cancelled", None], ids=["untimed", "no-cancelled-job"])
def test_an_older_failure_nothing_shows_was_cancelled_stands(db, monkeypatch, route, cancelled):
    item = _item(db, head=_sha(f"twice-unproven-{route}-{cancelled}"))
    jobs = [_job(1, conclusion="failure")]
    if cancelled:
        jobs.append(_job(1, conclusion=cancelled, name="Backend (2/3)"))
    _twice(monkeypatch, route, _attempt(1, conclusion="failure"), _attempt(2), jobs, [_job(2)])
    assert [pred["passed"] for pred in _pulled(db, item)] == [False]


#: A cancelled run whose `if: always()` gate failed, before and after its matrix expanded.
GATED = {
    "unexpanded": [_job(1, conclusion="cancelled", name="Backend (${{ matrix.shard }}/3)"),
                   _job(1, conclusion="failure")],
    "expanded": [_at(_job(1, conclusion="cancelled", name="Backend (1/3)"), 1),
                 _at(_job(1, conclusion="cancelled", name="Backend (2/3)"), 2),
                 _at(_job(1, conclusion="failure"), 3)],
}


@ROUTES
@pytest.mark.parametrize("shape", list(GATED))
@pytest.mark.parametrize("newer", ["success", "failure", None])
def test_a_cancelled_run_its_gate_job_turned_into_a_failure_is_replaced(
        db, monkeypatch, route, shape, newer):
    item = _item(db, head=_sha(f"twice-gate-{route}-{shape}-{newer}"))
    status = "completed" if newer else "in_progress"
    _twice(monkeypatch, route, _attempt(1, conclusion="failure"),
           _attempt(2, status=status, conclusion=newer), GATED[shape],
           [_job(2, status=status, conclusion=newer)])
    assert [pred["passed"] for pred in _pulled(db, item)] == (
        [newer == "success"] if newer else [])


@pytest.mark.parametrize("left", [1, 0], ids=["gate-only", "nothing"])
def test_a_replaced_run_is_known_by_its_own_jobs_when_the_commit_no_longer_lists_them(
        db, monkeypatch, left):
    item = _item(db, head=_sha(f"twice-dropped-{left}"))
    _twice(monkeypatch, "checks", _attempt(1, conclusion="failure"), _attempt(2),
           GATED["expanded"], [_job(2)],
           listed=[*GATED["expanded"][3 - left:], _job(2)])
    assert [pred["passed"] for pred in _pulled(db, item)] == [True]


@pytest.mark.parametrize("status,verdict", [(403, [False]), (502, [])])
def test_an_older_runs_jobs_that_cannot_be_read(db, monkeypatch, status, verdict):
    item = _item(db, head=_sha(f"twice-jobs-{status}"))
    _twice(monkeypatch, "checks", _attempt(1, conclusion="failure"), _attempt(2),
           GATED["expanded"], [_job(2)], refuse=("jobs",), status=status)
    assert [pred["passed"] for pred in _pulled(db, item)] == verdict


# ---- an older failed run of more than a page of jobs (GRPH-3231) ----------------------------


def _big(conclusion, last):
    """149 matrix jobs completed at 10:00:00..10:02:28, then `last` a minute after them."""
    return [{**_job(1, conclusion=conclusion, name=f"Backend ({n}/149)"),
             "completed_at": f"2026-12-27T10:{n // 60:02d}:{n % 60:02d}Z"}
            for n in range(149)] + [{**last, "completed_at": "2026-12-27T10:59:00Z"}]


@ROUTES
@pytest.mark.parametrize("cancelled", [True, False], ids=["replaced", "really-failed"])
def test_an_older_failed_run_of_more_than_a_page_of_jobs_gets_a_verdict(
        db, monkeypatch, route, cancelled):
    """Its jobs run past the first page: all of them are read, and the head is judged."""
    item = _item(db, head=_sha(f"twice-big-{route}-{cancelled}"))
    old_jobs = _big("cancelled" if cancelled else "success", _job(1, conclusion="failure"))
    calls = _twice(monkeypatch, route, _attempt(1, conclusion="failure"), _attempt(2),
                   old_jobs, [_job(2)])
    assert [pred["passed"] for pred in _pulled(db, item)] == [cancelled]
    assert any(call["url"].endswith("/actions/runs/1/jobs?per_page=100&page=2")
               for call in calls)


# ---- a real failure is not hidden by a cancel and a newer run that ran nothing (GRPH-3230) ----


def _timed(job, started, ended):
    return {**job, "started_at": f"2026-12-28T02:44:{started:02d}Z",
            "completed_at": f"2026-12-28T02:44:{ended:02d}Z"}


def _failed_then_cancelled():
    return [_timed(_job(1, conclusion="failure", name="Unit"), 1, 5),
            _timed(_job(1, conclusion="cancelled", name="Lint"), 1, 9)]


def _skipped(name):
    return _job(2, conclusion="skipped", name=name)


@ROUTES
@pytest.mark.parametrize("old", ["failed-first", "only-cancelled"])
@pytest.mark.parametrize("newer_conclusion", ["success", "skipped"])
def test_a_newer_run_that_skipped_every_job_never_stands_in_for_a_cancelled_run(
        db, monkeypatch, route, old, newer_conclusion):
    item = _item(db, head=_sha(f"skipped-{route}-{old}-{newer_conclusion}"))
    old_jobs = (_failed_then_cancelled() if old == "failed-first"
                else [_job(1, conclusion="cancelled", name="Lint")])
    _twice(monkeypatch, route, _attempt(1, conclusion="cancelled"),
           _attempt(2, conclusion=newer_conclusion), old_jobs,
           [_skipped("Unit"), _skipped("Lint")])
    assert [pred["passed"] for pred in _pulled(db, item)] == [False]


@ROUTES
def test_a_failure_before_a_cancel_stays_a_failure_when_the_newer_run_passed(
        db, monkeypatch, route):
    item = _item(db, head=_sha(f"failed-first-pass-{route}"))
    _twice(monkeypatch, route, _attempt(1, conclusion="cancelled"), _attempt(2),
           _failed_then_cancelled(), [_job(2, name="Unit")])
    assert [pred["passed"] for pred in _pulled(db, item)] == [False]


@ROUTES
def test_a_cancelled_run_whose_jobs_cannot_be_read_is_not_green(db, monkeypatch, route):
    item = _item(db, head=_sha(f"cancelled-unread-{route}"))
    _twice(monkeypatch, route, _attempt(1, conclusion="cancelled"), _attempt(2),
           [_job(1, conclusion="cancelled")], [_job(2)], refuse=("jobs",), status=403)
    assert True not in [pred["passed"] for pred in _pulled(db, item)]


# ---- a failure is placed by its time before any job's name is read (GRPH-3232) ---------------

#: The run of the incident, as (name, conclusion, started, ended), times in seconds after
#: 02:44:00. All 15 cancelled jobs ended at :20 with no runner, some "started" a second later
#: (which ones was not recorded). The names are ci.yml's, its 15 jobs besides the gate.
INCIDENT = [
    ("What changed", "cancelled", 20, 20),
    ("Refusal ratchet", "cancelled", 21, 20),
    ("Backend tests (SQLite) (${{ matrix.shard }}/3)", "cancelled", 21, 20),
    ("Backend every-tool ratchet (SQLite shards merged)", "cancelled", 21, 20),
    ("Backend tests (Postgres + pgvector) (${{ matrix.shard }}/3)", "cancelled", 21, 20),
    ("Backend wheel installs (non-editable)", "cancelled", 21, 20),
    ("Frontend tests + typecheck + build", "cancelled", 21, 20),
    ("Fleet supervisor tests", "cancelled", 21, 20),
    ("gbagent project instructions", "cancelled", 21, 20),
    ("CLI tests", "cancelled", 21, 20),
    ("Fleet tests (Windows) (${{ matrix.shard }}/3)", "cancelled", 21, 20),
    ("CLI tests (Windows)", "cancelled", 21, 20),
    ("Windows shards cover the whole fleet suite", "cancelled", 21, 20),
    ("Fleet-only shadow selection (advisory)", "cancelled", 21, 20),
    ("Security scans", "cancelled", 20, 20),
    ("CI", "failure", 21, 128),
]
#: What the newer run rightly skipped: seven jobs by path filter, and the push-only shadow job.
PATH_SKIPPED = ["Frontend tests + typecheck + build", "Fleet supervisor tests",
                "gbagent project instructions", "CLI tests",
                "Fleet tests (Windows) (${{ matrix.shard }}/3)", "CLI tests (Windows)",
                "Windows shards cover the whole fleet suite",
                "Fleet-only shadow selection (advisory)"]
INCIDENT_RERUN = ["What changed", "Refusal ratchet", "Backend tests (SQLite) (1/3)",
                  "Backend tests (Postgres + pgvector) (1/3)", "Security scans", "CI"]

MATRIX = "Backend (${{ matrix.shard }}/3)"
#: A real failure and a matrix that never expanded. None of these may read as green.
UNIT_FAILED = {
    "before the cancel": [("Unit", "failure", 1, 5), ("Lint", "cancelled", 1, 9),
                          (MATRIX, "cancelled", 10, 9)],
    "before, with a gate after": [("Unit", "failure", 1, 5), (MATRIX, "cancelled", 10, 9),
                                  ("CI", "failure", 10, 12)],
    "running when the cancel came": [("Unit", "failure", 1, 11), (MATRIX, "cancelled", 10, 9)],
    "no times": [("Unit", "failure"), (MATRIX, "cancelled")],
    "no times, with a gate": [("Unit", "failure"), (MATRIX, "cancelled"), ("CI", "failure")],
    "cancel not timed": [("Unit", "failure", 1, 5), (MATRIX, "cancelled")],
    "failure not timed": [("Unit", "failure"), (MATRIX, "cancelled", 10, 9)],
}


def _timed_jobs(run_id, rows):
    out = []
    for name, conclusion, *times in rows:
        job = _job(run_id, conclusion=conclusion, name=name)
        for key, at in zip(("started_at", "completed_at"), times):
            if at is not None:
                job[key] = f"2026-12-28T02:{44 + at // 60}:{at % 60:02d}Z"
        out.append(job)
    return out


@ROUTES
@pytest.mark.parametrize("old_conclusion", ["cancelled", "failure"])
@pytest.mark.parametrize("shape", list(UNIT_FAILED))
def test_a_real_failure_beside_an_unexpanded_matrix_job_is_not_green(
        db, monkeypatch, route, old_conclusion, shape):
    item = _item(db, head=_sha(f"unexpanded-{route}-{old_conclusion}-{shape}"))
    _twice(monkeypatch, route, _attempt(1, conclusion=old_conclusion), _attempt(2),
           _timed_jobs(1, UNIT_FAILED[shape]), [_skipped("Unit"), _job(2, name="Lint"), _job(2)])
    [pred] = _pulled(db, item)
    assert pred["passed"] is False
    assert "Unit (failure)" in pred["detail"]


@ROUTES
@pytest.mark.parametrize("old_conclusion", ["cancelled", "failure"])
@pytest.mark.parametrize("newer", ["success", None], ids=["passed", "going"])
def test_the_incident_waits_for_the_newer_run_and_is_green_when_it_passes(
        db, monkeypatch, route, old_conclusion, newer):
    item = _item(db, head=_sha(f"incident-{route}-{old_conclusion}-{newer}"))
    status = "completed" if newer else "in_progress"
    _twice(monkeypatch, route, _attempt(1, conclusion=old_conclusion),
           _attempt(2, status=status, conclusion=newer), _timed_jobs(1, INCIDENT),
           [_skipped(n) for n in PATH_SKIPPED] + [_job(2, name=n) for n in INCIDENT_RERUN[:-1]]
           + [_job(2, status=status, conclusion=newer)])
    assert [pred["passed"] for pred in _pulled(db, item)] == ([True] if newer else [])
    if not newer:
        assert "still running" in _refusal(db, item)


# ---- a job the gate does not wait for still stopping when the gate fails (GRPH-3234) ---------
#
# Sabotage: put `max(ended)` back for `min(ended)` in `_after_the_cancel`; the slow-stop
# cases read red.

#: Cancelled at :10. The gate waits for Unit and Lint, which stopped then; Security scans is
#: not in its `needs` and took until :40 to stop, after the gate had started and failed.
SLOW_STOP = [("Unit", "cancelled", 1, 10), ("Lint", "cancelled", 1, 10),
             ("Security scans", "cancelled", 1, 40), ("CI", "failure", 12, 15)]
#: The same slow stop beside a job that really failed. None of these may read as green.
FAILED_BESIDE_SLOW_STOP = {
    "before the cancel": [("Unit", "failure", 1, 5), *SLOW_STOP[1:]],
    "running when the cancel came": [("Unit", "failure", 1, 12), *SLOW_STOP[1:]],
    "ended after the slow stop": [("Unit", "failure", 1, 45), *SLOW_STOP[1:]],
    "no start time": [("Unit", "failure", None, 5), *SLOW_STOP[1:]],
}
SLOW_STOP_RERUN = ["Unit", "Lint", "Security scans"]


@ROUTES
@pytest.mark.parametrize("old_conclusion", ["cancelled", "failure"])
@pytest.mark.parametrize("newer", ["success", None], ids=["passed", "going"])
def test_a_gate_that_failed_before_a_slow_job_stopped_waits_and_is_green_when_newer_passes(
        db, monkeypatch, route, old_conclusion, newer):
    item = _item(db, head=_sha(f"slow-stop-{route}-{old_conclusion}-{newer}"))
    status = "completed" if newer else "in_progress"
    _twice(monkeypatch, route, _attempt(1, conclusion=old_conclusion),
           _attempt(2, status=status, conclusion=newer), _timed_jobs(1, SLOW_STOP),
           [_job(2, name=n) for n in SLOW_STOP_RERUN]
           + [_job(2, status=status, conclusion=newer)])
    assert [pred["passed"] for pred in _pulled(db, item)] == ([True] if newer else [])
    if not newer:
        assert "still running" in _refusal(db, item)


@ROUTES
@pytest.mark.parametrize("old_conclusion", ["cancelled", "failure"])
@pytest.mark.parametrize("shape", list(FAILED_BESIDE_SLOW_STOP))
def test_a_real_failure_beside_a_slow_stopping_job_is_not_green(
        db, monkeypatch, route, old_conclusion, shape):
    item = _item(db, head=_sha(f"slow-stop-failed-{route}-{old_conclusion}-{shape}"))
    _twice(monkeypatch, route, _attempt(1, conclusion=old_conclusion), _attempt(2),
           _timed_jobs(1, FAILED_BESIDE_SLOW_STOP[shape]),
           [_job(2, name=n) for n in SLOW_STOP_RERUN] + [_job(2)])
    [pred] = _pulled(db, item)
    assert pred["passed"] is False
    assert "Unit (failure)" in pred["detail"]


# ---- a real failure that began after another job was cancelled (GRPH-3236) -------------------
#
# Sabotage: drop the `<= ran` test in `_replaced_runs`; the skipped and never-listed cases
# are green.

#: `lint` is stopped by its own time limit, which GitHub records as `cancelled`; `integration`
#: starts after that and really fails. By time alone it reads as the gate of a cancelled run.
FAILED_AFTER_A_CANCEL = {
    "alone": [("lint", "cancelled", 1, 10), ("integration", "failure", 12, 30)],
    "with a gate": [("lint", "cancelled", 1, 10), ("integration", "failure", 12, 30),
                    ("CI", "failure", 31, 33)],
}


@ROUTES
@pytest.mark.parametrize("old_conclusion", ["cancelled", "failure"])
@pytest.mark.parametrize("shape", list(FAILED_AFTER_A_CANCEL))
@pytest.mark.parametrize("listed", [True, False], ids=["skipped", "never listed"])
def test_a_failure_after_a_cancel_stands_when_the_newer_run_did_not_run_that_job(
        db, monkeypatch, route, old_conclusion, shape, listed):
    item = _item(db, head=_sha(f"after-cancel-{route}-{old_conclusion}-{shape}-{listed}"))
    _twice(monkeypatch, route, _attempt(1, conclusion=old_conclusion), _attempt(2),
           _timed_jobs(1, FAILED_AFTER_A_CANCEL[shape]),
           [_job(2, name="lint"), _job(2)] + ([_skipped("integration")] if listed else []))
    [pred] = _pulled(db, item)
    assert pred["passed"] is False
    assert "integration (failure)" in pred["detail"]


@ROUTES
@pytest.mark.parametrize("old_conclusion", ["cancelled", "failure"])
@pytest.mark.parametrize("shape", list(FAILED_AFTER_A_CANCEL))
@pytest.mark.parametrize("newer", ["success", None], ids=["passed", "going"])
def test_a_failure_after_a_cancel_waits_for_the_newer_run_and_is_green_when_it_ran_that_job(
        db, monkeypatch, route, old_conclusion, shape, newer):
    """While it goes on, the failed job is not listed yet: the head is pending, not red."""
    item = _item(db, head=_sha(f"after-cancel-ran-{route}-{old_conclusion}-{shape}-{newer}"))
    _twice(monkeypatch, route, _attempt(1, conclusion=old_conclusion),
           _attempt(2, status="completed" if newer else "in_progress", conclusion=newer),
           _timed_jobs(1, FAILED_AFTER_A_CANCEL[shape]),
           [_job(2, name="lint"), _job(2, name="integration"), _job(2)] if newer
           else [_job(2, name="lint", status="in_progress", conclusion=None)])
    assert [pred["passed"] for pred in _pulled(db, item)] == ([True] if newer else [])
    if not newer:
        assert "still running" in _refusal(db, item)
