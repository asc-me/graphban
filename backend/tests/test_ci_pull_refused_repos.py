"""A pull request GitHub refuses is asked about less often each time (GRPH-3144).

A repository the token cannot read answered the same 403 or 404 every minute, for every old
pull request on the board, and that was most of the allowance every drain shares. The clock
is the `now` a pass is given, so an hour here is sixty passes and no sleeping.
"""
from __future__ import annotations

import time
from datetime import timedelta

import pytest

from app.config import settings
from app.models import CiPullNote, utcnow
from app.services import ci_pull, items as items_svc
from tests.test_ci_pull import (_Resp, _app_responder, _body, _check, _connect_app,
                                _github, _install_github, _item, _pr_run,
                                _pull_token, _runs_body, _sha, _waiting)

HOUR = 3600
DAY = 86400


@pytest.fixture(autouse=True)
def _quiet_pull(monkeypatch):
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


def _headless(db, number=1, *, repo="gone/p74-walk", branch="", linked=timedelta(hours=2)):
    """A review item with a pull request and no recorded head."""
    item = items_svc.create_item(db, project_id="core", title=f"old {number}", status="review")
    item = items_svc.update_item(db, item.id, head_commit="", branch=branch,
                                 github_url=f"https://github.com/{repo}/pull/{number}")
    item.pr_linked_at = utcnow() - linked
    db.commit()
    db.refresh(item)
    return item


def _refusing(monkeypatch, *, pulls=403, listing=None):
    """Every pull request answers `pulls`; the runs listing answers `listing`, or 200 empty."""
    return _github(monkeypatch, lambda url, headers: (
        _Resp(pulls, {}) if "/pulls/" in url
        else _Resp(200, _runs_body()) if listing is None else _Resp(listing, {})))


def _passes(db, start, stop, step=60):
    for now in range(start, stop, step):
        ci_pull.run_once(db, now=now)


def _asked_at(db, calls, start, stop, step=60):
    """The clock of every pass in the range that made a call."""
    out = []
    for now in range(start, stop, step):
        before = len(calls)
        ci_pull.run_once(db, now=now)
        if len(calls) > before:
            out.append(now)
    return out


def _done_refusal(db, item) -> str:
    return ci_pull.refusal_clause([], db, item=item)


# ---- the allowance -------------------------------------------------------------------

@pytest.mark.parametrize("pulls, listing", [(403, None), (403, 403), (404, 404)])
def test_sixty_refused_prs_cost_at_most_120_calls_an_hour(db, monkeypatch, pulls, listing):
    """Each on its own branch, so no two share a listing: the dearest case. Sabotage: make
    `_Waits.refuse` do nothing and this counts thousands."""
    for n in range(60):
        _headless(db, n + 1, branch=f"gb/old-{n}")
    calls = _refusing(monkeypatch, pulls=pulls, listing=listing)
    _passes(db, 0, HOUR)
    assert len([c for c in calls if "/pulls/" in c["url"]]) == 60   # each was asked
    assert len(calls) <= 120


def test_sixty_refused_heads_cost_at_most_120_calls_an_hour(db, monkeypatch):
    """The same for items whose head is recorded: check-runs, then Actions, both refused."""
    for n in range(60):
        _item(db, head=_sha(f"old-{n}"), github_url=f"https://github.com/gone/x/pull/{n + 1}")
    calls = _refusing(monkeypatch, listing=403)
    monkeypatch.setattr(ci_pull.httpx, "get", _all(calls, 403))
    _passes(db, 0, HOUR)
    assert 60 <= len(calls) <= 120


def _all(calls, status):
    def get(url, headers=None, timeout=None):
        calls.append({"url": url})
        return _Resp(status, {})
    return get


def test_the_wait_doubles_up_to_once_a_day(db, monkeypatch):
    _headless(db)
    calls = _refusing(monkeypatch, pulls=404, listing=404)
    asked = _asked_at(db, calls, 0, 6 * DAY, step=600)
    waits = [b - a for a, b in zip(asked, asked[1:])]
    assert waits[:5] == [HOUR, 2 * HOUR, 4 * HOUR, 8 * HOUR, 16 * HOUR]
    assert set(waits[5:]) == {DAY}
    assert len(waits) > 6


