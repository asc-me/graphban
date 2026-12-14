"""An oversized section written as plain paragraphs is split on its paragraphs.

GRPH-2402, found decomposing GRPH-P122 (approved, v1.0). Its "Outposts" section has no
`###` sub-heading and no bold piece: a lead with a list (hosts attach and lease
clusters), a paragraph on the Outposts page, and one on lease lapse and the moved-branch
hold. Its touchpoints span fleet/, backend/ and web/, so it was oversized, and decompose
refused it with "no sub-heading or bold piece to split on" and filed it blocked
(GRPH-2397). The body is frozen, so nothing could ever give it a heading: the only exits
were a rebaseline or a hand-split. The paragraphs are the split points it already has.
"""
import re
from types import SimpleNamespace

from sqlalchemy import select

from app.models import Item
from app.services import prds as prd_svc
from tests.prd_approve import approve_id

# GRPH-P122 v1.0 (body_hash 40f98451b1026305), verbatim.
_P122_BODY = """\
## Problem

Today each `gbfleet until` drain takes a single scope (`--prd` or `--line`) and runs as its own launchd service. This machine has 50+ `dev.graphban.fleet.*` units, nearly one per PRD. Running drains side by side costs:

- **Keys and seats.** Each drain mints its seats under its own key. A supervisor on one key cannot record seats minted under another (404 or 403). Every drain needs its own key setup.
- **Repo lock.** The lock is per git common dir. Parallel drains on one repo each need their own clone.
- **No shared capacity.** Each drain has its own `--max-workers` and spend cap. One PRD's idle seats cannot go to another PRD's ready work. Two drains cannot see each other's children, so both can mint onto the same collision cluster.
- **Operator load.** Each drain needs its own install, its own done/stall watcher, and its own review coverage. GRPH-2378 had to patch the gap between drain scopes and the review watcher.
- **Outposts sit idle.** An outpost (a registered machine that runs fleet workers, docs/outposts.md) can only help when someone installs a drain on it by hand, scoped to one PRD.

## Goals

- One drain per repo covers any number of scopes (PRDs and lines). Adding a PRD to it is a ledger write an agent can make, with no service reinstall and no new key.
- The drain runs as much work in parallel as the hosts and touchpoints allow. The number of seats grows and shrinks with ready, non-colliding work, bounded only by host capacity and the drain's caps.
- Several outposts can serve the same drain. Each takes work up to its own capacity, and the server arbitrates so no two hosts build the same cluster.
- One supervisor key mints and records every seat of a drain.

## Non-goals

- No change to how an item is built, reviewed, or signed off. Independent review, attestation, and the sign-off gates stay exactly as they are.
- No cross-repo drains. A drain covers the scopes of one repo.
- No new scheduling of a single item across machines. An item, or a collision cluster, is built by one seat on one host.
- No automatic decomposition. A PRD joins a drain only once it has tasks; decompose stays a separate step.

## Drain record

A drain is a ledger record, not a set of command-line flags: `drain(id, project, repo, scopes[], max_workers, spend_cap, merge, tiers, allows)`. Each scope is a PRD or a line, with optional per-scope settings: priority, tier overrides, `allow` (for example `psql`), and a per-scope seat ceiling.

MCP tools: `add_to_drain(drain, scope, settings?)`, `remove_from_drain(drain, scope)`, and a read through `fleet_status`. Only a planner may add or remove a scope. `add_to_drain` refuses a PRD that is not approved, or that `prd_coverage` reports with gaps or `shaped: false`, and says why. The same PRD cannot be in two drains.

The drain record pins one repo. `add_to_drain` refuses a PRD or line from another repo and names the mismatch.

## Service reads the record

`gbfleet until --drain <id>` (and `gbfleet service install --drain <id>`) reads the drain record at the start of every cycle. Scope changes take effect on the next cycle, with no restart. The service holds one supervisor key. That key mints every seat for every scope and records every seat.

`--prd X` and `--line L` keep working: each creates or reuses a one-scope drain record, so existing installs carry on unchanged. Migrating an existing single-PRD service into a shared drain is one `add_to_drain` call plus removing the old unit.

## Parallel scheduler

Each cycle, the drain fills seats with ready work across all its scopes:

- Work units are the server's collision clusters, computed across the whole project. Two scopes that touch the same files are serialized by the server, not by the operator.
- Seat count = min(ready non-colliding clusters, host capacity, drain `max_workers`, per-scope ceilings). Every free seat goes to ready work, whichever scope it belongs to.
- Host capacity comes from the existing memory gate plus adapter availability (an adapter that is out of quota, or not installed on this host, offers no seats).

When there are more ready clusters than seats, line fixes that unblock red CI always go first. After those, clusters are ordered by each scope's explicit priority, and ties go to the oldest ready item.

## Outposts

Any outpost with `gbfleet` and the repo can attach to a drain (`gbfleet until --drain <id>` on that machine). Each attached host:

- declares its capacity and its available adapters at every cycle;
- leases clusters from the server, which grants each cluster to one host only;
- builds in its own worktrees and pushes branches like any drain does today.

The Outposts page shows, for each host, the drains it serves and how many seats it holds now.

A host's cluster leases lapse on the existing agent presence timeout of 150s without a heartbeat, and a drain may override that window. Before another host takes a lapsed cluster, it checks whether the dead host's branch moved after the lease lapsed. If the branch moved, the cluster is held for a person instead of being built twice.

## Merge and review

A drain has one merger, even when several hosts serve it. The merger is elected by a server lease, so any attached host can take over merging when the merging host dies, and two hosts never land the same PR or race on main.

Review coverage comes from the drain record: the review watcher reads the drain's scopes directly, with no separate list to keep in sync.

## Completion and notices

When a scope has nothing ready, nothing unsigned and no live lease, it leaves the drain on its own and a notice says so, the same as a single-PRD drain ending today. The drain service stays up while any scope remains. A drain with no scopes idles; it does not exit or uninstall. One watcher per drain reports each scope's completion and any stall.

## Spend

The drain has one spend cap shared across its scopes, plus an optional hard ceiling per scope. The spend cap defers to the deployment and org spend settings: the lowest limit among the deployment, the org, the drain and the scope applies. When a cap is reached, every scope it covers stops minting new seats and running seats finish. The drain reports which scope used what.

A scope's spend counts against the drain's shared cap. When the shared cap is reached, every scope stops minting, including scopes still under their own ceiling. A scope ceiling only ever stops that one scope earlier.

Running seats finish and their spend still counts, so a drain can end slightly over its cap. The drain reports by how much, and mints nothing more until the window resets.

Spend is counted in tokens over a rolling 24 hours, the same unit as the `gbfleet --cap` flag and the org entitlement `token_budget`. The drain reads the deployment and org limits from the server once per cycle, in the same call that reads the drain record. If that read fails, the drain keeps the last value it read and mints nothing new until a read succeeds.

## Acceptance

- A planner adds a second approved PRD to a running drain with `add_to_drain`. Within one cycle, the drain mints seats for that PRD's ready items, with no restart and no new key.
- `add_to_drain` refuses an unapproved PRD, a PRD with coverage gaps, and a PRD already in another drain, and names the reason.
- With two PRDs whose items touch the same file, the drain never runs two seats on that file at once. With two PRDs that touch no common files, seats run for both at the same time, up to the caps.
- Every seat of a multi-scope drain is minted and recorded under the one supervisor key, with no 403 or 404 on record.
- Two hosts attached to one drain never build the same cluster. When one host stops, its leased work becomes available to the other after lease expiry.
- Only one host merges a drain's PRs at a time.
- A scope that finishes leaves the drain and sends a notice, while the drain keeps running for the other scopes.
- An existing `--prd` or `--line` service install keeps working unchanged.
- When the shared spend cap is reached, the drain mints nothing more and reports spend per scope.

## Open questions

None remain. Ordering across scopes is decided in Parallel scheduler, the spend cap in Spend, and the merging host in Merge and review.
"""

