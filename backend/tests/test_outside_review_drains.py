"""Outside items and the drains (GRPH-3050, GRPH-P149).

An item `request_review` filed for a pull request built somewhere else: no drain builds it,
its files hold nobody back, a push to its pull request after a send-back returns it to
review (until the third send-back, when a person releases it), and a pull request merged or
closed before a verdict closes it as not reviewed. The gbfleet half (no push, rebase, ready
or merge; no added calls) is `fleet/tests/test_outside_items.py`.
"""
from __future__ import annotations

import hashlib

import pytest

from app.models import Item
from app.services import ci_pull, code_graph
from app.services import fleet as fleet_svc
from app.services import items as items_svc
from app.services import outside_review

PR = "https://github.com/acme/widgets/pull/7"
MIG = "db/migrations/0002_a.sql"


def _sha(tag: str) -> str:
    return hashlib.sha1(tag.encode()).hexdigest()


@pytest.fixture()
def db(client, auth, monkeypatch):
    from app.db import SessionLocal

    monkeypatch.setattr(code_graph, "search_code", lambda db, q, pid, top_k=5: [])
    client.post("/api/projects", json={"name": "Alpha"}, headers=auth)
    assert client.patch("/api/projects/alpha",
                        json={"repo_url": "https://github.com/acme/widgets"},
                        headers=auth).status_code == 200
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _agent(db, name: str, number: int) -> str:
    from app.models import Agent

    db.add(Agent(id=name, project_id="alpha", number=number, active_role="worker"))
    db.commit()
    return name


def _outside(db, files=("src/a.py",), pr=PR) -> Item:
    item, _ = outside_review.request_review(
        db, project_id="alpha", pr=pr, acceptance=["it adds a"], submitted_by="requester-1",
        fetch=lambda o, r, n: list(files), head=lambda o, r, n: f"{o}/{r}")
    return item


def _bounce(db, item: Item) -> Item:
    return fleet_svc.bounce(db, item_id=item.id, agent_id="reviewer-1", reason="a is missing")


def _read(db, item: Item, head: str, outcome=None) -> str:
    db.refresh(item)
    jobs: list = []
    got = ci_pull.apply_outside_pull(db, item, head=head, outcome=outcome, defer=jobs.append)
    db.commit()
    for job in jobs:
        job()
    db.refresh(item)
    return got


def test_an_outside_item_carries_the_marker():
    assert items_svc.is_outside({"tags": [items_svc.OUTSIDE_TAG]})
    assert not items_svc.is_outside({"tags": ["prd"]})


def test_a_bounced_outside_item_is_not_returned_by_claim_next_or_claim_cluster(db):
    item = _bounce(db, _outside(db))
    assert item.status == "next" and item.bounce_pinned_to == "requester-1"
    for agent in ("builder-1", "requester-1"):
        assert items_svc.claim_next(db, agent, project_id="alpha") is None
        got = fleet_svc.claim_cluster(db, agent_id=agent, project_id="alpha")
        assert item.key not in [i["id"] for i in got.get("items") or []]
    db.refresh(item)
    assert item.status == "next" and item.claimed_by is None


def test_an_outside_item_in_review_does_not_hold_an_overlapping_item_back(db):
    outside = _outside(db, files=(MIG,))
    assert outside.status == "review"
    ready = items_svc.create_item(db, title="built here", project_id="alpha",
                                  touchpoints=[MIG], status="next",
                                  description="## Acceptance\n- it works")
    got = fleet_svc.claim_cluster(db, agent_id=_agent(db, "builder-1", 1), project_id="alpha")
    assert got["claimed"], got
    assert [i["id"] for i in got["items"]] == [ready.key]


def test_a_review_item_built_here_still_holds_the_same_file(db):
    """The contrast: the hold the outside item is spared is real for a drain's own item."""
    here = items_svc.create_item(db, title="in review here", project_id="alpha",
                                 touchpoints=[MIG], status="review")
    here.built_by = "builder-0"
    db.commit()
    items_svc.create_item(db, title="built here", project_id="alpha",
                          touchpoints=[MIG], status="next",
                          description="## Acceptance\n- it works")
    got = fleet_svc.claim_cluster(db, agent_id=_agent(db, "builder-1", 1), project_id="alpha")
    assert not got["claimed"], got