def test_done_and_outside_prs_github_refuses_wait_too(db, monkeypatch):
    """The merge pass and the outside pass ask `GET /pulls/N` on their own schedules."""
    _waiting(db, number=11)
    outside = _headless(db, 12)
    monkeypatch.setattr(ci_pull, "_candidates", lambda db: ([], []))
    monkeypatch.setattr(ci_pull, "_outside_candidates", lambda db: [outside])
    calls = _refusing(monkeypatch, pulls=404)
    _passes(db, 0, HOUR)
    assert sorted(c["url"].rsplit("/", 1)[-1] for c in calls) == ["11", "12"]
    _passes(db, HOUR, 3 * HOUR)
    assert len(calls) == 4


def test_a_merge_wait_ends_when_the_item_names_another_pr(db, monkeypatch):
    item = _waiting(db, number=11)
    calls = _refusing(monkeypatch, pulls=404)
    _passes(db, 0, 1200)
    assert len(calls) == 1
    items_svc.update_item(db, item.id, github_url="https://github.com/asc-me/graphban/pull/13")
    ci_pull.run_once(db, now=1200)
    assert [c["url"].rsplit("/", 1)[-1] for c in calls] == ["11", "13"]


# ---- what ends the wait --------------------------------------------------------------

@pytest.mark.parametrize("change", ["head", "pr", "branch"])
def test_new_evidence_on_the_task_makes_it_due_at_once(db, monkeypatch, change):
    item = _headless(db)
    calls = _refusing(monkeypatch)
    _passes(db, 0, 600)
    before = len(calls)
    assert before == 2
    items_svc.update_item(db, item.id, **{
        "head": {"head_commit": _sha("pushed")},
        "pr": {"github_url": "https://github.com/gone/p74-walk/pull/99"},
        "branch": {"branch": "gb/new"}}[change])
    ci_pull.run_once(db, now=600)
    asked = [c["url"] for c in calls[before:]]
    assert any({"head": f"/commits/{_sha('pushed')}/", "pr": "/pulls/99",
                "branch": "branch=gb/new"}[change] in url for url in asked)


def test_new_evidence_ends_the_wait_of_a_refused_head(db, monkeypatch):
    """The head is the same and the pull request is new: the read is due, not only the key."""
    item = _item(db, head=_sha("kept"))
    calls = []
    monkeypatch.setattr(ci_pull.httpx, "get", _all(calls, 404))
    _passes(db, 0, 600)
    assert len(calls) == 1
    items_svc.update_item(db, item.id, github_url="https://github.com/asc-me/graphban/pull/7")
    ci_pull.run_once(db, now=600)
    assert len(calls) == 2


def test_a_changed_token_makes_it_due_at_once(db, monkeypatch):
    _headless(db)
    calls = _refusing(monkeypatch)
    _passes(db, 0, 600)
    before = len(calls)
    monkeypatch.setattr(settings, "github_token", "another-token", raising=False)
    ci_pull.run_once(db, now=600)
    assert len(calls) > before
    assert calls[-1]["headers"]["Authorization"] == "Bearer another-token"


def test_a_changed_installation_makes_it_due_at_once(db, monkeypatch):
    from app.models import Installation
    _headless(db)
    calls = _refusing(monkeypatch)
    _passes(db, 0, 600)
    assert len(calls) == 2
    # An installation is granted on the repository...
    _install_github(db, repo="github.com/gone/p74-walk")
    _pull_token(monkeypatch)
    ci_pull.run_once(db, now=600)
    assert len(calls) == 4
    _passes(db, 660, 1200)
    assert len(calls) == 4
    # ...and later its permissions change.
    db.get(Installation, "ins_github").permissions = ["pull_requests:read"]
    db.commit()
    ci_pull.run_once(db, now=1200)
    assert len(calls) == 6


def test_an_app_token_that_rotates_is_not_a_changed_token(db, monkeypatch):
    """A minted token lives an hour. Taking each new one as a change would ask every hour."""
    _connect_app(db, monkeypatch)
    _headless(db, repo="asc-me/graphban")
    calls = _github(monkeypatch, _app_responder(lambda url, headers: _Resp(404, {})))
    _passes(db, 0, HOUR + 60)
    before = len(calls)
    ci_pull._app_tokens.clear()
    _passes(db, HOUR + 60, 3 * HOUR)
    assert len(calls) == before


# ---- one listing a pass --------------------------------------------------------------