_OUTPOSTS = re.search(r"## Outposts\n\n(.*?)\n## ", _P122_BODY, re.DOTALL).group(1)

# What the planner passed for the section (GRPH-2397's touchpoints): fleet/, backend/ and
# web/, plus the doc.
_P122_TPS = {
    "Outposts": [
        "fleet/src/gbfleet/until.py", "fleet/src/gbfleet/heartbeat.py",
        "backend/app/services/fleet.py", "web/src/features/fleet/OutpostsView.tsx",
        "web/src/features/fleet/outposts.ts", "web/src/__tests__/outposts.test.tsx",
        "backend/tests/test_drain_leases*.py", "fleet/tests/test_drain_leases*.py",
        "docs/outposts.md",
    ],
}

_NO_PIECE = "no sub-heading, bold piece or second paragraph to split on"
_OLD_NO_PIECE = "no sub-heading or bold piece to split on"

# The same shape, with a clause for each paragraph, so a split has something to partition.
_HOSTS = """\
# Hosts

## Outposts

Any outpost with the repo can attach to a drain. Each attached host:

- declares its capacity and its adapters at every cycle;
- leases clusters from the server, which grants each cluster to one host only.

The Outposts page shows, for each host, the drains it serves and the seats it holds.

A host's cluster leases lapse after the presence timeout. When the dead host's branch
moved after the lease lapsed, the cluster is held for a person.

## Acceptance

### Outposts
- The server grants each leased cluster to one attached host only
- The Outposts page shows each host's drains and seats
- A lapsed lease whose branch moved holds the cluster for a person
"""

