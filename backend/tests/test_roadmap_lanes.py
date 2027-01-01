"""The roadmap builds itself from PRD state (GRPH-P119, GRPH-2345).

`GET /roadmap?view=lanes` places every PRD of the project in exactly one of Now, Next, Later,
Shipped, with the rule that placed it, evaluated on read. One test per lane rule.

Sabotage: drop the `close_record` check in `roadmap._place` and the Shipped test fails;
count only `in_progress`/`review` as started and the all-done card leaves Now; drop the
`scope_kind == "prd"` filter in `list_lanes` and the line-drain test fails; drop the
settle checks in `_drain_live` and the settled-run tests fail; drop the Next sort and the
decomposed-first test fails.

Card flags (GRPH-2346): drop the `blocked` flag, the `follow_up_of` flag or the
`waiting_on` flag in `roadmap._flags` and its test below fails; drop the item, person or
decision naming in `_waits_on` and the Blocked test fails; drop the `dep.prd_id == prd.id`
skip and the same-PRD dependency test fails.

Delivery before the first record (GRPH-3715): replace
`if rel is None and releases_svc.predates_records(...)` in `roadmap._delivery` with
`if False:` and `test_a_card_never_calls_a_pre_record_merge_unreleased` plus
`test_a_card_still_calls_a_post_release_merge_unreleased` fail.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.db import SessionLocal
from app.models import Agent, Enrolment, Item, Link, Prd, Run, utcnow

PROJ = "core"  # seeded and opted into public sharing (token below)
TOKEN = "demo-core-roadmap"
OLD = timedelta(days=2)


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


_n = [9000]
_agent_n = [9000]  # agents number apart: two seats in one test must not share (project, number)


def _prd(db, *, status="draft", closed=False, items=(), project=PROJ) -> str:
    _n[0] += 1
    pid = f"CORE-P{_n[0]}"
    db.add(Prd(id=pid, project_id=project, number=_n[0], title=f"PRD {_n[0]}", status=status,
               close_record={"closed_at": "2026-12-01"} if closed else None))
    for k, st in enumerate(items):
        num = _n[0] * 10 + k
        db.add(Item(id=f"CORE-{num}", project_id=project, number=num, title=f"t{k}",
                    status=st, prd_id=pid))
    db.commit()
    return pid


def _run(db, *, scope_kind="prd", scope_id=None, closed_outcome=None, seat=None,
         project=PROJ) -> str:
    """A run. `seat`: None (no seat — open, nothing to settle it by), "present" (a seat agent
    inside presence), "gone" (every seat agent offline), "idle" (a seat, no agent, old)."""
    rid = f"run_{_n[0]}_{scope_kind}_{seat}_{closed_outcome}"
    started = utcnow() - (OLD if seat in ("gone", "idle") else timedelta(0))
    run = Run(id=rid, project_id=project, name="wave", scope_kind=scope_kind,
              scope_id=scope_id, started_at=started)
    if closed_outcome:
        run.closed_at, run.outcome = utcnow(), closed_outcome
    db.add(run)
    db.flush()
    if seat:
        eid = f"enr_{rid}"
        db.add(Enrolment(id=eid, project_id=project, code_hash=eid, role="worker",
                         run_id=rid, created_at=started,
                         expires_at=utcnow() + timedelta(days=1)))
        db.flush()
        if seat in ("present", "gone"):
            _agent_n[0] += 1
            db.add(Agent(id=f"ag_{rid}", project_id=project, number=_agent_n[0], enrolment_id=eid,
                         state="working",
                         last_seen_at=utcnow() - (OLD if seat == "gone" else timedelta(0))))
    db.commit()
    return rid


def _lanes(client, auth, route="project"):
    if route == "project":
        r = client.get(f"/api/roadmap?project_id={PROJ}&view=lanes", headers=auth)
    elif route == "public":
        r = client.get(f"/api/public/roadmap?token={TOKEN}&view=lanes")
    assert r.status_code == 200, r.text
    return r.json()


def _card(body, pid) -> dict:
    hits = [c for lane in body["lanes"] for c in lane["prds"] if c["id"] == pid]
    assert len(hits) == 1, f"{pid} is in {len(hits)} lanes, not exactly one"
    return hits[0]


def test_every_prd_is_in_exactly_one_lane_in_lane_order(client, auth, db):
    ids = [_prd(db), _prd(db, status="approved"), _prd(db, items=["in_progress"]),
           _prd(db, closed=True)]
    body = _lanes(client, auth)
    assert [lane["key"] for lane in body["lanes"]] == ["now", "next", "later", "shipped"]
    assert [lane["name"] for lane in body["lanes"]] == ["Now", "Next", "Later", "Shipped"]
    every = [c["id"] for lane in body["lanes"] for c in lane["prds"]]
    assert len(every) == len(set(every))
    project_prds = set(db.scalars(Prd.__table__.select().with_only_columns(Prd.id)
                                  .where(Prd.project_id == PROJ)))
    assert set(every) == project_prds
    for pid in ids:
        assert _card(body, pid)["rule"]


def test_closed_is_shipped(client, auth, db):
    pid = _prd(db, status="approved", closed=True, items=["done", "in_progress"])
    card = _card(_lanes(client, auth), pid)
    assert (card["lane"], card["rule"]) == ("shipped", "closed")
    assert card["note"] is None


@pytest.mark.parametrize("status", ["in_progress", "review", "done"])
def test_a_started_item_puts_an_unclosed_prd_in_now(client, auth, db, status):
    pid = _prd(db, status="draft", items=["backlog", status])
    card = _card(_lanes(client, auth), pid)
    assert (card["lane"], card["rule"]) == ("now", "item started")
    assert card["note"] is None  # not every item is done


def test_every_item_done_reads_ready_to_close_in_now(client, auth, db):
    pid = _prd(db, status="approved", items=["done", "done"])
    card = _card(_lanes(client, auth), pid)
    assert card["lane"] == "now"
    assert card["note"] == "all tasks done, ready to close"
    assert (card["done"], card["total"]) == (2, 2)


@pytest.mark.parametrize("seat", [None, "present"])
def test_an_open_run_scoped_to_the_prd_puts_it_in_now(client, auth, db, seat):
    pid = _prd(db, status="approved", items=["next"])
    _run(db, scope_id=pid, seat=seat)
    card = _card(_lanes(client, auth), pid)
    assert (card["lane"], card["rule"], card["drain_live"]) == ("now", "drain live", True)


@pytest.mark.parametrize("outcome", ["drained", "stalled", "idle", "exited"])
def test_a_settled_run_does_not_hold_now(client, auth, db, outcome):
    pid = _prd(db, status="approved", items=["next"])
    _run(db, scope_id=pid, closed_outcome=outcome, seat="present")
    card = _card(_lanes(client, auth), pid)
    assert (card["lane"], card["drain_live"]) == ("next", False)


@pytest.mark.parametrize("seat", ["gone", "idle"])
def test_an_open_run_that_has_settled_on_read_does_not_hold_now(client, auth, db, seat):
    """Every seat agent out of presence, or past the idle window: what the Runs report
    reads as over. The PRD falls back to its items with no manual step."""
    pid = _prd(db, status="approved", items=["next"])
    _run(db, scope_id=pid, seat=seat)
    card = _card(_lanes(client, auth), pid)
    assert (card["lane"], card["drain_live"]) == ("next", False)
    assert db.get(Run, f"run_{_n[0]}_prd_{seat}_None").closed_at is None, \
        "a read must not write — the public route is a GET"


def test_a_line_drain_alone_does_not_put_a_prd_in_now(client, auth, db):
    pid = _prd(db, status="approved", items=["next"])
    _run(db, scope_kind="line", scope_id=pid, seat="present")  # even naming the same id
    _run(db, scope_kind=None, scope_id=None, seat="present")  # unscoped project drain
    card = _card(_lanes(client, auth), pid)
    assert (card["lane"], card["drain_live"]) == ("next", False)


def test_approved_nothing_started_is_next_decomposed_first(client, auth, db):
    bare = _prd(db, status="approved")
    decomposed = _prd(db, status="approved", items=["backlog", "next", "blocked"])
    body = _lanes(client, auth)
    assert (_card(body, bare)["lane"], _card(body, bare)["rule"]) == \
        ("next", "approved, not decomposed")
    assert (_card(body, decomposed)["lane"], _card(body, decomposed)["rule"]) == \
        ("next", "approved, decomposed, nothing started")
    order = [c["id"] for c in body["lanes"][1]["prds"]]
    assert order.index(decomposed) < order.index(bare)
    rules = [c["rule"] for c in body["lanes"][1]["prds"]]
    assert rules == sorted(rules, key=lambda r: r != "approved, decomposed, nothing started")


@pytest.mark.parametrize("status", ["draft", "review"])
def test_draft_or_under_grill_is_later(client, auth, db, status):
    pid = _prd(db, status=status, items=["backlog"])
    card = _card(_lanes(client, auth), pid)
    assert (card["lane"], card["rule"]) == ("later", "draft or under grill")


def test_the_public_and_embed_route_reads_the_same_lanes(client, auth, db):
    _prd(db, status="approved", items=["review"])
    _prd(db, closed=True)
    assert _lanes(client, auth, "public") == _lanes(client, auth, "project")


def test_the_hosted_route_reads_the_same_lanes(client, auth, db, monkeypatch):
    from tests.test_prd43 import _setup_host_routing

    monkeypatch.setattr("app.config.settings.hosted_mode", True)
    _setup_host_routing(client, auth)
    pid = _prd(db, status="approved", items=["in_progress"], project="proj_host_test")
    r = client.get("/mobile/roadmap?view=lanes", headers={"host": "acme.graphban.dev"})
    assert r.status_code == 200, r.text
    assert _card(r.json(), pid)["lane"] == "now"


def test_an_unknown_view_is_refused_and_the_default_is_unchanged(client, auth):
    assert client.get(f"/api/roadmap?project_id={PROJ}&view=gantt",
                      headers=auth).status_code == 422
    assert isinstance(client.get(f"/api/roadmap?project_id={PROJ}", headers=auth).json(), list)


# ---- Card flags (GRPH-2346) ---------------------------------------------------------------


def _item(db, pid, k) -> Item:
    return db.get(Item, f"CORE-{int(pid.split('P')[-1]) * 10 + k}")


def _dep(db, a: Item, b: Item) -> None:
    db.add(Link(project_id=PROJ, a=a.id, b=b.id, type="dependency"))
    db.commit()


def _flag(card, kind):
    hits = [f for f in card["flags"] if f["kind"] == kind]
    return hits[0] if hits else None


@pytest.mark.parametrize("items,reason", [
    ([], "approved, not decomposed"),
    (["backlog"] * 6, "approved, 6 tasks, none started"),
    (["done", "in_progress", "next"], "approved, 3 tasks, 1 done, 1 in flight"),
    (["done"], "approved, 1 task, all done"),
])
def test_the_card_carries_its_state_reason(client, auth, db, items, reason):
    pid = _prd(db, status="approved", items=items)
    card = _card(_lanes(client, auth), pid)
    assert card["reason"] == reason
    assert card["flags"] == []


def test_a_closed_card_reads_closed(client, auth, db):
    pid = _prd(db, status="approved", closed=True, items=["done", "next"])
    assert _card(_lanes(client, auth), pid)["reason"] == "closed, 2 tasks, 1 done"


def test_a_blocked_item_flags_the_card_naming_what_it_waits_on(client, auth, db):
    pid = _prd(db, status="approved", items=["blocked", "blocked", "blocked", "blocked", "next"])
    other = _prd(db, status="approved", items=["next"])
    on_item, on_person, on_decision, on_note, free = (_item(db, pid, k) for k in range(5))
    dep = _item(db, other, 0)
    _dep(db, on_item, dep)
    on_person.blocker = "needs a human to rotate the key"
    on_decision.tags = ["wait:decision"]
    on_decision.decision = {"question": "Postgres or SQLite?", "options": []}
    on_note.blocker = "upstream is flaky"
    db.commit()

    card = _card(_lanes(client, auth), pid)
    flag = _flag(card, "blocked")
    assert flag is not None
    by_id = {row["id"]: row["waits_on"] for row in flag["items"]}
    assert set(by_id) == {on_item.id, on_person.id, on_decision.id, on_note.id}
    assert free.id not in by_id
    assert by_id[on_item.id] == [{"kind": "item", "id": dep.id, "key": dep.key,
                                  "title": dep.title}]
    assert by_id[on_person.id] == [{"kind": "person",
                                    "label": "needs a human to rotate the key"}]
    assert by_id[on_decision.id] == [{"kind": "decision", "label": "Postgres or SQLite?"}]
    assert by_id[on_note.id] == [{"kind": "note", "label": "upstream is flaky"}]


def test_no_blocked_item_no_blocked_flag(client, auth, db):
    pid = _prd(db, status="approved", items=["next", "in_progress"])
    assert _flag(_card(_lanes(client, auth), pid), "blocked") is None


def test_a_promoted_or_superseding_prd_is_a_follow_up_of_its_parent(client, auth, db):
    parent = _prd(db, status="approved", closed=True, items=["done"])
    child = _prd(db, status="draft")
    db.get(Prd, child).supersedes_prd_id = parent
    db.commit()
    body = _lanes(client, auth)
    flag = _flag(_card(body, child), "follow_up_of")
    p = db.get(Prd, parent)
    assert flag == {"kind": "follow_up_of",
                    "parent": {"id": parent, "key": p.key, "title": p.title}}
    assert _flag(_card(body, parent), "follow_up_of") is None


def test_a_cross_prd_dependency_is_waiting_on_that_prd(client, auth, db):
    upstream = _prd(db, status="approved", items=["in_progress", "done"])
    downstream = _prd(db, status="approved", items=["next", "next"])
    waiter, also = _item(db, downstream, 0), _item(db, downstream, 1)
    open_dep, done_dep = _item(db, upstream, 0), _item(db, upstream, 1)
    _dep(db, waiter, open_dep)
    _dep(db, also, done_dep)  # a finished dependency waits on nothing
    body = _lanes(client, auth)
    up = db.get(Prd, upstream)
    assert _flag(_card(body, downstream), "waiting_on") == {
        "kind": "waiting_on",
        "prds": [{"id": upstream, "key": up.key, "title": up.title, "items": [open_dep.key]}],
    }
    assert _flag(_card(body, upstream), "waiting_on") is None


def test_a_dependency_inside_the_same_prd_is_not_waiting_on(client, auth, db):
    pid = _prd(db, status="approved", items=["next", "in_progress"])
    _dep(db, _item(db, pid, 0), _item(db, pid, 1))
    assert _flag(_card(_lanes(client, auth), pid), "waiting_on") is None


def test_flags_read_the_same_on_the_public_route(client, auth, db):
    up = _prd(db, status="approved", items=["in_progress"])
    down = _prd(db, status="approved", items=["blocked"])
    _dep(db, _item(db, down, 0), _item(db, up, 0))
    assert _lanes(client, auth, "public") == _lanes(client, auth, "project")


# ---- Delivery: released counts and merged pull requests (GRPH-3492) -----------------------

SHA_A, SHA_B = "a" * 40, "b" * 40
PR_URL = "https://github.com/acme/app/pull/77"


def _merged(db, pid, num, sha, kind="feature", url=PR_URL, severity="", when=None):
    """A done item whose pull request GitHub says merged, with the merge commit it named."""
    from datetime import datetime, timezone

    from app.services import flow_stages

    at = when or datetime(2026, 12, 1, tzinfo=timezone.utc)
    note = flow_stages.forge_note("77", flow_stages.FORGE_MERGED, at, sha)
    db.add(Item(id=f"CORE-{num}", project_id=PROJ, number=num, title=f"merged {num}",
                status="done", prd_id=pid, kind=kind, github_url=url, severity=severity,
                evidence=[{"kind": "note", "detail": note, "url": url}]))
    db.commit()


def _release(db, version, commits, project=PROJ):
    from app.services import releases

    releases.record_release(db, project, version=version, tag=f"v{version}", commit=commits[0],
                            published_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
                            commits=commits)
    db.commit()


def test_no_recorded_release_shows_prs_and_no_release_count(client, auth, db):
    from app.models import Release

    db.query(Release).filter(Release.project_id == PROJ).delete()
    db.commit()
    pid = _prd(db, items=["backlog"])
    _merged(db, pid, _n[0] * 10 + 5, SHA_A)
    d = _card(_lanes(client, auth), pid)["delivery"]
    assert d["has_releases"] is False and d["released"] is None and d["latest_release"] is None
    assert [p["state"] for p in d["pull_requests"]] == ["merged"]


def test_released_counts_follow_recorded_releases(client, auth, db):
    pid = _prd(db, items=["backlog"])
    base = _n[0] * 10
    _merged(db, pid, base + 5, SHA_A, kind="fix")
    _merged(db, pid, base + 6, SHA_B)
    before = _card(_lanes(client, auth), pid)["delivery"]
    assert before["released"] is None  # nothing recorded yet for this project
    _release(db, "2026.12.1", [SHA_A])
    d = _card(_lanes(client, auth), pid)["delivery"]
    assert (d["tasks"], d["done"], d["released"], d["latest_release"]) == (3, 2, 1, "2026.12.1")
    by = {p["title"].split()[-1]: p for p in d["pull_requests"]}
    assert by[str(base + 5)]["release"] == "2026.12.1"
    assert by[str(base + 5)]["type"] == "fix"
    assert by[str(base + 6)]["state"] == "unreleased"
    assert by[str(base + 5)]["number"] == "77"


def _clear_releases(db):
    from app.models import Release

    db.query(Release).filter(Release.project_id == PROJ).delete()
    db.commit()


def test_a_card_never_calls_a_pre_record_merge_unreleased(client, auth, db):
    """A merge older than the first recorded release is `unknown` on the card, not unreleased."""
    _clear_releases(db)
    pid = _prd(db, items=["backlog"])
    num = _n[0] * 10 + 5
    _merged(db, pid, num, SHA_B, when=datetime(2026, 10, 1, tzinfo=timezone.utc))
    _release(db, "2026.12.1", [SHA_A])  # published 2026-11-01; SHA_B is in no range
    d = _card(_lanes(client, auth), pid)["delivery"]
    [pr] = [p for p in d["pull_requests"] if p["title"] == f"merged {num}"]
    assert pr["state"] == "unknown"
    assert pr["state"] != "unreleased"


def test_a_card_still_calls_a_post_release_merge_unreleased(client, auth, db):
    """A merge after the newest recorded release stays `unreleased` on the card.

    The same card also holds a pre-record merge, so skipping the `_delivery` predates
    check (`if False:`) fails this test: that older merge would read `unreleased`."""
    _clear_releases(db)
    pid = _prd(db, items=["backlog"])
    old, new = _n[0] * 10 + 5, _n[0] * 10 + 6
    _merged(db, pid, old, SHA_A, when=datetime(2026, 10, 1, tzinfo=timezone.utc))
    _merged(db, pid, new, SHA_B, when=datetime(2026, 12, 15, tzinfo=timezone.utc))
    _release(db, "2026.12.1", ["c" * 40])  # published 2026-11-01; neither sha is in range
    d = _card(_lanes(client, auth), pid)["delivery"]
    by = {p["title"]: p for p in d["pull_requests"]}
    assert by[f"merged {new}"]["state"] == "unreleased"
    assert by[f"merged {old}"]["state"] == "unknown"


def test_public_reply_has_no_pr_link_or_number_when_visibility_unknown(client, auth, db):
    pid = _prd(db, items=["backlog"])
    num = _n[0] * 10 + 5
    _merged(db, pid, num, SHA_A)
    owner = _card(_lanes(client, auth), pid)["delivery"]["pull_requests"][0]
    assert owner["url"] == PR_URL
    r = client.get(f"/api/public/roadmap?token={TOKEN}&view=lanes")
    assert PR_URL not in r.text and "/pull/" not in r.text
    assert owner["title"] not in r.text and owner["task"] not in r.text
    pub = _card(r.json(), pid)["delivery"]
    assert pub["pull_requests"] == []
    assert pub["tasks"] >= 1 and pub["done"] >= 1


def test_public_reply_shows_pr_links_only_when_repo_known_public(client, auth, db, monkeypatch):
    _set_repo(db, [True], monkeypatch)
    pid = _prd(db, items=["backlog"])
    _merged(db, pid, _n[0] * 10 + 5, SHA_A)
    r = client.get(f"/api/public/roadmap?token={TOKEN}&view=lanes")
    assert _card(r.json(), pid)["delivery"]["pull_requests"][0]["url"] == PR_URL


def test_public_known_public_omits_unreleased_security_until_released(client, auth, db, monkeypatch):
    _set_repo(db, [True], monkeypatch)
    pid = _prd(db, items=["backlog"])
    base = _n[0] * 10
    _merged(db, pid, base + 5, SHA_A, kind="fix", severity="security")
    _merged(db, pid, base + 6, SHA_B, kind="fix", severity="security")
    signed = _card(_lanes(client, auth), pid)["delivery"]["pull_requests"]
    by_title = {p["title"]: p for p in signed}
    held, waiting = by_title[f"merged {base + 5}"], by_title[f"merged {base + 6}"]
    r = client.get(f"/api/public/roadmap?token={TOKEN}&view=lanes")
    assert held["title"] not in r.text and held["task"] not in r.text
    assert waiting["title"] not in r.text and waiting["task"] not in r.text
    assert _card(r.json(), pid)["delivery"]["pull_requests"] == []
    _release(db, "2026.12.3", [SHA_A])
    r = client.get(f"/api/public/roadmap?token={TOKEN}&view=lanes")
    pub = _card(r.json(), pid)["delivery"]["pull_requests"]
    assert [p["task"] for p in pub] == [held["task"]]
    assert pub[0]["state"] == "released"
    assert waiting["title"] not in r.text and waiting["task"] not in r.text
    signed = _card(_lanes(client, auth), pid)["delivery"]["pull_requests"]
    assert {p["task"] for p in signed} == {held["task"], waiting["task"]}


def test_shipped_depends_only_on_closing(client, auth, db):
    pid = _prd(db, items=["backlog"])
    _merged(db, pid, _n[0] * 10 + 5, SHA_A)
    _release(db, "2026.12.2", [SHA_A])
    assert _card(_lanes(client, auth), pid)["lane"] != "shipped"


# --- GRPH-3716: repository visibility recorded from GitHub's answer ---------------------------

def _set_repo(db, answer_box, monkeypatch, *, repo="github.com/acme/app", refresh=True):
    from app.models import Project
    from app.services import projects as projects_svc
    from app.services import repo_visibility

    p = db.get(Project, PROJ)
    if repo:
        projects_svc.set_repos(p, [repo])
    else:
        projects_svc.set_repos(p, [])
    p.repo_visibility = {}
    p.repo_public, p.repo_public_checked_at = None, None
    db.commit()
    monkeypatch.setattr("app.services.repo_visibility._fetch",
                        lambda url: answer_box[0] if not isinstance(answer_box[0], dict)
                        else answer_box[0].get(url))
    if refresh and repo:
        repo_visibility.refresh(db, db.get(Project, PROJ))


def _public_prs(client, db, num, url=PR_URL):
    pid = _prd(db, items=["backlog"])
    _merged(db, pid, num, SHA_A, url=url)
    r = client.get(f"/api/public/roadmap?token={TOKEN}&view=lanes")
    return _card(r.json(), pid)["delivery"]["pull_requests"], r


def test_public_repository_lists_merged_prs_with_links(client, auth, db, monkeypatch):
    _set_repo(db, [True], monkeypatch)
    prs, _r = _public_prs(client, db, _n[0] * 10 + 5)
    assert prs and prs[0]["url"] == PR_URL


@pytest.mark.parametrize("answer", [False, None])
def test_private_unchecked_or_failed_repository_sends_no_prs(client, auth, db, monkeypatch, answer):
    _set_repo(db, [answer], monkeypatch)  # False = private, None = the check failed
    prs, r = _public_prs(client, db, _n[0] * 10 + 5)
    assert prs == []
    assert "merged" not in r.text or PR_URL not in r.text


def test_never_checked_repository_sends_no_prs(client, auth, db, monkeypatch):
    from app.models import Project

    _set_repo(db, [True], monkeypatch, refresh=False)  # repository exists, never checked
    p = db.get(Project, PROJ)
    assert p.repo_url == "github.com/acme/app"
    assert p.repo_public_checked_at is None
    assert (p.repo_visibility or {}) == {}
    prs, _r = _public_prs(client, db, _n[0] * 10 + 5)
    assert prs == []
    db.refresh(p)
    assert p.repo_public_checked_at is None  # the public GET did not write


def test_repository_turning_private_stops_links_after_next_check(client, auth, db, monkeypatch):
    from app.models import Project
    from app.services import repo_visibility

    box = [True]
    _set_repo(db, box, monkeypatch)
    prs, _r = _public_prs(client, db, _n[0] * 10 + 5)
    assert prs != []
    box[0] = False
    # Inside the recheck window the recorded answer stands. The public GET does not re-ask.
    prs, _r = _public_prs(client, db, _n[0] * 10 + 5)
    assert prs != []
    p = db.get(Project, PROJ)
    stale = utcnow() - repo_visibility.RECHECK_AFTER - timedelta(minutes=1)
    vis = dict(p.repo_visibility or {})
    vis["github.com/acme/app"] = {"public": True, "checked_at": stale.isoformat()}
    p.repo_visibility = vis
    p.repo_public_checked_at = stale
    db.commit()
    prs, _r = _public_prs(client, db, _n[0] * 10 + 5)
    assert prs == []  # stale is unknown
    repo_visibility.refresh(db, db.get(Project, PROJ))
    prs, _r = _public_prs(client, db, _n[0] * 10 + 5)
    assert prs == []
    assert db.get(Project, PROJ).repo_public is False


def test_changing_repository_clears_the_recorded_answer(client, auth, db, monkeypatch):
    from app.models import Project
    from app.services import projects as projects_svc

    _set_repo(db, [True], monkeypatch)
    prs, _r = _public_prs(client, db, _n[0] * 10 + 5)
    assert prs != []
    p = db.get(Project, PROJ)
    projects_svc.set_repos(p, ["github.com/acme/secret"])
    db.commit()
    p = db.get(Project, PROJ)
    assert p.repo_public is None and p.repo_public_checked_at is None
    assert "github.com/acme/app" not in (p.repo_visibility or {})
    prs, r = _public_prs(client, db, _n[0] * 10 + 5)
    assert prs == []
    assert PR_URL not in r.text


def test_public_pr_from_a_private_second_repository_sends_nothing(client, auth, db, monkeypatch):
    from app.models import Project
    from app.services import projects as projects_svc
    from app.services import repo_visibility

    p = db.get(Project, PROJ)
    projects_svc.set_repos(p, ["github.com/other/public", "github.com/acme/app"])
    p.repo_visibility = {}
    db.commit()
    answers = {"github.com/other/public": True, "github.com/acme/app": False}
    monkeypatch.setattr("app.services.repo_visibility._fetch", lambda url: answers.get(url))
    repo_visibility.refresh(db, db.get(Project, PROJ))
    pid = _prd(db, items=["backlog"])
    num = _n[0] * 10 + 5
    _merged(db, pid, num, SHA_A, url=PR_URL)
    r = client.get(f"/api/public/roadmap?token={TOKEN}&view=lanes")
    pub = _card(r.json(), pid)["delivery"]["pull_requests"]
    assert pub == []
    assert PR_URL not in r.text
    assert f"merged {num}" not in r.text


def test_public_pr_with_no_url_sends_nothing(client, auth, db, monkeypatch):
    _set_repo(db, [True], monkeypatch)
    pid = _prd(db, items=["backlog"])
    num = _n[0] * 10 + 5
    _merged(db, pid, num, SHA_A, url="")
    r = client.get(f"/api/public/roadmap?token={TOKEN}&view=lanes")
    assert _card(r.json(), pid)["delivery"]["pull_requests"] == []
    assert f"merged {num}" not in r.text


def _gh_response(status, body=None):
    import httpx

    req = httpx.Request("GET", "https://api.github.com/repos/acme/app")
    return httpx.Response(status, json=body if body is not None else {}, request=req)


def test_fetch_covers_github_answers(monkeypatch):
    import httpx
    from app.services import repo_visibility

    monkeypatch.setattr(httpx, "get", lambda *a, **k: _gh_response(200, {"private": False}))
    assert repo_visibility._fetch("github.com/acme/app") is True
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _gh_response(200, {"private": True}))
    assert repo_visibility._fetch("github.com/acme/app") is False
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _gh_response(404))
    assert repo_visibility._fetch("github.com/acme/app") is False
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _gh_response(403))
    assert repo_visibility._fetch("github.com/acme/app") is None

    def _timeout(*a, **k):
        raise httpx.TimeoutException("slow")

    monkeypatch.setattr(httpx, "get", _timeout)
    assert repo_visibility._fetch("github.com/acme/app") is None
    called = []
    monkeypatch.setattr(httpx, "get", lambda *a, **k: called.append(1) or _gh_response(200, {"private": False}))
    assert repo_visibility._fetch("gitlab.com/acme/app") is None
    assert called == []


def test_refresh_asks_again_before_the_recorded_answer_expires(client, auth, db, monkeypatch):
    from app.models import Project
    from app.services import repo_visibility

    _set_repo(db, [True], monkeypatch)
    pid = _prd(db, items=["backlog"])
    num = _n[0] * 10 + 5
    _merged(db, pid, num, SHA_A, url=PR_URL)
    r = client.get(f"/api/public/roadmap?token={TOKEN}&view=lanes")
    assert _card(r.json(), pid)["delivery"]["pull_requests"][0]["url"] == PR_URL

    p = db.get(Project, PROJ)
    aged = utcnow() - repo_visibility.REFRESH_AFTER - timedelta(minutes=1)
    vis = dict(p.repo_visibility or {})
    vis["github.com/acme/app"] = {"public": True, "checked_at": aged.isoformat()}
    p.repo_visibility = vis
    p.repo_public_checked_at = aged
    db.commit()

    r = client.get(f"/api/public/roadmap?token={TOKEN}&view=lanes")
    assert _card(r.json(), pid)["delivery"]["pull_requests"][0]["url"] == PR_URL
    assert repo_visibility.recorded_public(db.get(Project, PROJ), "github.com/acme/app")
    assert repo_visibility.refresh_due(db) >= 1
    p = db.get(Project, PROJ)
    checked = p.repo_visibility["github.com/acme/app"]["checked_at"]
    assert repo_visibility._parse_checked(checked) > aged
    r = client.get(f"/api/public/roadmap?token={TOKEN}&view=lanes")
    assert _card(r.json(), pid)["delivery"]["pull_requests"][0]["url"] == PR_URL


def test_security_task_stays_off_public_list_until_released_when_repo_public(client, auth, db, monkeypatch):
    _set_repo(db, [True], monkeypatch)
    pid = _prd(db, items=["backlog"])
    _merged(db, pid, _n[0] * 10 + 5, SHA_A, kind="fix", severity="security")
    r = client.get(f"/api/public/roadmap?token={TOKEN}&view=lanes")
    assert _card(r.json(), pid)["delivery"]["pull_requests"] == []
    _release(db, "2026.12.4", [SHA_A])
    r = client.get(f"/api/public/roadmap?token={TOKEN}&view=lanes")
    assert len(_card(r.json(), pid)["delivery"]["pull_requests"]) == 1
