"""GRPH-975 — a supervisor credential records the base without `update_item`.

The unit tests that post the cut-from note themselves, with a wave-grade key, stay in
`test_fleet_base_commit_gate`. They pass while every real wave logs `base not recorded`,
because the supervisor client refuses `update_item`. The test at the bottom drives the
real `gbfleet` client — its real `ALLOWED_TOOLS` and `ALLOWED_PATHS` — against this app.

GRPH-1121: the wave-grade key is not the key a wave runs on. `gban setup` mints a
project-scoped key with no `fleet_wave` and no stored roles (the ceiling resolves to
planner and worker). Requiring `fleet_wave` refused that caller, so the base and the
lease keep-alive never landed. The credential gate now admits that shape. `_wave_cut_item`
still decides the item: a setup key matches only because the agent that minted the seat
authenticated with this key, and only inside the key's project.

Sabotage (a): put the receipt back on `client.call("update_item", ...)` inside
`_record_cut_from`. The real client raises `NotPermitted`, the note is absent, and
`test_the_real_supervisor_client_records_the_base_and_sign_off_compares` fails.

Sabotage (b): `return True` at the top of `fleet._wave_cut_item`. The route then accepts
an item the wave did not cut, and `test_a_wave_that_did_not_cut_the_item_is_refused` fails.
Dropping only the project comparison fails
`test_the_same_wave_label_in_another_project_is_not_this_wave` and
`test_a_setup_key_from_another_project_cannot_plant_a_base`, and leaves (b)'s test green.

Sabotage (c): restore the `fleet_wave`-required gate (`return False` when the tag is
empty) and `test_a_setup_key_records_the_base_and_the_lease_and_sign_off_compares` fails.
Drop the minted-by requirement (any seat in the project counts) and
`test_a_setup_key_that_did_not_mint_the_seat_is_refused` fails.
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "fleet" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from gbfleet.client import ALLOWED_TOOLS, Graphban  # noqa: E402
from gbfleet.heartbeat import keep  # noqa: E402
from gbfleet.supervisor import Wave, _record_cut_from  # noqa: E402

from app.models import Agent, ApiKey, Item  # noqa: E402
from app.services import drains as drains_svc  # noqa: E402
from app.services import fleet as fleet_svc  # noqa: E402
from app.services.items import (  # noqa: E402
    COMMITTED_MARKER, CUT_FROM_MARKER, DEFAULT_LEASE_SECONDS, _aware, claimable,
    cut_from_commits,
)

BASE = "7ea90ebebe2b88d263dcae8ca77f84b69cb00300"
HEAD = "aaf6132e1d4c77b2c9a1e5f0b3d8a7c6e5f4d3c2"


def _rpc(client, key, tool, args=None):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": tool, "arguments": args or {}}},
        headers={"X-API-Key": key},
    ).json()["result"]


def _ok(client, key, tool, args=None):
    res = _rpc(client, key, tool, args)
    assert not res.get("isError"), res
    return res["structuredContent"]


class _Bridge(httpx.BaseTransport):
    """Forward the supervisor's httpx client onto the TestClient that owns the app.

    A second ASGI transport would skip the lifespan that built this database. The
    request is already outside a route, so calling back into the test client is the
    app the rest of the file is talking to.
    """

    def __init__(self, app, paths: list[str]):
        self._app = app
        self._paths = paths

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self._paths.append(request.url.path)
        headers = {
            k: v for k, v in request.headers.items()
            if k.lower() not in {"host", "content-length"}
        }
        sent = self._app.request(
            request.method, request.url.path, content=request.content, headers=headers,
        )
        return httpx.Response(
            sent.status_code, content=sent.content,
            headers={"content-type": sent.headers.get("content-type", "application/json")},
        )


class _FlakyBridge(_Bridge):
    """Answer a gateway error to the first `fail` lease posts, then forward to the app.

    GRPH-2685: the box answered 502 for minutes while a child built. The lease extension
    has to retry that and land, not let the lease lapse under a live process.
    """

    def __init__(self, app, paths, *, fail: int = 1, status: int = 502):
        super().__init__(app, paths)
        self._fail = fail
        self._status = status
        self.seen = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/fleet/observations":
            self.seen += 1
            if self.seen <= self._fail:
                return httpx.Response(self._status, text="Bad Gateway")
        return super().handle_request(request)


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _project(client, auth):
    proj = client.post("/api/projects", json={"name": "Observations"}, headers=auth).json()["id"]
    hand = client.post("/api/api-keys", json={"name": "hand", "project_id": proj},
                       headers=auth).json()["plaintext"]
    minted = client.post("/api/fleet/keys",
                         json={"project_id": proj, "role": "planner", "wave": "wave-1"},
                         headers=auth)
    assert minted.status_code == 201, minted.text
    return proj, hand, minted.json()["plaintext"]


def _setup_key(client, auth, proj) -> tuple[str, str]:
    """The POST `gban setup` actually makes (`cli/src/gban/setup.py` `mint`).

    Stored `roles` stay empty. `eligible_roles` resolves that to every role, which is
    planner and worker — the ceiling the item names. Writing `["planner", "worker"]`
    onto the row, or borrowing the wave-grade planner key, would leave this test green
    while the credential a wave runs on still got 403. That is the miss GRPH-1121 is.
    """
    minted = client.post(
        "/api/api-keys",
        json={"name": f"{proj} delegation", "project_id": proj,
              "expires_in_days": None, "tool_tiers": ["fleet", "prd"],
              "origin": "gban_setup"},
        headers=auth,
    )
    assert minted.status_code == 201, minted.text
    body = minted.json()
    assert body["project_id"] == proj
    assert body["fleet_wave"] is None
    assert body["expires_at"] is None
    assert body["tool_tiers"] == ["fleet", "prd"]
    return body["plaintext"], body["id"]


def _assert_setup_shape(db, key_id: str) -> None:
    row = db.get(ApiKey, key_id)
    assert row is not None
    assert row.roles in (None, [])
    assert not (row.fleet_wave or "").strip()
    assert row.project_id
    ceiling = fleet_svc.eligible_roles(row)
    assert "planner" in ceiling and "worker" in ceiling


def _item(client, hand, *, title="a slice"):
    worker = _ok(client, hand, "register_agent",
                 {"label": title, "branch": "gb/obs", "capabilities": {"instance": title}})
    made = _ok(client, hand, "create_item",
               {"title": title, "status": "next", "effort": 1})
    return worker, made["id"]


def _bind(db, proj, item, *, wave, minted_by=None):
    seat, _code = fleet_svc.issue_enrolment(
        db, project_id=proj, role="worker", wave=wave, minted_by=minted_by, item_id=item,
    )
    return seat


def _post(client, key, **body):
    return client.post("/api/fleet/observations", json=body, headers={"X-API-Key": key})


def _notes(client, hand, item):
    got = _ok(client, hand, "get_item_details", {"id": item})
    return [e for e in got["evidence"] if e.get("kind") == "note"]


# ---- who may post, and about which item -------------------------------------------------------


def test_a_worker_fleet_key_and_a_hand_minted_key_are_refused(client, auth, db):
    """A worker-only key and an unscoped key are 403 at the credential gate.

    A project-scoped hand key is the shape `gban setup` mints, so the credential gate
    admits it (GRPH-1121). Posting about an item it did not cut is 404, the same answer
    as a missing item. Widening the credential gate must not become a write: there is
    no seat this key minted, and the note is absent.
    """
    proj, hand, _planner = _project(client, auth)
    worker_key = client.post(
        "/api/fleet/keys", json={"project_id": proj, "role": "worker", "wave": "wave-1"},
        headers=auth).json()["plaintext"]
    unscoped = client.post(
        "/api/api-keys",
        json={"name": "global", "tool_tiers": ["fleet", "prd"]},
        headers=auth).json()
    assert unscoped["project_id"] is None
    assert unscoped["fleet_wave"] is None
    body = {"item_id": "GRPH-1", "kind": "cut_from", "branch": "gb/x", "base": BASE}
    assert _post(client, worker_key, **body).status_code == 403
    assert _post(client, unscoped["plaintext"], **body).status_code == 403
    # The hand key passes the credential gate and then fails the item gate.
    missed = _post(client, hand, **body)
    assert missed.status_code == 404, missed.text
    assert "no such item" in missed.text


def test_a_wave_that_did_not_cut_the_item_is_refused(client, auth, db):
    """404, the same answer as a missing item. A 403 would confirm the id exists.

    Sabotage (b): `return True` at the top of `_wave_cut_item` and this is 200 with a note.
    """
    _proj, hand, planner = _project(client, auth)
    _worker, item = _item(client, hand)
    refused = _post(client, planner, item_id=item, kind="cut_from", branch="gb/obs", base=BASE)
    assert refused.status_code == 404, refused.text
    assert _notes(client, hand, item) == []
    missing = _post(client, planner, item_id="NO-SUCH", kind="cut_from",
                    branch="gb/obs", base=BASE)
    assert missing.status_code == 404


def test_the_same_wave_label_in_another_project_is_not_this_wave(client, auth, db):
    """`next_wave` restarts at `wave-1` in every project. `can_write` is the user's
    membership, so one operator owning both projects is not a scope check.

    Project A's planner key (`fleet_wave` `wave-1`) posting `cut_from` about an item
    in project B that has a `wave-1` seat must be 404. Drop the project comparison in
    `_wave_cut_item` and this is 200 with a note, which plants the base
    `commit_is_not_the_base` trusts on an item this wave did not cut.
    """
    _proj_a, _hand_a, planner_a = _project(client, auth)
    proj_b = client.post("/api/projects", json={"name": "Elsewhere"}, headers=auth).json()["id"]
    hand_b = client.post("/api/api-keys", json={"name": "hand-b", "project_id": proj_b},
                         headers=auth).json()["plaintext"]
    _worker, item = _item(client, hand_b, title="foreign")
    _bind(db, proj_b, item, wave="wave-1")
    refused = _post(client, planner_a, item_id=item, kind="cut_from", branch="gb/obs", base=BASE)
    assert refused.status_code == 404, refused.text
    assert _notes(client, hand_b, item) == []


def test_a_seat_from_another_key_or_another_wave_does_not_count(client, auth, db):
    """Matching only `item_id` would let any fleet key write any bound item."""
    proj, hand, planner = _project(client, auth)
    _worker, item = _item(client, hand)
    other = _ok(client, hand, "register_agent", {"label": "other", "branch": "gb/obs"})
    _bind(db, proj, item, wave="not-this-wave", minted_by=other["agent_id"])
    refused = _post(client, planner, item_id=item, kind="cut_from", branch="gb/obs", base=BASE)
    assert refused.status_code == 404, refused.text
    assert _notes(client, hand, item) == []


def test_a_matching_wave_records_without_a_minter_and_a_revoked_seat_still_counts(
        client, auth, db):
    """A human-issued seat has no `minted_by`. Its wave string is the match. Revoking the
    seat afterwards must not make a late receipt 404 — the base is why the route exists."""
    proj, hand, planner = _project(client, auth)
    _worker, item = _item(client, hand, title="human-seat")
    seat = _bind(db, proj, item, wave="wave-1")
    seat.revoked = True
    db.commit()
    got = _post(client, planner, item_id=item, kind="cut_from", branch="gb/obs", base=BASE)
    assert got.status_code == 200, got.text
    assert got.json()["recorded"] is True
    assert any(CUT_FROM_MARKER + BASE in n["detail"] for n in _notes(client, hand, item))


def test_a_sibling_is_covered_by_who_consumed_the_seat(client, auth, db):
    """The seat is bound to one item. The child then claims its cluster-mates, and the PR
    receipt names those. `consumed_by` is the claimer; the wave string still need not
    equal `fleet_wave`."""
    proj, hand, planner = _project(client, auth)
    worker, bound = _item(client, hand, title="bound")
    sibling = _ok(client, hand, "create_item",
                  {"title": "sibling", "status": "next", "effort": 1})["id"]
    supervisor = _ok(client, planner, "register_agent", {"label": "sup", "branch": "gb/obs"})
    seat = _bind(db, proj, bound, wave="wave", minted_by=supervisor["agent_id"])
    seat.consumed_by = worker["agent_id"]
    db.commit()
    row = db.get(Item, sibling)
    assert row is not None
    row.claimed_by = worker["agent_id"]
    db.commit()
    got = _post(client, planner, item_id=sibling, kind="withheld", branch="gb/sib",
                reason="changed file(s) outside every declared touchpoint: web/src/App.tsx")
    assert got.status_code == 200, got.text
    detail = _notes(client, hand, sibling)[0]["detail"]
    assert detail == ("pushed `gb/sib`; not proposed as a PR — changed file(s) outside "
                      "every declared touchpoint: web/src/App.tsx")


def test_an_unpushed_branch_is_said_without_claiming_a_push(client, auth, db):
    """GRPH-1891: the drain could not publish a local-only review branch. `withheld`
    renders "pushed `{branch}`", which this note must not say."""
    proj, hand, planner = _project(client, auth)
    _worker, item = _item(client, hand, title="unpushed")
    _bind(db, proj, item, wave="wave-1")

    empty = _post(client, planner, item_id=item, kind="unpushed", branch="gb/x", reason=" ")
    assert empty.status_code == 422, empty.text
    got = _post(client, planner, item_id=item, kind="unpushed", branch="gb/x",
                reason="push refused: denied")
    assert got.status_code == 200, got.text
    [note] = _notes(client, hand, item)
    assert note["detail"] == ("gbfleet: `gb/x` was never pushed and the push failed; "
                              "not proposed as a PR — push refused: denied")
    assert "pushed `" not in note["detail"]


def test_a_moved_branch_re_points_the_item_and_says_why(client, auth, db):
    """GRPH-2479: the remote refused the item's branch because the name carries another
    item's commits, and the supervisor pushed the tip under a free name. `item.branch` is
    what the PR, the reviewer and the CI attestation read, so it has to follow.

    Sabotage: drop `item.branch = cleaned` from `record_observation`. The note still lands
    and the branch assertions fail — the item goes on naming the other item's ref.
    """
    proj, hand, planner = _project(client, auth)
    worker, item = _item(client, hand, title="moved")
    _bind(db, proj, item, wave="wave-1")
    _ok(client, hand, "update_item", {"id": item, "status": "in_progress",
                                      "agent_id": worker["agent_id"]})
    db.expire_all()
    row = db.get(Item, item)
    row.branch = "gb/wave-216"
    db.commit()
    new = f"gb/wave-216--{item}--moved"
    why = ("gb/wave-216 on origin carries another item's commits (the push was refused "
           f"as non-fast-forward); pushed as {new}")

    empty = _post(client, planner, item_id=item, kind="moved", branch=new, reason=" ")
    assert empty.status_code == 422, empty.text
    nameless = _post(client, planner, item_id=item, kind="moved", branch=" ", reason=why)
    assert nameless.status_code == 422, nameless.text
    assert _ok(client, hand, "get_item_details", {"id": item})["branch"] == "gb/wave-216"

    got = _post(client, planner, item_id=item, kind="moved", branch=new, commit=HEAD,
                reason=why)

    assert got.status_code == 200, got.text
    details = _ok(client, hand, "get_item_details", {"id": item})
    assert details["branch"] == new
    assert details["status"] == "in_progress", "a move is not a send-back"
    [note] = [n for n in _notes(client, hand, item)
              if n["detail"].startswith(fleet_svc.BRANCH_MOVED_MARKER)]
    assert note["detail"] == (f"{fleet_svc.BRANCH_MOVED_MARKER}`{new}` — {why}; "
                              f"gbfleet: head is {HEAD}")
    # The new tip is a head the item is known by, so a reviewer may sign off at it.
    from app.services.items import recorded_heads
    assert HEAD in recorded_heads(details["evidence"])
    # And the search CI's `items_on_branch` runs no longer finds it under the old name.
    full = _ok(client, hand, "search_items", {"status": "in_progress", "fields": "full"})
    assert [r["branch"] for r in full["results"] if r["id"] == item] == [new]


def test_changed_symbols_are_unioned_and_an_empty_reason_writes_nothing(client, auth, db):
    """GRPH-2609: a push records the symbols the diff changed. The declared file stays.

    An empty reason is refused before the write, so a failed read that posted blank lines
    cannot look like a shrink. Sabotage: drop the `union_touchpoints` call in
    `record_observation` and the symbol is absent from the item.
    """
    from app.services import keys as keys_svc

    proj, hand, planner = _project(client, auth)
    _worker, item = _item(client, hand, title="symbols")
    _bind(db, proj, item, wave="wave-1")
    stored = keys_svc.resolve_item(db, item)
    row = db.get(Item, stored)
    row.touchpoints = ["pkg/a.py", "pkg/b.py"]
    db.commit()

    empty = _post(client, planner, item_id=item, kind="changed_symbols", branch="gb/o",
                  reason="  \n")
    assert empty.status_code == 422, empty.text
    db.expire_all()
    assert db.get(Item, stored).touchpoints == ["pkg/a.py", "pkg/b.py"]
    assert _notes(client, hand, item) == []

    got = _post(client, planner, item_id=item, kind="changed_symbols", branch="gb/o",
                reason="pkg/a.py::foo\npkg/a.py::foo\npkg/c.py::bar\n")
    assert got.status_code == 200, got.text
    db.expire_all()
    assert db.get(Item, stored).touchpoints == [
        "pkg/a.py", "pkg/b.py", "pkg/a.py::foo", "pkg/c.py::bar"]
    [note] = _notes(client, hand, item)
    assert note["detail"] == "gbfleet: `gb/o` changed pkg/a.py::foo, pkg/c.py::bar"


def test_the_three_build_outcomes_are_told_apart_on_the_item(client, auth, db):
    """GRPH-1021: committed, stranded and nothing-built each leave a distinct note on the
    item, led by `BUILD_OUTCOME_MARKER` and the outcome word. An outcome outside the three
    is refused, so a typo cannot land as a note nobody can read."""
    proj, hand, planner = _project(client, auth)
    marker = fleet_svc.BUILD_OUTCOME_MARKER
    words = {}
    for outcome in fleet_svc.BUILD_OUTCOMES:
        _worker, item = _item(client, hand, title=f"outcome {outcome}")
        _bind(db, proj, item, wave="wave-1")
        got = _post(client, planner, item_id=item, kind="build_outcome", branch="gb/o",
                    outcome=outcome, commit=None if outcome == "nothing" else HEAD)
        assert got.status_code == 200, got.text
        [note] = _notes(client, hand, item)
        assert note["detail"].startswith(f"{marker}{outcome} — "), note
        words[outcome] = note["detail"]
    assert len(set(words.values())) == 3
    assert "not proposed as a PR" in words["stranded"]
    assert HEAD[:12] in words["committed"]

    _worker, item = _item(client, hand, title="outcome bad")
    _bind(db, proj, item, wave="wave-1")
    bad = _post(client, planner, item_id=item, kind="build_outcome", branch="gb/o",
                outcome="merged")
    assert bad.status_code == 422, bad.text
    assert _notes(client, hand, item) == []


def test_the_server_composes_each_receipt_and_refuses_a_kind_it_does_not_record_yet(
        client, auth, db):
    """The caller sends facts. The bytes on the item are the ones the readers already know.

    `pushed_head` is named so it 422s instead of being stored or dropped. `lease` is
    accepted now (GRPH-1116) and is tested below — a refusal that still names it would
    mean the keep-alive never landed.
    """
    proj, hand, planner = _project(client, auth)
    _worker, item = _item(client, hand, title="compose")
    _bind(db, proj, item, wave="wave-1")

    later = _post(client, planner, item_id=item, kind="pushed_head", branch="gb/obs")
    assert later.status_code == 422, later.text
    assert "pushed_head" in later.text
    assert "lease" not in later.text
    assert "not accepted yet" in later.text
    assert _notes(client, hand, item) == []

    bad = _post(client, planner, item_id=item, kind="cut_from", branch="gb/obs", base="abc")
    assert bad.status_code == 422, bad.text

    cut = _post(client, planner, item_id=item, kind="cut_from", branch="gb/obs", base=BASE)
    assert cut.status_code == 200, cut.text
    salvage = _post(client, planner, item_id=item, kind="salvage", branch="gb/obs",
                    commit=HEAD, reason="original ref holds the landed fix")
    assert salvage.status_code == 200, salvage.text
    opened = _post(client, planner, item_id=item, kind="pr_opened", branch="gb/obs",
                   url="https://github.com/o/r/pull/42")
    assert opened.status_code == 200, opened.text
    bad_url = _post(client, planner, item_id=item, kind="pr_opened", branch="gb/obs",
                    url="github.com/o/r/pull/42")
    assert bad_url.status_code == 422, bad_url.text

    got = _ok(client, hand, "get_item_details", {"id": item})
    details = [e.get("detail") for e in got["evidence"]]
    assert (f"{CUT_FROM_MARKER}{BASE} (`gb/obs`) — the base, which carries none of "
            "this item's work") in details
    assert (f"salvaged onto `gb/obs` `{HEAD[:12]}` "
            "(original ref holds the landed fix); not proposed as a PR") in details
    urls = [e for e in got["evidence"] if e.get("kind") == "url"]
    assert urls == [{"kind": "url", "detail": "draft PR opened by gbfleet for gb/obs",
                     "url": "https://github.com/o/r/pull/42"}]
    db.expire_all()
    assert db.get(Item, item).pr_linked_at is not None


# ---- the supervisor half, through the real client ---------------------------------------------


def test_the_real_supervisor_client_records_the_base_and_sign_off_compares(client, auth, db):
    """THE criterion. `ALLOWED_TOOLS` is the supervisor's set. The post is the observations
    route. `sign_off` then reports `commit_is_not_the_base` with `compared: true`.

    The seat's wave is `wave` and the key's `fleet_wave` is `wave-1` — the production
    pair. The seat was minted by an agent on this key, which is the match that holds
    when those two strings differ. The child has not consumed the seat yet: cut-from
    runs before the child starts, so the bound `item_id` is what counts.

    Sabotage (a): send this through `update_item` again. The real client raises
    `NotPermitted` before any HTTP, `wave.failures` names it, and compared stays false.
    """
    proj, hand, planner = _project(client, auth)
    worker, item = _item(client, hand, title="real-client")
    claimed = _ok(client, hand, "claim_next", {"agent_id": worker["agent_id"]})
    assert claimed["item"]["id"] == item
    supervisor = _ok(client, planner, "register_agent", {"label": "sup", "branch": "gb/obs"})
    _bind(db, proj, item, wave="wave", minted_by=supervisor["agent_id"])

    paths: list[str] = []
    gb = Graphban(base_url="http://testserver", api_key=planner, transport=_Bridge(client, paths))
    assert gb.allowed == ALLOWED_TOOLS
    assert "update_item" not in gb.allowed
    wave = Wave()
    _record_cut_from(wave, gb, item, "gb/obs", BASE)

    assert wave.failures == [], wave.failures
    assert paths == ["/api/fleet/observations"]
    notes = _notes(client, hand, item)
    assert notes[0]["detail"] == (
        f"{CUT_FROM_MARKER}{BASE} (`gb/obs`) — the base, which carries none of this item's work"
    )
    assert all(e.get("kind") != "attestation" for e in notes)

    _ok(client, hand, "update_item",
        {"id": item, "status": "review", "agent_id": worker["agent_id"]})
    reviewer = _ok(client, hand, "register_agent",
                   {"label": "reviewer", "branch": "gb/obs",
                    "capabilities": {"instance": "reviewer"}})
    out = _ok(client, hand, "sign_off",
              {"id": item, "agent_id": reviewer["agent_id"], "commit": HEAD})
    assert out["status"] == "done"
    got = _ok(client, hand, "get_item_details", {"id": item})
    signed = [e for e in got["evidence"]
              if e.get("kind") == "attestation" and e.get("adapter") == "fleet.sign_off"]
    pred = {p["name"]: p for p in signed[-1]["predicates"]}["commit_is_not_the_base"]
    assert pred["compared"] is True
    assert pred["passed"] is True


# ---- lease keep-alive (GRPH-1116) -------------------------------------------------------------


def _row(db, item) -> Item:
    db.expire_all()
    return db.get(Item, item)


def _hold(client, auth, db, *, title="lease"):
    """A bound item this wave cut, claimed by the worker the seat is for."""
    proj, hand, planner = _project(client, auth)
    worker, item = _item(client, hand, title=title)
    _bind(db, proj, item, wave="wave-1")
    claimed = _ok(client, hand, "claim_next", {"agent_id": worker["agent_id"]})
    assert claimed["item"]["id"] == item
    return proj, hand, planner, worker, item


def _age(db, item, agent_id) -> None:
    """Push both clocks past the point where the roster releases the hold."""
    row = _row(db, item)
    agent = db.get(Agent, agent_id)
    assert agent is not None and row is not None
    past = datetime.now(timezone.utc) - timedelta(
        seconds=fleet_svc.presence_ttl_seconds() + 60)
    agent.last_seen_at = past
    row.claimed_at = datetime.now(timezone.utc) - timedelta(
        seconds=DEFAULT_LEASE_SECONDS + 60)
    db.commit()


def test_a_lease_is_refused_to_the_same_callers_as_every_other_observation(client, auth, db):
    """The keep-alive is not a second door. A worker key is 403. A project-scoped hand
    key — the setup shape — is admitted and then 404, because it cut nothing. A wave
    that did not cut the item, and another project's `wave-1`, are the same 404
    `cut_from` already gets. Kind `lease` has to take that path or the allowlist was
    widened by a synonym."""
    proj, hand, planner = _project(client, auth)
    worker_key = client.post(
        "/api/fleet/keys", json={"project_id": proj, "role": "worker", "wave": "wave-1"},
        headers=auth).json()["plaintext"]
    body = {"item_id": "GRPH-1", "kind": "lease", "branch": "gb/obs", "agent_id": "GRPH-A1"}
    assert _post(client, worker_key, **body).status_code == 403
    missed = _post(client, hand, **body)
    assert missed.status_code == 404, missed.text

    _worker, item = _item(client, hand, title="uncut")
    missing = _post(client, planner, item_id=item, kind="lease", branch="gb/obs",
                    agent_id=_worker["agent_id"])
    assert missing.status_code == 404, missing.text

    proj_b = client.post("/api/projects", json={"name": "Elsewhere"}, headers=auth).json()["id"]
    hand_b = client.post("/api/api-keys", json={"name": "hand-b", "project_id": proj_b},
                         headers=auth).json()["plaintext"]
    foreign_worker, foreign = _item(client, hand_b, title="foreign-lease")
    _bind(db, proj_b, foreign, wave="wave-1")
    _ok(client, hand_b, "claim_next", {"agent_id": foreign_worker["agent_id"]})
    crossed = _post(client, planner, item_id=foreign, kind="lease", branch="gb/obs",
                    agent_id=foreign_worker["agent_id"])
    assert crossed.status_code == 404, crossed.text


def test_a_lease_names_the_agent_and_the_branch(client, auth, db):
    _proj, hand, planner, worker, item = _hold(client, auth, db, title="needs-who")
    no_agent = _post(client, planner, item_id=item, kind="lease", branch="gb/obs")
    assert no_agent.status_code == 422, no_agent.text
    assert "agent" in no_agent.text
    no_branch = _post(client, planner, item_id=item, kind="lease", branch="",
                      agent_id=worker["agent_id"])
    assert no_branch.status_code == 422, no_branch.text
    assert _notes(client, hand, item) == []


def test_a_live_process_keeps_both_clocks_and_stopping_the_posts_lets_the_lease_lapse(
        client, auth, db):
    """The suite is one command longer than the presence TTL. While the posts arrive,
    `requeue_offline_items` — what `fleet_status` runs before it returns the roster —
    does not release the holder, and `claimable` stays false. With no further post, both
    clocks age out and the release happens. That second half is the process having exited:
    the supervisor posts nothing once `poll()` is not None."""
    proj, _hand, planner, worker, item = _hold(client, auth, db, title="clocks")
    who = worker["agent_id"]
    _age(db, item, who)
    assert claimable(_row(db, item)) is True

    got = _post(client, planner, item_id=item, kind="lease", branch="gb/obs", agent_id=who)
    assert got.status_code == 200, got.text
    assert got.json() == {"item_id": item, "kind": "lease", "recorded": True, "extended": True}

    row = _row(db, item)
    assert row.claimed_by == who
    assert claimable(row) is False
    agent = db.get(Agent, who)
    assert fleet_svc.presence_state(agent) != "offline"
    assert fleet_svc.requeue_offline_items(db, project_id=proj) == []
    assert _row(db, item).claimed_by == who

    _age(db, item, who)
    assert claimable(_row(db, item)) is True
    released = fleet_svc.requeue_offline_items(db, project_id=proj)
    assert item in released
    lapsed = _row(db, item)
    assert lapsed.claimed_by is None
    assert lapsed.status == "next"


def test_a_502_on_the_lease_is_retried_and_the_live_claim_survives(client, auth, db, monkeypatch):
    """GRPH-2685 — the cause, end to end. The gateway answers 502 to the first lease post;
    the retry lands the extension, `claimed_at` moves forward, and the offline sweep does
    not release the claim. Without the retry the extension is lost, the lease lapses and
    the item is released while the child builds — the release this item exists to prevent.

    Sabotage: call `client.post_observation` directly in `keep` (drop `_post_lease`). The
    first post 502s, `wave.failures` names it, `claimed_at` stays aged, and the sweep
    releases the item.
    """
    from gbfleet import heartbeat as hb
    monkeypatch.setattr(hb, "_lease_backoff", lambda seconds: None)

    proj, hand, planner, worker, item = _hold(client, auth, db, title="gateway-502")
    who = worker["agent_id"]
    _age(db, item, who)
    aged = _row(db, item).claimed_at
    assert claimable(_row(db, item)) is True

    paths: list[str] = []
    bridge = _FlakyBridge(client, paths, fail=1, status=502)
    gb = Graphban(base_url="http://testserver", api_key=planner, transport=bridge)
    wave = Wave()
    child = SimpleNamespace(
        running=True, agent_id=who, held_items=[item], branch="gb/obs",
        lease_kept_at=0.0, worktree=None,
    )
    keep(wave, [child], gb, now=1_000.0)

    assert wave.failures == [], wave.failures
    assert bridge.seen == 2  # the 502, then the retry that lands
    row = _row(db, item)
    assert row.claimed_by == who
    assert _aware(row.claimed_at) > _aware(aged)  # claimed_at moved forward
    assert claimable(row) is False

    # Presence lapses but the delivered extension keeps the lease inside its window:
    # the GRPH-2675 grace holds the live claim rather than releasing it.
    agent = db.get(Agent, who)
    agent.last_seen_at = datetime.now(timezone.utc) - timedelta(
        seconds=fleet_svc.presence_ttl_seconds() + 60)
    db.commit()
    assert fleet_svc.requeue_offline_items(db, project_id=proj) == []
    assert _row(db, item).claimed_by == who

    # A lease that really has lapsed is still released (GRPH-2675 preserved).
    _age(db, item, who)
    released = fleet_svc.requeue_offline_items(db, project_id=proj)
    assert item in released
    assert _row(db, item).claimed_by is None


def test_a_lease_does_not_extend_a_hold_that_has_moved(client, auth, db):
    """`extended: false` is the answer, not a 404 and not a re-claim. Refreshing the
    new holder's clocks would keep a replaced agent alive."""
    _proj, _hand, planner, worker, item = _hold(client, auth, db, title="moved")
    row = _row(db, item)
    row.claimed_by = "GRPH-AOTHER"
    db.commit()
    before = _row(db, item).claimed_at

    got = _post(client, planner, item_id=item, kind="lease", branch="gb/obs",
                agent_id=worker["agent_id"])
    assert got.status_code == 200, got.text
    assert got.json()["extended"] is False
    again = _row(db, item)
    assert again.claimed_by == "GRPH-AOTHER"
    assert again.claimed_at == before
    assert _notes(client, _hand, item) == []