_HOSTS_TPS = {"Outposts": [
    "fleet/src/gbfleet/until.py", "backend/app/services/fleet.py",
    "web/src/features/fleet/OutpostsView.tsx",
]}


def _no_embedder(monkeypatch):
    # No embedder in the test: the semantic touchpoint tier proposes nothing.
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])


def _post(client, auth, title, body, approve=False):
    prd = client.post("/api/prds", json={"title": title, "body": body}, headers=auth).json()
    if approve:
        approve_id(prd["id"])
    return prd["id"]


def _decompose(prd_id, **kw):
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        return prd_svc.decompose(db, prd_svc.get_prd(db, prd_id), **kw)
    finally:
        db.close()


def _rows(prd_id, section):
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        # Read while bound: `key` renders through the item's project.
        return [SimpleNamespace(key=r.key, title=r.title, status=r.status,
                                blocker=r.blocker)
                for r in db.scalars(select(Item).where(
                    Item.prd_id == prd_id, Item.prd_section == section))]
    finally:
        db.close()


def _refused_first(monkeypatch, prd_id, tps):
    """File the section the way it was filed before GRPH-2402: no paragraph pieces.

    Nor GRPH-2420's offer-whole for one clause: a second signal read as exceeded keeps it
    from firing, so the refusal is what lands, as it did on the box.
    """
    real_measure = prd_svc.measure_size

    def _as_before(body, clauses, touchpoints):
        size = real_measure(body, clauses, touchpoints)
        for s in size["size"]:
            if s["signal"] == "body_chars":
                s["exceeded"] = True
        return size

    with monkeypatch.context() as m:
        m.setattr(prd_svc, "paragraph_pieces", lambda text: [])
        m.setattr(prd_svc, "measure_size", _as_before)
        first = _decompose(prd_id, create=True, touchpoints=tps)
    by = {p["section"]: p for p in first["proposals"]}
    assert "oversized section refused" in by["Outposts"]["blocker"]
    [refused] = _rows(prd_id, "Outposts")
    assert refused.status == "blocked"
    return refused


def test_p122_outposts_falls_into_its_three_paragraphs():
    """The lead and the list it introduces are one piece; the page and lapse are two more."""
    preamble, pieces = prd_svc.section_pieces(_OUTPOSTS)
    assert preamble == ""
    assert [h for h, _b in pieces] == [
        "part 1: Any outpost with gbfleet and the",
        "part 2: The Outposts page shows, for each",
        "part 3: A host's cluster leases lapse on",
    ]
    assert "leases clusters from the server" in pieces[0][1]
    assert "branch moved" in pieces[2][1]
    # A section with headed pieces keeps them: paragraphs are only the fallback.
    assert [h for h, _b in prd_svc.section_pieces(
        "Lead.\n\n**One.** a\n\n**Two.** b")[1]] == ["One", "Two"]
    # One paragraph is nothing to split.
    assert prd_svc.section_pieces("Only one paragraph here.")[1] == []


def test_an_oversized_paragraph_section_is_offered_a_split(client, auth, monkeypatch):
    """Each paragraph piece carries the clause its text restates; nothing is refused."""
    _no_embedder(monkeypatch)
    prd_id = _post(client, auth, "Hosts", _HOSTS)
    [p] = [p for p in _decompose(prd_id, touchpoints=_HOSTS_TPS)["proposals"]
           if p["section"] == "Outposts"]
    assert p["size"][1]["value"] == 3  # touchpoint_areas: fleet, backend, web
    assert p["split_refused"] == "", p["split_refused"]
    assert p["oversized"] is True and p["blocked"] is False
    by = {s["heading"]: s for s in p["sub_items"]}
    assert by["part 1: Any outpost with the repo can"]["acceptance"] == [
        "The server grants each leased cluster to one attached host only"]
    assert by["part 2: The Outposts page shows, for each"]["acceptance"] == [
        "The Outposts page shows each host's drains and seats"]
    assert by["part 3: A host's cluster leases lapse after"]["acceptance"] == [
        "A lapsed lease whose branch moved holds the cluster for a person"]
    for sub in p["sub_items"]:
        assert sub["touchpoints"], sub["heading"]
        assert _OLD_NO_PIECE not in sub["blocker"]