def test_a_new_head_on_a_bounced_item_s_pr_returns_it_to_review(db):
    item = _outside(db)
    assert _read(db, item, _sha("h1")) == "recorded"
    _bounce(db, item)
    db.refresh(item)
    assert item.pr["bounced_head"] == _sha("h1") and item.pr["bounces"] == 1
    assert _read(db, item, _sha("h1")) == "unchanged"
    assert item.status == "next"
    assert _read(db, item, _sha("h2")) == "returned"
    assert item.status == "review" and item.pr["head"] == _sha("h2")
    assert item.bounce_pinned_to is None
    assert any(_sha("h2") in (e.get("detail") or "") for e in item.evidence)


def test_after_a_third_bounce_a_new_head_waits_for_a_person(db):
    item = _outside(db)
    for n in range(1, 4):
        _read(db, item, _sha(f"h{n}"))
        _bounce(db, item)
        if n < 3:
            assert _read(db, item, _sha(f"h{n + 1}")) == "returned"
    db.refresh(item)
    assert item.pr["bounces"] == 3
    assert _read(db, item, _sha("h4")) == "held"
    assert item.status == "next" and item.blocker
    # Read again: still held, nothing more written.
    assert _read(db, item, _sha("h4")) == "held"
    assert item.status == "next"
    # A person releases it.
    items_svc.update_item(db, item.id, blocker="")
    assert _read(db, item, _sha("h4")) == "returned"
    assert item.status == "review" and not item.blocker


@pytest.mark.parametrize("state", ["merged", "closed"])
@pytest.mark.parametrize("bounced", [False, True])
def test_a_pr_merged_or_closed_before_a_verdict_closes_the_item_not_reviewed(db, state, bounced):
    from app.models import utcnow

    item = _outside(db)
    if bounced:
        _bounce(db, item)
    assert _read(db, item, _sha("h1"), outcome=(state, utcnow())) == "closed"
    assert item.status == "done"
    assert item.resolution["kind"] == items_svc.NOT_REVIEWED
    assert item.resolution["pr_state"] == state
    assert item.reviewed_by is None
    assert not [e for e in item.evidence or []
                if e.get("kind") == "attestation" and e.get("adapter") == "fleet.sign_off"]
    # Closed is final for the poll.
    assert _read(db, item, _sha("h2")) == "unchanged"


def test_a_new_request_for_a_reopened_pr_returns_its_item_to_review(db):
    from app.models import utcnow

    item = _outside(db)
    _read(db, item, _sha("h1"), outcome=("closed", utcnow()))
    assert item.status == "done"
    again, out = outside_review.request_review(
        db, project_id="alpha", pr=PR, acceptance=["it adds a"], submitted_by="requester-1",
        fetch=lambda o, r, n: ["src/a.py"], head=lambda o, r, n: f"{o}/{r}")
    assert again.id == item.id and out["reopened"] is True
    db.refresh(item)
    assert item.status == "review" and item.resolution is None
    assert "closed" not in (item.pr or {})


def test_the_poll_reads_bounced_outside_items_and_returns_one_on_a_new_head(db, monkeypatch):
    """`ci_pull.run_once` asks GitHub for a bounced item's pull request, which `_candidates`
    (items in review) never sees, and acts on the head it answers."""
    item = _outside(db)
    _read(db, item, _sha("h1"))
    _bounce(db, item)
    asked = []

    class _Resp:
        status_code = 200
        headers: dict = {}

        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

    def get(url, headers=None, timeout=None):
        asked.append(url)
        return _Resp({"state": "open", "merged_at": None, "head": {"sha": _sha("h2")}})

    from app.config import settings
    ci_pull.reset_state()
    monkeypatch.setattr(settings, "github_token", "test-token", raising=False)
    monkeypatch.setattr(ci_pull.httpx, "get", get)
    try:
        ci_pull.run_once(db, now=1000.0)
    finally:
        ci_pull.reset_state()
    assert "https://api.github.com/repos/acme/widgets/pulls/7" in asked
    db.expire_all()
    got = db.get(Item, item.id)
    assert got.status == "review" and got.pr["head"] == _sha("h2")