def test_prs_that_need_the_same_listing_fetch_it_once_a_pass(db, monkeypatch):
    for n in range(12):
        _headless(db, n + 1)
    # One of them is on the page, so a shared page still answers each PR for itself.
    sha = _sha("listed")

    def responder(url, headers):
        if "/pulls/" in url:
            return _Resp(403, {})
        if "event=pull_request" in url:
            return _Resp(200, _runs_body(_pr_run(5, sha)))
        return _Resp(200, _body(_check("test", status="in_progress", conclusion="")))

    calls = _github(monkeypatch, responder)
    ci_pull.run_once(db, now=0)
    urls = [c["url"] for c in calls]
    assert len([u for u in urls if "event=pull_request" in u]) == 1
    assert len([u for u in urls if "/pulls/" in u]) == 12
    assert len([u for u in urls if f"/commits/{sha}/check-runs" in u]) == 1
    # The next pass reads a new page: the answer is kept for a pass, not for good.
    ci_pull.run_once(db, now=60)
    assert len([c for c in calls if "event=pull_request" in c["url"]]) == 2


# ---- what is readable keeps today's interval -----------------------------------------

@pytest.mark.parametrize("pulls", [200, 403])
def test_a_readable_pr_with_ci_running_is_polled_every_interval(db, monkeypatch, pulls):
    """Beside a refused one, over either route that names its head."""
    _headless(db, 1)
    _headless(db, 2, repo="asc-me/graphban")
    sha = _sha("running")

    def responder(url, headers):
        if "/gone/" in url:
            return _Resp(404, {})
        if "/pulls/" in url:
            return _Resp(pulls, {"head": {"sha": sha}} if pulls == 200 else {})
        if "event=pull_request" in url:
            return _Resp(200, _runs_body(_pr_run(2, sha)))
        return _Resp(200, _body(_check("test", status="in_progress", conclusion="")))

    calls = _github(monkeypatch, responder)
    _passes(db, 0, 600)
    assert len([c for c in calls if "/check-runs" in c["url"]]) == 10
    assert len([c for c in calls if "/gone/" in c["url"]]) == 2


def test_a_just_linked_pr_whose_run_is_not_listed_yet_is_retried_soon(db, monkeypatch):
    """Actions: Read finds a head only once the run registers, seconds after the PR opens."""
    _headless(db, linked=timedelta(0))
    calls = _refusing(monkeypatch)
    assert _asked_at(db, calls, 0, HOUR) == [0, 60, 180, 420, 900, 1860]


def test_one_stray_404_does_not_cost_a_readable_pr_an_hour(db, monkeypatch):
    _item(db, head=_sha("blip"))
    status = {"now": 200}
    running = _body(_check("test", status="in_progress", conclusion=""))
    calls = _github(monkeypatch, lambda url, headers: _Resp(
        status["now"], running if status["now"] == 200 else {}))
    ci_pull.run_once(db, now=0)
    status["now"] = 404
    ci_pull.run_once(db, now=60)
    status["now"] = 200
    _passes(db, 120, 300)
    assert len(calls) == 5


def test_a_head_found_but_refused_does_not_keep_being_looked_up(db, monkeypatch):
    """A token with Pull requests: Read only names the head every minute and can read nothing
    at it. The lookup waits with the head, and the item says why."""
    item = _headless(db)
    sha = _sha("shown")
    calls = _github(monkeypatch, lambda url, headers: (
        _Resp(200, {"head": {"sha": sha}}) if "/pulls/" in url else _Resp(403, {})))
    asked = _asked_at(db, calls, 0, 8 * HOUR)
    assert asked == [0, HOUR, 3 * HOUR, 7 * HOUR]
    assert len(calls) == 12
    assert "Actions: Read" in _done_refusal(db, item)


# ---- the reason stays ----------------------------------------------------------------

def test_the_reason_stays_while_the_pr_waits(db, monkeypatch):
    refused = _headless(db)
    _item(db, head=_sha("fine"))

    def responder(url, headers):
        if "/gone/" in url:
            return _Resp(404, {})
        return _Resp(200, _body(_check("test", status="in_progress", conclusion="")))

    calls = _github(monkeypatch, responder)
    ci_pull.run_once(db, now=0)
    said = _done_refusal(db, refused)
    assert "GitHub answered 404" in said
    # Other pull requests are read for half an hour. The refused one is not, and still says why.
    _passes(db, 60, 1800)
    assert len([c for c in calls if "/gone/" in c["url"]]) == 2
    assert _done_refusal(db, refused) == said
    assert ci_pull.last_error() == said