def test_a_refused_paragraph_section_is_resplit_and_supersedes_its_item(
        client, auth, monkeypatch):
    """Filed blocked before, the rerun files the paragraph pieces and closes the refusal."""
    _no_embedder(monkeypatch)
    prd_id = _post(client, auth, "Hosts", _HOSTS, approve=True)
    refused = _refused_first(monkeypatch, prd_id, _HOSTS_TPS)
    out = _decompose(prd_id, create=True, touchpoints=_HOSTS_TPS,
                     splits={"Outposts": [
                         "part 1: Any outpost with the repo can",
                         "part 2: The Outposts page shows, for each",
                         "part 3: A host's cluster leases lapse after"]})
    [entry] = out["superseded"]
    assert entry["superseded"] == refused.key and entry["resolved"] is True
    rows = _rows(prd_id, "Outposts")
    pieces = [r for r in rows if r.key != refused.key]
    assert len(pieces) == 3, [r.title for r in pieces]
    assert all(r.title.startswith("Implement: Outposts — part ") for r in pieces)
    assert not [r for r in rows if r.status == "blocked"
                and _OLD_NO_PIECE in (r.blocker or "")]


def test_p122_rerun_leaves_nothing_blocked_on_no_piece(client, auth, monkeypatch):
    """GRPH-2397's section: the rerun with create files it and supersedes the refusal.

    P122's `## Acceptance` routes one clause to Outposts, so its three paragraphs hold one
    clause between them: the split partitions nothing and the section is offered whole,
    unblocked (GRPH-1938; the author chose this over clause-less pieces, GRPH-2404). What
    this pins is the exit: one item, not blocked, and nothing left on a refusal the frozen
    body could never answer. `test_a_refused_paragraph_section_is_resplit_...` pins the
    split itself, on the same shape with a clause per paragraph.
    """
    _no_embedder(monkeypatch)
    prd_id = _post(client, auth, "P122", _P122_BODY, approve=True)
    refused = _refused_first(monkeypatch, prd_id, _P122_TPS)
    dry = _decompose(prd_id, touchpoints=_P122_TPS)
    [p] = [p for p in dry["proposals"] if p["section"] == "Outposts"]
    assert p["supersedes"] == [refused.key]
    assert _NO_PIECE not in p["split_refused"] and _OLD_NO_PIECE not in p["blocker"]
    assert p["blocked"] is False and not p["sub_items"], (p["blocker"], p["sub_items"])
    out = _decompose(prd_id, create=True, touchpoints=_P122_TPS)
    assert [e["superseded"] for e in out["superseded"]] == [refused.key]
    rows = _rows(prd_id, "Outposts")
    [whole] = [r for r in rows if r.key != refused.key]
    assert whole.status != "blocked" and not whole.blocker, (whole.status, whole.blocker)
    assert whole.title == "Implement: Outposts", whole.title
    assert not [r for r in rows if r.status == "blocked"
                and "oversized section refused" in (r.blocker or "")]


def test_a_single_paragraph_section_is_offered_whole(client, auth, monkeypatch):
    """No second paragraph either: the section is offered whole, unblocked (GRPH-2459).

    Two clauses on one paragraph: there is something to partition but nothing the author
    wrote to cut it on, and a frozen body cannot be given a heading. The section is the
    smallest piece it has (`test_decompose_oversized_one_paragraph.py` pins the rest).
    """
    _no_embedder(monkeypatch)
    body = ("# One\n\n## Outposts\n\nHosts attach, lease clusters, show on a page, and"
            " their leases lapse.\n\n## Acceptance\n\n### Outposts\n- Hosts attach\n"
            "- Leases lapse\n")
    prd_id = _post(client, auth, "One", body)
    [p] = [p for p in _decompose(prd_id, touchpoints=_HOSTS_TPS)["proposals"]
           if p["section"] == "Outposts"]
    assert _NO_PIECE not in p["split_refused"], p["split_refused"]
    assert "offered whole" in p["split_refused"], p["split_refused"]
    assert p["oversized_reason"] == "touchpoint_areas 3 > 2"
    assert p["blocked"] is False, p["blocker"]