def test_a_lease_does_not_extend_an_item_that_is_no_longer_in_progress(client, auth, db):
    _proj, hand, planner, worker, item = _hold(client, auth, db, title="handed")
    _ok(client, hand, "update_item",
        {"id": item, "status": "review", "agent_id": worker["agent_id"]})
    before = _row(db, item).claimed_at
    got = _post(client, planner, item_id=item, kind="lease", branch="gb/obs",
                agent_id=worker["agent_id"])
    assert got.status_code == 200, got.text
    assert got.json()["extended"] is False
    assert _row(db, item).claimed_at == before


def test_a_keep_alive_is_not_a_write_and_a_real_write_stays_one(client, auth, db):
    """GRPH-434, through this route. The beat must not make `updated_at` strictly after
    `claimed_at` — that is what a heartbeat-shaped UPDATE does if `onupdate` is left to
    stamp the column, and it would keep `built_by` for an agent that never touched the
    item. A touchpoints write from before the beat has to stay strictly after, or the
    beat erases the evidence that work happened."""
    _proj, hand, planner, worker, item = _hold(client, auth, db, title="clock-order")
    who = worker["agent_id"]
    bare = _post(client, planner, item_id=item, kind="lease", branch="gb/obs", agent_id=who)
    assert bare.json()["extended"] is True
    row = _row(db, item)
    assert _aware(row.updated_at) <= _aware(row.claimed_at)
    _ok(client, hand, "release_item", {"id": item, "agent_id": who})
    assert _row(db, item).built_by is None

    _ok(client, hand, "claim_next", {"agent_id": who})
    _ok(client, hand, "update_item",
        {"id": item, "touchpoints": ["backend/app/services/fleet.py"], "agent_id": who})
    wrote = _post(client, planner, item_id=item, kind="lease", branch="gb/obs", agent_id=who)
    assert wrote.json()["extended"] is True
    kept = _row(db, item)
    assert _aware(kept.updated_at) > _aware(kept.claimed_at)
    _ok(client, hand, "release_item", {"id": item, "agent_id": who})
    assert _row(db, item).built_by == who