@pytest.mark.parametrize("status", [401, 429])
def test_another_prs_fault_does_not_replace_the_reason_of_one_that_waits(
        db, monkeypatch, status):
    """A spent budget or a rejected token is said of every PR still to be asked. One that is
    waiting would carry that sentence for hours after it stopped being true."""
    later = {"on": False}
    refused = _headless(db, 2)

    def responder(url, headers):
        return _Resp(status if later["on"] else 404, {})

    _github(monkeypatch, responder)
    ci_pull.run_once(db, now=0)
    said = _done_refusal(db, refused)
    later["on"] = True
    first = _headless(db, 1)
    monkeypatch.setattr(ci_pull, "_candidates", _ordered(ci_pull._candidates, first.id))
    ci_pull.run_once(db, now=60)
    assert _done_refusal(db, first) != said
    assert _done_refusal(db, refused) == said


def _ordered(real, first_id):
    def candidates(db):
        known, unknown = real(db)
        return known, sorted(unknown, key=lambda row: row[0].id != first_id)
    return candidates


# ---- a rate limit is not a refusal ---------------------------------------------------

@pytest.mark.parametrize("recorded", [False, True])
def test_a_rate_limited_403_uses_the_backoff_and_not_the_refusal_wait(
        db, monkeypatch, recorded):
    if recorded:
        _item(db, head=_sha("limited"))
    else:
        _headless(db)
    limited = _Resp(403, {}, {"x-ratelimit-remaining": "0",
                              "x-ratelimit-reset": str(int(time.time()) + 300)})
    calls = _github(monkeypatch, lambda url, headers: limited)
    ci_pull.run_once(db, now=0)
    assert len(calls) == 1
    assert not ci_pull._refused
    _passes(db, 60, 300)
    assert len(calls) == 1          # the reset is still ahead
    ci_pull.run_once(db, now=360)
    assert len(calls) == 2          # and past it, asked at once, not after an hour


def test_a_rate_limit_on_the_listing_is_not_a_refusal(db, monkeypatch):
    _headless(db)
    calls = _github(monkeypatch, lambda url, headers: (
        _Resp(403, {}) if "/pulls/" in url else _Resp(403, {}, {"retry-after": "120"})))
    ci_pull.run_once(db, now=0)
    assert not ci_pull._refused
    ci_pull.run_once(db, now=180)
    assert len(calls) == 4


# ---- a refusal that ends -------------------------------------------------------------

def test_a_pr_that_becomes_readable_is_read_when_its_wait_ends(db, monkeypatch):
    item = _headless(db)
    sha = _sha("back")
    open_now = {"on": False}

    def responder(url, headers):
        if not open_now["on"]:
            return _Resp(404, {})
        if "/pulls/" in url:
            return _Resp(200, {"head": {"sha": sha}})
        return _Resp(200, _body(_check("test")))

    _github(monkeypatch, responder)
    ci_pull.run_once(db, now=0)
    open_now["on"] = True
    ci_pull.run_once(db, now=HOUR)
    db.refresh(item)
    assert items_svc.CI_PREDICATE in items_svc.attested_predicates(item.evidence, commit=sha)
    assert db.get(CiPullNote, ci_pull._pull_key("gone", "p74-walk", "1")) is None
    assert not ci_pull._refused


# ---- the waits survive a restart (GRPH-3383) -------------------------------------------

def _restart():
    """A fresh process over the same database: memory gone, stored waits kept."""
    ci_pull.forget_memory()


@pytest.fixture()
def wall(monkeypatch):
    """The wall clock, moved by the test, in step with the pass clock."""
    now = {"t": 1_000_000.0}
    monkeypatch.setattr(ci_pull, "_wall", lambda: now["t"])
    return now


def test_a_restart_asks_no_pr_whose_wait_has_not_ended(db, monkeypatch, wall):
    """Sabotage: make `_hydrate` return at once and the count after the restart is 2."""
    for n in range(2):
        _headless(db, n + 1, branch=f"gb/old-{n}")
    calls = _refusing(monkeypatch, pulls=404, listing=404)
    ci_pull.run_once(db, now=0)
    asked = len(calls)
    assert asked == 4
    _restart()
    wall["t"] += 1800
    ci_pull.run_once(db, now=5)          # a new process has its own, unrelated clock
    ci_pull.run_once(db, now=65)
    assert len(calls) == asked
    wall["t"] += 1800 + 60               # the hour is over
    _restart()
    ci_pull.run_once(db, now=130)
    assert len(calls) > asked