def test_an_agent_cannot_close_an_ordinary_item_as_not_reviewed(client, auth, db):
    """`not_reviewed` is written only by the outside-review poll. It is not a kind a caller
    may send: `resolve_item` refuses it, and the MCP `update_item` carries no resolution."""
    import json

    assert items_svc.NOT_REVIEWED not in items_svc.RESOLUTION_KINDS
    plain = items_svc.create_item(db, title="ordinary", project_id="alpha", status="review")
    with pytest.raises(items_svc.ResolutionRefused):
        items_svc.resolve_item(db, plain.id, kind=items_svc.NOT_REVIEWED, of="",
                               reason="trying", actor="agent-1")
    key = client.post("/api/api-keys", json={"name": "k", "project_id": "alpha"},
                      headers=auth).json()["plaintext"]
    r = client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "update_item", "arguments": {
            "id": plain.id, "status": "done",
            "resolution": {"kind": items_svc.NOT_REVIEWED, "reason": "trying"}}}},
        headers={"X-API-Key": key}).json()["result"]
    assert r.get("isError"), json.dumps(r)[:300]
    db.expire_all()
    got = db.get(Item, plain.id)
    assert got.status != "done" and not got.resolution


def test_the_poll_closes_an_item_whose_pr_merged_before_a_verdict(db, monkeypatch):
    """Through `ci_pull.run_once`: the close is committed, then the work it set off runs."""
    item = _outside(db)

    class _Resp:
        status_code = 200
        headers: dict = {}

        def json(self):
            return {"state": "closed", "merged_at": "2026-12-25T10:00:00Z",
                    "closed_at": "2026-12-25T10:00:00Z", "head": {"sha": _sha("h1")}}

    from app.config import settings
    ci_pull.reset_state()
    monkeypatch.setattr(settings, "github_token", "test-token", raising=False)
    monkeypatch.setattr(ci_pull.httpx, "get", lambda url, headers=None, timeout=None: _Resp())
    try:
        ci_pull.run_once(db, now=1000.0)
    finally:
        ci_pull.reset_state()
    db.expire_all()
    got = db.get(Item, item.id)
    assert got.status == "done" and got.resolution["kind"] == items_svc.NOT_REVIEWED
    assert got.reviewed_by is None


def test_closing_work_runs_after_the_last_pr_is_read_and_a_failing_job_undoes_nothing(
        db, monkeypatch):
    """Two outside PRs merged before a verdict. Each close sets off a job that fails and
    one that records how many PRs had been read when it ran. Both run only after the last
    read; the failure stops neither the pass nor the other job, and undoes neither close."""
    first = _outside(db)
    second = _outside(db, pr="https://github.com/acme/widgets/pull/8")
    reads: list[str] = []
    ran: list[int] = []

    class _Resp:
        status_code = 200
        headers: dict = {}

        def json(self):
            return {"state": "closed", "merged_at": "2026-12-25T10:00:00Z",
                    "closed_at": "2026-12-25T10:00:00Z", "head": {"sha": _sha("h1")}}

    def get(url, headers=None, timeout=None):
        reads.append(url)
        return _Resp()

    real = items_svc.update_item

    def update_item(db_, item_id, defer=None, **fields):
        out = real(db_, item_id, defer=defer, **fields)
        if fields.get("status") == "done" and defer is not None:
            def boom():
                raise RuntimeError("enrichment failed")
            defer(boom)
            defer(lambda: ran.append(len(reads)))
        return out

    from app.config import settings
    ci_pull.reset_state()
    monkeypatch.setattr(settings, "github_token", "test-token", raising=False)
    monkeypatch.setattr(ci_pull.httpx, "get", get)
    monkeypatch.setattr(ci_pull.items_svc, "update_item", update_item)
    try:
        ci_pull.run_once(db, now=1000.0)
    finally:
        ci_pull.reset_state()
    # The CI pass reads the PRs too; the outside pass reads each once more, last.
    assert reads[-2:] == ["https://api.github.com/repos/acme/widgets/pulls/7",
                          "https://api.github.com/repos/acme/widgets/pulls/8"]
    assert ran == [len(reads), len(reads)]
    db.expire_all()
    for it in (first, second):
        got = db.get(Item, it.id)
        assert got.status == "done" and got.resolution["kind"] == items_svc.NOT_REVIEWED