def test_a_commit_on_the_branch_keeps_the_author_a_planner_cannot_inherit(client, auth, db):
    """The child committed and then went quiet. `updated_at` still says it wrote nothing —
    the note is the only signal — so deleting `committed_by` from `release_item` clears
    `built_by` and the planner's move to review becomes the author.

    Sabotage: drop `and not committed_by(...)` from the clear in `release_item`. This
    fails on `built_by == who` after the release.
    """
    _proj, hand, planner, worker, item = _hold(client, auth, db, title="committed")
    who = worker["agent_id"]
    first = _post(client, planner, item_id=item, kind="lease", branch="gb/obs",
                  agent_id=who, commit=HEAD)
    assert first.status_code == 200, first.text
    again = _post(client, planner, item_id=item, kind="lease", branch="gb/obs",
                  agent_id=who, commit=HEAD)
    assert again.json()["extended"] is True
    committed = [n for n in _notes(client, hand, item) if COMMITTED_MARKER in n["detail"]]
    assert [n["detail"] for n in committed] == [
        f"{COMMITTED_MARKER}{HEAD} on `gb/obs` by {who}",
    ]
    row = _row(db, item)
    assert _aware(row.updated_at) <= _aware(row.claimed_at), (
        "the note moved the authorship clock, so dropping committed_by would still pass")

    _ok(client, hand, "release_item", {"id": item, "agent_id": who})
    assert _row(db, item).built_by == who

    planner_agent = _ok(client, planner, "register_agent",
                        {"label": "planner", "branch": "gb/plan"})
    _ok(client, planner, "update_item",
        {"id": item, "status": "review", "agent_id": planner_agent["agent_id"]})
    finished = _row(db, item)
    assert finished.status == "review"
    assert finished.built_by == who