def test_the_doubling_continues_across_a_restart(db, monkeypatch, wall):
    _headless(db)
    calls = _refusing(monkeypatch, pulls=404, listing=404)
    ci_pull.run_once(db, now=0)
    wall["t"] += HOUR
    _restart()
    ci_pull.run_once(db, now=0)
    assert len(calls) == 4
    wall["t"] += 2 * HOUR - 60
    _restart()
    ci_pull.run_once(db, now=0)
    assert len(calls) == 4               # the second wait is two hours, not one
    wall["t"] += 60
    ci_pull.run_once(db, now=1)
    assert len(calls) == 4               # the same process, only one second on its clock
    _restart()
    ci_pull.run_once(db, now=0)
    assert len(calls) == 6


def test_new_evidence_ends_a_stored_wait_after_a_restart(db, monkeypatch, wall):
    item = _headless(db)
    calls = _refusing(monkeypatch, pulls=404, listing=404)
    ci_pull.run_once(db, now=0)
    assert len(calls) == 2
    items_svc.update_item(db, item.id, github_url="https://github.com/gone/p74-walk/pull/9")
    _restart()
    ci_pull.run_once(db, now=0)
    assert len(calls) == 4
    stored = [r.key for r in db.query(CiPullNote).all() if r.key.startswith("refusal:")]
    assert "refusal:" + ci_pull._pull_key("gone", "p74-walk", "9") in stored


def test_a_changed_token_ends_a_stored_wait_after_a_restart(db, monkeypatch, wall):
    _headless(db)
    calls = _refusing(monkeypatch, pulls=404, listing=404)
    ci_pull.run_once(db, now=0)
    monkeypatch.setattr(settings, "github_token", "another-token", raising=False)
    _restart()
    ci_pull.run_once(db, now=0)
    assert len(calls) == 4


def test_a_new_leader_honours_the_stored_waits(db, monkeypatch, wall):
    """Another process refused; this one has never run a pass and only reads the database."""
    _headless(db)
    calls = _refusing(monkeypatch, pulls=404, listing=404)
    ci_pull.run_once(db, now=0)
    assert len(calls) == 2
    _restart()                           # the leader changed
    for now in (100, 200, 300):
        ci_pull.run_once(db, now=now)
    assert len(calls) == 2


def test_nothing_that_could_be_a_token_is_stored(db, monkeypatch, wall):
    monkeypatch.setattr(settings, "github_token", "ghp_secretsecretsecret", raising=False)
    _headless(db)
    _refusing(monkeypatch, pulls=404, listing=404)
    ci_pull.run_once(db, now=0)
    rows = [r for r in db.query(CiPullNote).all() if r.key.startswith("refusal:")]
    assert rows
    for row in rows:
        assert "secretsecret" not in row.body and "ghp_" not in row.body
        assert "test-token" not in row.body


def test_a_query_on_the_pull_url_is_not_stored_with_the_wait(db, monkeypatch):
    """A recorded URL may carry `?access_token=`. `_lookup_head` used to put that raw URL in
    the sentence `_store` writes, so the wait held something that could be used as a token."""
    item = _headless(db)
    item.github_url = "https://github.com/gone/p74-walk/pull/1?access_token=demo_value_only"
    db.commit()
    calls = _refusing(monkeypatch, pulls=404, listing=None)
    ci_pull.run_once(db, now=0)
    assert len(calls) == 2
    rows = [r for r in db.query(CiPullNote).all() if r.key.startswith("refusal:")]
    assert rows
    for row in rows:
        assert "demo_value_only" not in row.body
        assert "access_token" not in row.body
        assert "?" not in row.body


@pytest.mark.parametrize("pulls, listing", [(404, 410), (410, 410), (404, 451), (451, 451)])
def test_a_deleted_repository_is_asked_less_often_each_time(db, monkeypatch, pulls, listing):
    """A deleted or blocked repository that answers 410 or 451. Before those statuses counted
    as a refusal, the PR and its runs listing were asked on every poll gap and the wait never
    grew — one possible cause of the p74-walk short waits. Sabotage: take 410 and 451 out of
    `REFUSED_STATUSES`."""
    _headless(db)
    calls = _refusing(monkeypatch, pulls=pulls, listing=listing)
    asked = _asked_at(db, calls, 0, 6 * DAY, step=600)
    waits = [b - a for a, b in zip(asked, asked[1:])]
    assert waits[:5] == [HOUR, 2 * HOUR, 4 * HOUR, 8 * HOUR, 16 * HOUR]
    assert set(waits[5:]) == {DAY}