def test_the_cut_from_base_is_not_a_commit_and_a_keep_alive_adds_no_note(client, auth, db):
    """HEAD == the recorded base is the tree before this item. Counting it would keep
    `built_by` for a child that never wrote. A beat with no commit, repeated, adds nothing."""
    _proj, hand, planner, worker, item = _hold(client, auth, db, title="base-sha")
    who = worker["agent_id"]
    cut = _post(client, planner, item_id=item, kind="cut_from", branch="gb/obs", base=BASE)
    assert cut.status_code == 200, cut.text
    # `cut_from` itself appends evidence, which moves `updated_at`. Pin the clock back
    # to the claim so this test is about the sha, not about that earlier write. A core
    # UPDATE names the column, so `onupdate` cannot stamp it a moment later.
    from sqlalchemy import update as sql_update
    pinned = _row(db, item)
    db.execute(sql_update(Item).where(Item.id == pinned.id).values(
        updated_at=pinned.claimed_at))
    db.commit()
    for _ in range(2):
        beat = _post(client, planner, item_id=item, kind="lease", branch="gb/obs",
                     agent_id=who, commit=BASE)
        assert beat.json()["extended"] is True
    details = [n["detail"] for n in _notes(client, hand, item)]
    assert not any(COMMITTED_MARKER in d for d in details)
    assert any(CUT_FROM_MARKER in d for d in details)
    _ok(client, hand, "release_item", {"id": item, "agent_id": who})
    assert _row(db, item).built_by is None


# ---- the setup key real waves run on (GRPH-1121) ----------------------------------------------


def test_a_worker_only_project_key_is_refused_without_a_wave(client, auth, db):
    """The new branch is `project_id` set and `fleet_wave` empty. Forgetting the planner
    ceiling on that branch would let a worker-only project key post. It is 403, the same
    answer as a worker fleet key."""
    proj, _hand, _planner = _project(client, auth)
    created = client.post(
        "/api/api-keys", json={"name": "worker-only", "project_id": proj}, headers=auth,
    ).json()
    row = db.get(ApiKey, created["id"])
    assert row is not None
    row.roles = ["worker"]
    db.commit()
    refused = _post(client, created["plaintext"], item_id="GRPH-1", kind="cut_from",
                    branch="gb/obs", base=BASE)
    assert refused.status_code == 403, refused.text


def test_a_setup_key_records_the_base_and_the_lease_and_sign_off_compares(client, auth, db):
    """THE criterion for GRPH-1121. The key is the one `gban setup` mints: project-scoped,
    no `fleet_wave`, stored roles empty so the ceiling is planner and worker. The seat's
    wave is `wave` and the key has no wave string, so the wave-string match cannot be what
    lets this through. The minter authenticated with this key.

    Both posts go through the real gbfleet client: `_record_cut_from` for the base, and
    `heartbeat.keep` for the lease — the two callers a wave actually uses. `sign_off` then
    reports `commit_is_not_the_base` with `compared: true`.

    Sabotage: `return False` when `fleet_wave` is empty, at the top of the empty-wave
    branch in `_supervisor_wave_key`. Both posts 403, `wave.failures` names them, and
    `compared` stays absent.
    """
    proj, hand, _planner = _project(client, auth)
    setup, key_id = _setup_key(client, auth, proj)
    _assert_setup_shape(db, key_id)
    worker, item = _item(client, hand, title="setup-key")
    claimed = _ok(client, hand, "claim_next", {"agent_id": worker["agent_id"]})
    assert claimed["item"]["id"] == item
    supervisor = _ok(client, setup, "register_agent", {"label": "sup", "branch": "gb/obs"})
    _bind(db, proj, item, wave="wave", minted_by=supervisor["agent_id"])
    who = worker["agent_id"]
    _age(db, item, who)
    assert claimable(_row(db, item)) is True

    paths: list[str] = []
    gb = Graphban(base_url="http://testserver", api_key=setup, transport=_Bridge(client, paths))
    assert "update_item" not in gb.allowed
    wave = Wave()
    _record_cut_from(wave, gb, item, "gb/obs", BASE)
    child = SimpleNamespace(
        running=True, agent_id=who, held_items=[item], branch="gb/obs",
        lease_kept_at=0.0, worktree=None,
    )
    keep(wave, [child], gb, now=1_000.0)

    assert wave.failures == [], wave.failures
    assert paths == ["/api/fleet/observations", "/api/fleet/observations"]
    notes = _notes(client, hand, item)
    assert notes[0]["detail"] == (
        f"{CUT_FROM_MARKER}{BASE} (`gb/obs`) — the base, which carries none of this item's work"
    )
    row = _row(db, item)
    assert row.claimed_by == who
    assert claimable(row) is False

    _ok(client, hand, "update_item",
        {"id": item, "status": "review", "agent_id": who})
    reviewer = _ok(client, hand, "register_agent",
                   {"label": "reviewer", "branch": "gb/obs",
                    "capabilities": {"instance": "setup-reviewer"}})
    out = _ok(client, hand, "sign_off",
              {"id": item, "agent_id": reviewer["agent_id"], "commit": HEAD})
    assert out["status"] == "done"
    got = _ok(client, hand, "get_item_details", {"id": item})
    signed = [e for e in got["evidence"]
              if e.get("kind") == "attestation" and e.get("adapter") == "fleet.sign_off"]
    pred = {p["name"]: p for p in signed[-1]["predicates"]}["commit_is_not_the_base"]
    assert pred["compared"] is True
    assert pred["passed"] is True


def test_a_setup_key_that_did_not_mint_the_seat_is_refused(client, auth, db):
    """A project-scoped planner key is not a write on every bound item. The seat is bound
    to the item and carries a wave string; the key's agent is not the minter, and the key
    has no `fleet_wave` for that string to match. Both kinds are 404.

    Sabotage: drop the minted-by requirement so any seat in the project counts
    (`return True` once `seats` is non-empty, or match `seat.minted_by` without comparing
    it to this key). This becomes 200 and a note lands.
    """
    proj, hand, _planner = _project(client, auth)
    setup, key_id = _setup_key(client, auth, proj)
    _assert_setup_shape(db, key_id)
    worker, item = _item(client, hand, title="not-my-seat")
    other = _ok(client, hand, "register_agent", {"label": "other", "branch": "gb/obs"})
    _bind(db, proj, item, wave="wave", minted_by=other["agent_id"])
    cut = _post(client, setup, item_id=item, kind="cut_from", branch="gb/obs", base=BASE)
    assert cut.status_code == 404, cut.text
    lease = _post(client, setup, item_id=item, kind="lease", branch="gb/obs",
                  agent_id=worker["agent_id"])
    assert lease.status_code == 404, lease.text
    assert _notes(client, hand, item) == []


def test_a_setup_key_from_another_project_cannot_plant_a_base(client, auth, db):
    """The project check GRPH-975's bounce added, on the branch a setup key actually uses.

    Project A's setup key minted the seat, and the seat is bound to an item in project B.
    The minted-by branch would match. The project comparison has to refuse first, or a
    planner who can write both projects plants a base `commit_is_not_the_base` trusts.
    Narrowing that comparison to keys that carry `fleet_wave` leaves this test the one
    that goes red: A's key has no wave tag, so the wave-string cross-project test stays
    green.
    """
    proj_a, _hand_a, _planner_a = _project(client, auth)
    setup, key_id = _setup_key(client, auth, proj_a)
    _assert_setup_shape(db, key_id)
    supervisor = _ok(client, setup, "register_agent", {"label": "sup-a", "branch": "gb/obs"})
    proj_b = client.post("/api/projects", json={"name": "Elsewhere"}, headers=auth).json()["id"]
    hand_b = client.post("/api/api-keys", json={"name": "hand-b", "project_id": proj_b},
                         headers=auth).json()["plaintext"]
    _worker, item = _item(client, hand_b, title="foreign-setup")
    _bind(db, proj_b, item, wave="wave", minted_by=supervisor["agent_id"])
    refused = _post(client, setup, item_id=item, kind="cut_from", branch="gb/obs", base=BASE)
    assert refused.status_code == 404, refused.text
    assert _notes(client, hand_b, item) == []


# ---- a branch behind the trunk (GRPH-1236) ----------------------------------------------------


def _in_review(client, hand, planner, db):
    worker, item = _item(client, hand, title="behind")
    row = db.get(Item, item)
    row.claimed_by = worker["agent_id"]
    row.built_by = worker["agent_id"]
    row.status = "review"
    row.branch = "gb/behind"
    db.commit()
    return worker, item


def test_a_conflicting_branch_goes_back_to_next_without_a_review_verdict(client, auth, db):
    """`behind_conflict` sends a `review` item back to `next`, keeps its branch, and stores the
    resume brief where `choose_resume` reads it. The builder is not charged a bounce: no
    reviewer is written and the attempt is not closed as `bounced`.

    Sabotage: drop the `_send_back_behind` call in `record_observation`. The item stays in
    `review` and this fails.
    """
    from app.models import Delegation

    proj, hand, planner = _project(client, auth)
    worker, item = _in_review(client, hand, planner, db)
    _bind(db, proj, item, wave="wave-1")
    brief = ("Branch gb/behind conflicts with origin/main (a.txt). Next attempt: resume from "
             "gb/behind, `git merge origin/main` (no rebase, no force-push), resolve keeping "
             "both sides, rerun tests, hand to review.")
    got = _post(client, planner, item_id=item, kind="behind_conflict", branch="gb/behind",
                reason=brief)
    assert got.status_code == 200, got.text
    db.expire_all()
    row = db.get(Item, item)
    assert row.status == "next"
    assert row.claimed_by is None and row.review_claimed_by is None
    assert row.branch == "gb/behind"
    assert row.bounce_reason == brief
    assert row.reviewed_by is None
    assert row.built_by == worker["agent_id"]
    outcomes = [d.outcome for d in db.query(Delegation).filter(Delegation.item_id == item)]
    assert "bounced" not in outcomes
    assert any(n["detail"] == f"gbfleet: not proposed as a PR — {brief}"
               for n in _notes(client, hand, item))


def test_a_conflict_note_leaves_a_done_item_where_it_is(client, auth, db):
    """Reopening finished work is a person's call. The note still lands."""
    proj, hand, planner = _project(client, auth)
    _worker, item = _in_review(client, hand, planner, db)
    _bind(db, proj, item, wave="wave-1")
    row = db.get(Item, item)
    row.status = "done"
    db.commit()
    got = _post(client, planner, item_id=item, kind="behind_conflict", branch="gb/behind",
                reason="Branch gb/behind conflicts with origin/main (a.txt).")
    assert got.status_code == 200, got.text
    db.expire_all()
    assert db.get(Item, item).status == "done"


def test_a_trunk_merge_is_a_note_and_moves_nothing(client, auth, db):
    proj, hand, planner = _project(client, auth)
    _worker, item = _in_review(client, hand, planner, db)
    _bind(db, proj, item, wave="wave-1")
    why = ("merged origin/main@0123456789ab into the branch before proposing "
           "(1 behind; shared files: a.txt)")
    got = _post(client, planner, item_id=item, kind="merged_trunk", branch="gb/behind",
                reason=why)
    assert got.status_code == 200, got.text
    db.expire_all()
    assert db.get(Item, item).status == "review"
    assert any(n["detail"] == f"gbfleet: `gb/behind`: {why}" for n in _notes(client, hand, item))
    empty = _post(client, planner, item_id=item, kind="merged_trunk", branch="gb/behind")
    assert empty.status_code == 422, empty.text


# ---- the start-up probe gbfleet and gban doctor send (GRPH-1346) ------------------------------


def test_the_supervision_probe_is_403_for_a_refused_key_and_404_for_a_supervising_one(
    client, auth, db,
):
    """The EXACT bodies `gbfleet until`'s preflight and `gban doctor.can_supervise` post.

    The first attempt posted `{"kind": "probe"}`. `ObservationIn.item_id` is required, so
    FastAPI answered 422 for every key before `record_observation` reached its credential
    gate, and both callers read "not 403" as "can supervise". A mock that answered 403
    whatever the body kept that green. This asks the real route. Sabotage: send
    `{"kind": "probe"}` here and every assertion on 403 fails with 422.
    """
    cli_src = REPO / "cli" / "src"
    if str(cli_src) not in sys.path:
        sys.path.insert(0, str(cli_src))
    from gban.doctor import PROBE_BODY
    from gbfleet.client import OBSERVATION_PROBE

    assert PROBE_BODY == OBSERVATION_PROBE
    proj, hand, planner = _project(client, auth)
    setup_key, _ = _setup_key(client, auth, proj)
    worker_key = client.post(
        "/api/fleet/keys", json={"project_id": proj, "role": "worker", "wave": "wave-1"},
        headers=auth).json()["plaintext"]
    unscoped = client.post(
        "/api/api-keys", json={"name": "global", "tool_tiers": ["fleet", "prd"]},
        headers=auth).json()["plaintext"]
    for refused in (worker_key, unscoped):
        got = _post(client, refused, **OBSERVATION_PROBE)
        assert got.status_code == 403, got.text
        assert "planner" in got.text
    for able in (planner, setup_key, hand):
        got = _post(client, able, **OBSERVATION_PROBE)
        assert got.status_code == 404, got.text
        assert "no such item" in got.text


# ---- GRPH-1591: the touchpoint gate refused the PR, so the item leaves review ----------------


def test_an_undeclared_hold_takes_a_review_item_back_to_its_builder(client, auth, db):
    """`undeclared_held` returns a `review` item to `in_progress`, held by its builder, with the
    files on the item and a one-shot directive on the builder's next call.

    GRPH-1587 sat in `review` with no PR: the gate withheld it for `NewProjectWizard.tsx-E` and
    nothing moved the item. Sabotage: drop the `_hold_undeclared` call in `record_observation`
    and the item stays in `review` with no directive.
    """
    from app.models import Delegation

    proj, hand, planner = _project(client, auth)
    worker, item = _in_review(client, hand, planner, db)
    _bind(db, proj, item, wave="wave-1")
    brief = ("Branch gb/behind changed file(s) outside every declared touchpoint: "
             "web/src/NewProjectWizard.tsx-E. No PR is opened for it.")
    got = _post(client, planner, item_id=item, kind="undeclared_held", branch="gb/behind",
                reason=brief)
    assert got.status_code == 200, got.text
    db.expire_all()
    row = db.get(Item, item)
    assert row.status == "in_progress"
    assert row.claimed_by == worker["agent_id"] and row.built_by == worker["agent_id"]
    assert row.review_claimed_by is None and row.reviewed_by is None
    assert row.bounce_reason == brief
    outcomes = [d.outcome for d in db.query(Delegation).filter(Delegation.item_id == item)]
    assert "bounced" not in outcomes
    assert any(n["detail"] == f"gbfleet: `gb/behind` held from review — {brief}"
               for n in _notes(client, hand, item))

    beat = _ok(client, hand, "heartbeat", {"agent_id": worker["agent_id"], "id": item})
    directive = beat.get("directive")
    assert directive and directive["type"] == "touchpoint_gate", beat
    assert directive["item"] == row.key or directive["item"] == item
    assert "NewProjectWizard.tsx-E" in directive["reason"]
    assert "update_item" in directive["next"]
    again = _ok(client, hand, "heartbeat", {"agent_id": worker["agent_id"], "id": item})
    assert "directive" not in again, "the gate directive was delivered twice"


def test_an_undeclared_hold_names_its_files_and_leaves_done_alone(client, auth, db):
    proj, hand, planner = _project(client, auth)
    _worker, item = _in_review(client, hand, planner, db)
    _bind(db, proj, item, wave="wave-1")
    empty = _post(client, planner, item_id=item, kind="undeclared_held", branch="gb/behind")
    assert empty.status_code == 422, empty.text
    row = db.get(Item, item)
    row.status = "done"
    db.commit()
    got = _post(client, planner, item_id=item, kind="undeclared_held", branch="gb/behind",
                reason="a.txt-E")
    assert got.status_code == 200, got.text
    db.expire_all()
    assert db.get(Item, item).status == "done"


def test_a_block_hold_returns_a_review_item_and_only_notes_any_other(client, auth, db):
    """GRPH-2839. Sabotage: drop the `block_held` branch in `record_observation` and the item
    stays in `review`; drop its status check and the second hold rewrites the reason."""
    proj, hand, planner = _project(client, auth)
    worker, item = _in_review(client, hand, planner, db)
    _bind(db, proj, item, wave="wave-1")
    why = "GRPH-1 is a block of 3 pieces and P3 is not finished on its branch."
    got = _post(client, planner, item_id=item, kind="block_held", branch="gb/b", reason=why)
    assert got.status_code == 200, got.text
    db.expire_all()
    row = db.get(Item, item)
    assert row.status == "in_progress" and row.claimed_by == worker["agent_id"]
    assert row.bounce_reason == why
    beat = _ok(client, hand, "heartbeat", {"agent_id": worker["agent_id"], "id": item})
    assert beat["directive"]["type"] == "block_gate" and "P3" in beat["directive"]["reason"]
    assert "touchpoints" not in beat["directive"]["next"]

    assert _post(client, planner, item_id=item, kind="block_held", branch="gb/b",
                 reason="later").status_code == 200
    db.expire_all()
    assert db.get(Item, item).bounce_reason == why


def test_a_blocks_pieces_are_a_note_and_move_nothing(client, auth, db):
    proj, hand, planner = _project(client, auth)
    _worker, item = _in_review(client, hand, planner, db)
    _bind(db, proj, item, wave="wave-1")
    assert _post(client, planner, item_id=item, kind="block_pieces",
                 branch="gb/b").status_code == 422
    got = _post(client, planner, item_id=item, kind="block_pieces", branch="gb/b",
                reason="P1 (add the model): abc123")
    assert got.status_code == 200, got.text
    db.expire_all()
    assert db.get(Item, item).status == "review"
    assert any(n["detail"] == "gbfleet: `gb/b` block pieces — P1 (add the model): abc123"
               for n in _notes(client, hand, item))


# ---- GRPH-1648: the start-up seat check and the mint-time warning ---------------------------


def _seats(client, key, codes):
    got = _post(client, key, kind="seats", seats=codes)
    assert got.status_code == 200, got.text
    return got.json()


def _unscoped_planner(client, auth):
    """An MCP planner's key: no project, no wave. The credential the waves found minting."""
    return client.post("/api/api-keys", json={"name": "global", "tool_tiers": ["fleet", "prd"]},
                       headers=auth).json()["plaintext"]


def _mint(client, key, proj):
    planner = _ok(client, key, "register_agent",
                  {"label": "planner", "branch": "gb/obs", "role_hint": "planner",
                   "project_id": proj})
    assert planner["active_role"] == "planner", planner
    seat = _ok(client, key, "mint_enrolment",
               {"agent_id": planner["agent_id"], "role": "worker", "project_id": proj})
    return planner, seat


def test_the_seat_check_passes_the_minters_key_and_names_the_minter_to_any_other(
        client, auth, db):
    """Same user, same project, a different key: the seat is NOT recorded (a wave's children
    hold its key, so "any key of mine" would let one plant another wave's base), and the
    check says so before a child spawns: the minting agent and the key to run on.
    The minter's own key passes. Nothing is written by the check."""
    proj, hand, _planner = _project(client, auth)
    setup, _ = _setup_key(client, auth, proj)
    minter, seat = _mint(client, setup, proj)
    assert "warning" not in seat, seat
    code = seat["enrolment_code"]

    mine = _seats(client, setup, [code])
    assert mine["ok"] is True
    assert mine["checked"] == [{"index": 0, "seat": mine["checked"][0]["seat"], "ok": True,
                                "minted_by": minter["agent_id"]}]
    assert code not in str(mine)

    other = _seats(client, hand, [code])
    assert other["ok"] is False
    reason = other["checked"][0]["reason"]
    assert minter["agent_id"] in reason
    assert "run gbfleet on that key" in reason
    assert code not in str(other)


def test_a_seat_minted_on_an_unscoped_key_fails_the_check_and_the_mint_warned(client, auth, db):
    """The waves' case: a planner over MCP on an unscoped key. Its own key 403s as a
    supervisor, the project key 404s. The mint answers a warning naming the fix, and the
    check names the minter and says the key is unscoped."""
    proj, _hand, _planner = _project(client, auth)
    setup, _ = _setup_key(client, auth, proj)
    unscoped = _unscoped_planner(client, auth)
    minter, seat = _mint(client, unscoped, proj)
    assert "unscoped" in seat["warning"]
    assert "gban setup" in seat["warning"]

    got = _seats(client, setup, [seat["enrolment_code"]])
    assert got["ok"] is False
    reason = got["checked"][0]["reason"]
    assert minter["agent_id"] in reason
    assert "UNSCOPED" in reason and "gban setup" in reason
    # The minter's own key cannot even ask: it is not a supervisor key.
    assert _post(client, unscoped, kind="seats",
                 seats=[seat["enrolment_code"]]).status_code == 403


def test_delegate_with_a_seat_on_an_unscoped_key_warns(client, auth, db):
    proj, hand, _planner = _project(client, auth)
    unscoped = _unscoped_planner(client, auth)
    planner = _ok(client, unscoped, "register_agent",
                  {"label": "planner", "branch": "gb/obs", "role_hint": "planner",
                   "project_id": proj})
    item = _ok(client, hand, "create_item", {"title": "delegated", "status": "next"})["id"]
    out = _ok(client, unscoped, "delegate",
              {"agent_id": planner["agent_id"], "id": item, "lane": "backend",
               "tier": "cheap", "seat": True})
    assert out["enrolment_code"]
    assert "unscoped" in out["warning"]
    setup, _ = _setup_key(client, auth, proj)
    sp = _ok(client, setup, "register_agent",
             {"label": "planner2", "branch": "gb/obs", "role_hint": "planner"})
    item2 = _ok(client, hand, "create_item", {"title": "delegated2", "status": "next"})["id"]
    clean = _ok(client, setup, "delegate",
                {"agent_id": sp["agent_id"], "id": item2, "lane": "backend",
                 "tier": "cheap", "seat": True})
    assert "warning" not in clean


def test_another_users_seat_is_an_unknown_seat_and_its_item_still_404s(client, auth, db):
    """Regression: the masked answer stays masked for a stranger, even one who is a
    writing member of the same project. The seat check says `unknown seat`, exactly what an
    invented code gets, and the observation is the 404 a missing item gets."""
    from app.models import Membership

    proj, hand, _planner = _project(client, auth)
    setup, _ = _setup_key(client, auth, proj)
    _minter, seat = _mint(client, setup, proj)
    worker, item = _item(client, hand, title="theirs")
    row = db.scalar(fleet_svc.select(fleet_svc.Enrolment)
                    .where(fleet_svc.Enrolment.code_hash
                           == fleet_svc._hash_code(seat["enrolment_code"])))
    row.item_id = db.scalar(fleet_svc.select(Item.id).where(Item.key == item)) or item
    db.commit()

    r = client.post("/api/auth/register", json={"accept_license": True,
        "name": "Other Person", "email": "other-1648@example.com", "handle": "other1648",
        "password": "other-password"})
    assert r.status_code == 201, r.text
    other_auth = {"Authorization": f"Bearer {r.json()['access_token']}"}
    me = client.get("/api/auth/me", headers=other_auth).json()
    db.add(Membership(user_id=me["id"], project_id=proj, role="admin", access="write"))
    db.commit()
    stranger, _ = _setup_key(client, other_auth, proj)

    theirs = _seats(client, stranger, [seat["enrolment_code"]])
    invented = _seats(client, stranger, ["WORKER-NOSUCH"])
    assert theirs["checked"][0]["reason"] == "unknown seat"
    assert theirs["checked"] == invented["checked"]
    assert "minted_by" not in theirs["checked"][0]
    cut = _post(client, stranger, item_id=item, kind="cut_from", branch="gb/obs", base=BASE)
    assert cut.status_code == 404, cut.text
    assert "no such item" in cut.text
    # The owner's minting key does record it.
    ok = _post(client, setup, item_id=item, kind="cut_from", branch="gb/obs", base=BASE)
    assert ok.status_code == 200, ok.text


def test_a_key_made_for_another_project_gets_an_unknown_seat(client, auth, db):
    """The person's grant is not the key's. One person, two projects: every key made for
    the first project gets `unknown seat` for a seat in the second, exactly what an invented
    code gets — not the seat's fragment, its minter or its project. A key of the seat's own
    project is still told who minted it and which key to run on.

    Sabotage: drop the `key_readable_ids` test in `check_seats` and the three keys of the
    other project are told the seat's fragment and project.
    """
    theirs, their_hand, _planner = _project(client, auth)
    their_setup, _ = _setup_key(client, auth, theirs)
    minter, seat = _mint(client, their_setup, theirs)
    code = seat["enrolment_code"]
    fragment = _seats(client, their_setup, [code])["checked"][0]["seat"]
    assert fragment

    mine, _hand, my_wave = _project(client, auth)
    assert mine != theirs
    my_setup, _ = _setup_key(client, auth, mine)
    read_only = client.post(
        "/api/api-keys", headers=auth,
        json={"name": "ro-mine", "project_id": mine, "scopes": ["read"]}).json()["plaintext"]
    for key in (my_setup, my_wave, read_only):
        got = _seats(client, key, [code])
        invented = _seats(client, key, ["WORKER-NOSUCH"])
        assert got == invented, got
        assert got["checked"] == [
            {"index": 0, "seat": "", "ok": False, "reason": "unknown seat"}]
        assert theirs not in str(got) and minter["agent_id"] not in str(got)

    # Same project, another key of the same person: still explained.
    same = _seats(client, their_hand, [code])["checked"][0]
    assert same["seat"] == fragment and same["minted_by"] == minter["agent_id"]
    assert "run gbfleet on that key" in same["reason"]


def test_a_supervising_key_without_the_write_scope_fails_the_seat_check(client, auth, db):
    """The check answers whether this key can RECORD the seat. A key that minted the seat
    but holds no `write` scope cannot — every observation it posts is the 404 a missing
    item gets — so the check says so before a child spawns, and still names the seat."""
    proj, _hand, _planner = _project(client, auth)
    setup, setup_id = _setup_key(client, auth, proj)
    minter, seat = _mint(client, setup, proj)
    code = seat["enrolment_code"]
    assert _seats(client, setup, [code])["ok"] is True

    row = db.get(ApiKey, setup_id)
    row.scopes = ["read"]
    db.commit()

    got = _seats(client, setup, [code])
    assert got["ok"] is False
    told = got["checked"][0]
    assert told["seat"] and told["minted_by"] == minter["agent_id"]
    assert "`write` scope" in told["reason"]
    assert code not in str(got)


def test_the_real_gbfleet_seat_check_reaches_the_route_and_reads_its_answer(client, auth, db):
    """The body `gbfleet` sends (`item_id=""`, `kind="seats"`) is one the route validates,
    and the answer is one it reads: the minter's key passes, another key of the same user
    is refused naming the minter. A mock that answered whatever the body would stay green
    while the real route 422'd, which is how GRPH-1346's first probe shipped."""
    from gbfleet.seat import Seat
    from gbfleet.supervisor import seats_unrecordable

    proj, hand, _planner = _project(client, auth)
    setup, _ = _setup_key(client, auth, proj)
    minter, seat = _mint(client, setup, proj)
    seats = [Seat(code=seat["enrolment_code"], server_url="http://testserver", api_key=setup)]
    paths: list[str] = []
    mine = Graphban(base_url="http://testserver", api_key=setup, transport=_Bridge(client, paths))
    assert seats_unrecordable(mine, seats) == []
    other = Graphban(base_url="http://testserver", api_key=hand, transport=_Bridge(client, paths))
    refused = seats_unrecordable(other, seats)
    assert len(refused) == 1 and minter["agent_id"] in refused[0], refused
    assert seat["enrolment_code"] not in refused[0]
    assert paths == ["/api/fleet/observations"] * 2


# ---- what get_context says about the key (GRPH-1317) -----------------------------------------


def test_get_context_reports_the_roles_the_observations_route_decides_on(client, auth, db):
    """`gban doctor` and `gban setup` read `eligible_roles` and `key_project_id` from
    get_context to say whether the stored key can supervise. They must agree with the route:
    the setup key reads planner and its project, and its observations probe passes the
    credential gate (404 for an item nobody has); a worker-only key reads no planner, and the
    route refuses it (403)."""
    proj, _hand, planner = _project(client, auth)
    setup, key_id = _setup_key(client, auth, proj)
    _assert_setup_shape(db, key_id)
    ctx = _ok(client, setup, "get_context", {"project_id": proj})
    assert ctx["key_project_id"] == proj
    assert "planner" in ctx["eligible_roles"]
    # Null, not absent. Setup treats a missing `fleet_wave` as "the server did not
    # say" and will not reuse; a setup key is not a wave key and must say so.
    # Sabotage: drop `fleet_wave` from the get_context return and this is a KeyError.
    assert ctx["fleet_wave"] is None
    wave_ctx = _ok(client, planner, "get_context", {"project_id": proj})
    assert wave_ctx["fleet_wave"] == "wave-1"
    assert "planner" in wave_ctx["eligible_roles"]
    unscoped = client.post(
        "/api/api-keys", json={"name": "global", "tool_tiers": ["fleet", "prd"]},
        headers=auth).json()
    bare = _ok(client, unscoped["plaintext"], "get_context", {"project_id": proj})
    assert bare["key_project_id"] is None
    assert bare["fleet_wave"] is None
    probe = _post(client, setup, item_id="__gbfleet_probe_no_such_item__", kind="cut_from")
    assert probe.status_code == 404, probe.text

    created = client.post(
        "/api/api-keys", json={"name": "worker-only", "project_id": proj}, headers=auth,
    ).json()
    row = db.get(ApiKey, created["id"])
    assert row is not None
    row.roles = ["worker"]
    db.commit()
    worker_ctx = _ok(client, created["plaintext"], "get_context", {"project_id": proj})
    assert worker_ctx["eligible_roles"] == ["worker"]
    refused = _post(client, created["plaintext"],
                    item_id="__gbfleet_probe_no_such_item__", kind="cut_from")
    assert refused.status_code == 403, refused.text


def test_a_cut_from_with_commits_beyond_the_base_names_them():
    """GRPH-2832. A resumed branch is not "the base, which carries none of this item's work".

    The supervisor sends the commits beyond the base as `reason`; the note names them, and
    the base still follows the marker first so `cut_from_commits` reads it.

    Sabotage: ignore `reason` in the cut_from receipt and the note claims none again.
    """
    beyond = "88200a0d0 (GRPH-2824), 7e79dedc1 (GRPH-2824)"
    got = fleet_svc._observation_receipt(
        "cut_from", branch="gb/obs", base=BASE, url=None, commit=None, reason=beyond)
    assert got["detail"] == (
        f"{CUT_FROM_MARKER}{BASE} (`gb/obs`) — the base; the branch holds commit(s) "
        f"beyond it: {beyond}"
    )
    assert "carries none" not in got["detail"]
    assert cut_from_commits([got]) == [BASE]
    plain = fleet_svc._observation_receipt(
        "cut_from", branch="gb/obs", base=BASE, url=None, commit=None, reason=None)
    assert plain["detail"].endswith("the base, which carries none of this item's work")


def test_a_later_wave_without_the_drain_host_is_still_404(client, auth, db):
    """GRPH-3741. Confirmed 404: wave-2's key did not mint the seat, so `pr_opened` is refused
    until that key is a declared host of the drain covering the item.

    Sabotage: drop the drain-host check and this post is 200.
    """
    proj, hand, _planner1 = _project(client, auth)
    _worker, item = _item(client, hand, title="earlier-wave")
    first = client.post("/api/fleet/keys",
                        json={"project_id": proj, "role": "planner", "wave": "wave-1"},
                        headers=auth).json()["plaintext"]
    second = client.post("/api/fleet/keys",
                         json={"project_id": proj, "role": "planner", "wave": "wave-2"},
                         headers=auth).json()["plaintext"]
    minter = _ok(client, first, "register_agent", {"label": "drain-1", "branch": "gb/obs"})
    _ok(client, second, "register_agent", {"label": "drain-2", "branch": "gb/obs"})
    _bind(db, proj, item, wave="wave-1", minted_by=minter["agent_id"])
    got = _post(client, second, item_id=item, kind="pr_opened", branch="gb/obs",
                url="https://github.com/o/r/pull/5")
    assert got.status_code == 404, got.text
    assert "no such item" in got.text


def test_a_drain_on_a_later_wave_records_for_an_item_an_earlier_wave_cut(client, auth, db):
    """GRPH-3741. Wave-1 built the ticket; wave-2 of the same drain declared as its host.
    The PR link lands, `cut_from` from wave-2 is still refused, and a reviewer then gets
    the ticket. Another project's key is still refused.

    Sabotage: skip `_drain_may_record_pr` in `record_observation` and the host's post is 404.
    """
    proj, hand, _planner1 = _project(client, auth)
    first = client.post("/api/fleet/keys",
                        json={"project_id": proj, "role": "planner", "wave": "wave-1"},
                        headers=auth).json()["plaintext"]
    second = client.post("/api/fleet/keys",
                         json={"project_id": proj, "role": "planner", "wave": "wave-2"},
                         headers=auth).json()["plaintext"]
    minter = _ok(client, first, "register_agent",
                 {"label": "drain-1", "branch": "gb/obs", "role_hint": "planner"})
    later = _ok(client, second, "register_agent",
                {"label": "drain-2", "branch": "gb/obs", "role_hint": "planner"})
    line = _ok(client, first, "create_line", {"agent_id": minter["agent_id"]})
    made = _ok(client, hand, "create_item",
               {"title": "earlier-wave", "status": "next", "effort": 1, "kind": "fix",
                "line_id": line["id"], "touchpoints": ["backend/app/x.py"],
                "description": "## Acceptance\n- the pull request link is recorded"})
    item = made["id"]
    joined = _ok(client, first, "add_to_drain",
                 {"agent_id": minter["agent_id"], "drain": "main", "scope": line["id"]})
    assert joined["name"] == "main"
    builder_key = client.post(
        "/api/fleet/keys", json={"project_id": proj, "role": "worker", "wave": "wave-1"},
        headers=auth).json()["plaintext"]
    reviewer_key = client.post(
        "/api/fleet/keys", json={"project_id": proj, "role": "worker", "wave": "wave-2"},
        headers=auth).json()["plaintext"]
    worker = _ok(client, builder_key, "register_agent",
                 {"label": "builder", "branch": "gb/obs",
                  "capabilities": {"instance": "earlier-wave", "vendor": "cursor"}})
    claimed = _ok(client, builder_key, "claim_next", {"agent_id": worker["agent_id"]})
    assert claimed["item"]["id"] == item
    _bind(db, proj, item, wave="wave-1", minted_by=minter["agent_id"])
    _ok(client, builder_key, "update_item",
        {"id": item, "status": "review", "agent_id": worker["agent_id"]})

    bare = _post(client, second, item_id=item, kind="pr_opened", branch="gb/obs",
                 url="https://github.com/o/r/pull/5")
    assert bare.status_code == 404, bare.text

    drains_svc.ensure(db, proj, "other")
    db.commit()
    stranger = client.post("/api/fleet/drain-host", headers={"X-API-Key": second}, json={
        "project_id": proj, "agent_id": later["agent_id"], "drain": "other", "host": "box-b"})
    assert stranger.status_code == 200, stranger.text
    wrong_drain = _post(client, second, item_id=item, kind="pr_opened", branch="gb/obs",
                        url="https://github.com/o/r/pull/5")
    assert wrong_drain.status_code == 404, wrong_drain.text

    hosted = client.post("/api/fleet/drain-host", headers={"X-API-Key": second}, json={
        "project_id": proj, "agent_id": later["agent_id"], "drain": "main", "host": "box"})
    assert hosted.status_code == 200, hosted.text

    planted = _post(client, second, item_id=item, kind="cut_from", branch="gb/obs", base=BASE)
    assert planted.status_code == 404, planted.text

    _reviewer_seat, reviewer_code = fleet_svc.issue_enrolment(
        db, project_id=proj, role="worker", minted_by=minter["agent_id"], review_only=True)
    reviewer = _ok(client, reviewer_key, "register_agent",
                   {"label": "reviewer", "enrolment_code": reviewer_code,
                    "capabilities": {"vendor": "anthropic"}})
    withheld = _ok(client, reviewer_key, "claim_review", {"agent_id": reviewer["agent_id"]})
    assert withheld.get("claimed") is False, withheld
    assert any(w.get("rule") == fleet_svc.WITHHELD_PR_UNLINKED
               for w in withheld.get("withheld") or []), withheld

    got = _post(client, second, item_id=item, kind="pr_opened", branch="gb/obs",
                url="https://github.com/o/r/pull/5")
    assert got.status_code == 200, got.text
    details = _ok(client, hand, "get_item_details", {"id": item})
    assert any(e.get("kind") == "url" and e.get("url") == "https://github.com/o/r/pull/5"
               for e in details["evidence"])

    taken = _ok(client, reviewer_key, "claim_review", {"agent_id": reviewer["agent_id"]})
    assert taken.get("claimed") is True, taken
    assert taken["item"]["id"] == item

    other = client.post("/api/projects", json={"name": "Elsewhere"}, headers=auth).json()["id"]
    foreign = client.post("/api/fleet/keys",
                          json={"project_id": other, "role": "planner", "wave": "wave-2"},
                          headers=auth).json()["plaintext"]
    refused = _post(client, foreign, item_id=item, kind="pr_opened", branch="gb/obs",
                    url="https://github.com/o/r/pull/5")
    assert refused.status_code == 404, refused.text
