"""GRPH-1279 — design set: open, preamble pinning, constraints, tier confirmation, stale, frozen."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app import errors
from app.hashing import content_hash
from app.models import CodeNode, DesignSet, Document, PlatformConfig, Project
from app.services import design_sets as ds_svc
from app.services import documents as docs
from app.services import prds as prd_svc
from tests.prd_approve import approve

# Each section carries its own acceptance list: a grill completes only on a body
# decompose can read acceptance from (GRPH-2219).
BODY = (
    "## Tokens\nUse the teal accent everywhere.\n\n### Acceptance\n- the accent is teal\n\n"
    "## Spacing\nEight point grid.\n\n### Acceptance\n- spacing snaps to the grid\n"
)
KEY = "key:alex"


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def pid(db):
    return db.scalars(select(Project.id)).first()


def _prd(db, pid, baselined=True, title="Screens", body=BODY):
    prd = prd_svc.create_prd(db, title=title, project_id=pid, body=body)
    if baselined:
        approve(db, prd)
    return prd


def _rebaseline(db, prd, body):
    prd_svc.request_rebaseline(db, prd, reason_type="correction", reason="x", requested_by="agent")
    prd_svc.update_prd(db, prd.id, body=body)
    approve(db, prd_svc.get_prd(db, prd.id))


def test_open_stores_the_baseline_hash_and_one_set_per_prd(db, pid):
    prd = _prd(db, pid)
    out = ds_svc.open_design(db, pid, prd.id)
    assert out["status"] == "open" and out["prd_baselined"] is True
    assert out["prd_hash"] == content_hash(prd_svc.baseline_of(db, prd.id).body)
    assert out["preamble_version"] == 0
    with pytest.raises(errors.Validation):
        ds_svc.open_design(db, pid, prd.id)


def test_unbaselined_prd_drafts_but_cannot_be_accepted(db, pid):
    prd = _prd(db, pid, baselined=False)
    out = ds_svc.open_design(db, pid, prd.id)
    assert out["prd_baselined"] is False and out["prd_hash"] == content_hash(prd.body)
    assert any("no baseline" in b for b in out["acceptance_blockers"])
    ds_svc.put_set_constraints(db, pid, out["id"], "Teal only.")  # drafting works


def test_preamble_pins_the_cited_baseline_and_is_stored_on_open(db, pid):
    base = _prd(db, pid, title="Visual system")
    pre = ds_svc.put_preamble(db, pid, "Be calm.", base.id, created_by=KEY)
    assert pre["preamble_version"] == 1
    assert pre["prd_hash"] == content_hash(prd_svc.baseline_of(db, base.id).body)
    out = ds_svc.open_design(db, pid, _prd(db, pid).id)
    assert out["preamble_version"] == 1 and out["preamble_hash"] == pre["prd_hash"]
    with pytest.raises(errors.Validation):  # no baseline on the cited PRD
        ds_svc.put_preamble(db, pid, "x", _prd(db, pid, baselined=False, title="d").id, created_by=KEY)


def test_preamble_edit_stales_the_set_and_its_prompts_stay_searchable(db, pid):
    base = _prd(db, pid, title="Visual system")
    ds_svc.put_preamble(db, pid, "Be calm.", base.id, created_by=KEY)
    out = ds_svc.open_design(db, pid, _prd(db, pid).id)
    ds_svc.put_set_constraints(db, pid, out["id"], "Teal Tokens; Spacing on a grid.",
                               screens=[{"screen": "home"}])
    # A prompt row of an approved-to-build set: search with include_design returns it.
    prompt = Document(id="DOC-p1", project_id=pid, kind="design_prompt", set_id=out["id"],
                      screen="home", version=1, status="active", content_hash="h",
                      governing=True, accepted=True)
    docs._chunk(prompt, "## Tokens\nzebra\n\n## Spacing\nfine")
    db.add(prompt)
    db.commit()
    assert docs.search_docs(db, pid, "zebra", include_design=True)["results"][0]["status"] == "approved"
    ds_svc.put_preamble(db, pid, "Be bold.", base.id, created_by=KEY)
    got = ds_svc.get_design_set(db, pid, out["id"])
    assert got["status"] == "stale" and got["stale_reason"] == "preamble"
    hit = docs.search_docs(db, pid, "zebra", include_design=True)["results"][0]
    assert hit["status"] == "stale" and hit["stale_reason"] == "preamble"
    assert docs.search_docs(db, pid, "zebra")["results"] == []
    with pytest.raises(errors.Validation):  # a stale set is the existing set
        ds_svc.open_design(db, pid, out["prd_id"])


def test_prd_baseline_change_stales_the_set_and_names_the_hash(db, pid):
    prd = _prd(db, pid)
    out = ds_svc.open_design(db, pid, prd.id)
    _rebaseline(db, prd, BODY.replace("Eight point grid.", "Four point grid."))
    got = ds_svc.get_design_set(db, pid, out["id"])
    assert got["status"] == "stale" and got["stale_reason"] == "prd_baseline"
    moved = got["stale_detail"]["prd_baseline"]
    assert moved["was"] == out["prd_hash"] and moved["now"] != moved["was"]


def test_rebaselining_the_preamble_cited_prd_stales_sets_on_other_prds(db, pid):
    base = _prd(db, pid, title="Visual system")
    pre = ds_svc.put_preamble(db, pid, "Be calm.", base.id, created_by=KEY)
    out = ds_svc.open_design(db, pid, _prd(db, pid).id)
    _rebaseline(db, base, BODY.replace("teal", "amber"))
    got = ds_svc.get_design_set(db, pid, out["id"])
    assert got["status"] == "stale" and got["stale_reason"] == "prd_baseline"
    moved = got["stale_detail"]["prd_baseline"]
    assert moved["prd_id"] == base.id and moved["was"] == pre["prd_hash"]
    assert moved["now"] == content_hash(prd_svc.baseline_of(db, base.id).body) != moved["was"]
    # Re-pinning a fresh preamble against the new baseline and revising clears it.
    ds_svc.put_preamble(db, pid, "Be calm.", base.id, created_by=KEY)
    assert ds_svc.put_set_constraints(db, pid, out["id"], "Teal only.")["status"] == "open"


def test_open_against_a_preamble_citing_a_superseded_baseline_is_stale_at_once(db, pid):
    base = _prd(db, pid, title="Visual system")
    pre = ds_svc.put_preamble(db, pid, "Be calm.", base.id, created_by=KEY)
    _rebaseline(db, base, BODY.replace("teal", "amber"))
    out = ds_svc.open_design(db, pid, _prd(db, pid).id)
    assert out["status"] == "stale" and out["stale_reason"] == "prd_baseline"
    assert out["stale_detail"]["prd_baseline"]["prd_id"] == base.id
    assert out["stale_detail"]["prd_baseline"]["was"] == pre["prd_hash"]
    assert out["acceptance_blockers"]
    # An unrelated rebaseline does not change what the set already says.
    _rebaseline(db, _prd(db, pid, title="Unrelated"), BODY.replace("grid", "lattice"))
    got = ds_svc.get_design_set(db, pid, out["id"])
    assert got["status"] == "stale" and got["stale_reason"] == "prd_baseline"


def test_revising_does_not_clear_a_superseded_preamble_cite(db, pid):
    base = _prd(db, pid, title="Visual system")
    ds_svc.put_preamble(db, pid, "Be calm.", base.id, created_by=KEY)
    out = ds_svc.open_design(db, pid, _prd(db, pid).id)
    _rebaseline(db, base, BODY.replace("teal", "amber"))
    again = ds_svc.put_set_constraints(db, pid, out["id"], "Teal only.")
    assert again["status"] == "stale" and again["stale_reason"] == "prd_baseline"
    assert again["acceptance_blockers"]
    _rebaseline(db, _prd(db, pid, title="Unrelated"), BODY.replace("grid", "lattice"))
    assert ds_svc.get_design_set(db, pid, out["id"])["stale_reason"] == "prd_baseline"
    # Re-putting the preamble against the new baseline is what clears it.
    ds_svc.put_preamble(db, pid, "Be calm.", base.id, created_by=KEY)
    assert ds_svc.put_set_constraints(db, pid, out["id"], "Teal only.")["status"] == "open"


def test_first_preamble_stales_a_set_opened_without_one(db, pid):
    out = ds_svc.open_design(db, pid, _prd(db, pid).id)
    assert out["preamble_version"] == 0
    ds_svc.put_preamble(db, pid, "Be calm.", _prd(db, pid, title="Visual system").id, created_by=KEY)
    got = ds_svc.get_design_set(db, pid, out["id"])
    assert got["status"] == "stale" and got["stale_reason"] == "preamble"
    assert got["stale_detail"]["preamble"]["was"] == ""


def test_revising_a_stale_set_repins_it(db, pid):
    prd = _prd(db, pid)
    out = ds_svc.open_design(db, pid, prd.id)
    _rebaseline(db, prd, BODY.replace("Eight point grid.", "Four point grid."))
    again = ds_svc.put_set_constraints(db, pid, out["id"], "Teal only.", sections=["Tokens"])
    assert again["status"] == "open" and again["prd_hash"] != out["prd_hash"]
    assert again["constraints_hash"] == content_hash("Teal only.")
    assert again["constraints_accepted"] is False and again["sections"] == ["Tokens"]


def test_tier_proposal_is_a_suggestion_until_confirmed(db, pid):
    prd = _prd(db, pid)
    out = ds_svc.open_design(db, pid, prd.id)
    db.add(CodeNode(id="cn_r1", project_id=pid, path="/home", kind="file"))
    db.commit()
    ds_svc.put_set_constraints(db, pid, out["id"], "c", screens=[
        {"screen": "home", "routes": ["/home"]},
        {"screen": "mix", "routes": ["/home", "/nope"]},
        {"screen": "none", "routes": ["/nope"]}])
    got = {s["screen"]: s for s in ds_svc.get_design_set(db, pid, out["id"])["screens"]}
    assert [got[k]["tier_proposal"] for k in ("home", "mix", "none")] == ["BACKED", "HALF", "UNBACKED"]
    assert got["home"]["tier"] == "UNBACKED" and got["home"]["tier_confirmed"] is False
    done = ds_svc.confirm_tier(db, pid, out["id"], "home", "BACKED", "route exists")
    home = next(s for s in done["screens"] if s["screen"] == "home")
    assert home["tier"] == "BACKED" and home["tier_confirmed"] and home["tier_note"] == "route exists"
    with pytest.raises(errors.Validation):
        ds_svc.confirm_tier(db, pid, out["id"], "home", "BACKED", "  ")
    with pytest.raises(errors.Validation):
        ds_svc.confirm_tier(db, pid, out["id"], "home", "GOLD", "x")


def test_graph_never_pushed_or_sync_graph_off_proposes_unbacked(db, pid):
    assert ds_svc.propose_tier(db, pid, ["/x"])[0] == "UNBACKED"
    db.add(CodeNode(id="cn_r2", project_id=pid, path="/x", kind="file"))
    db.commit()
    assert ds_svc.propose_tier(db, pid, ["/x"])[0] == "BACKED"
    cfg = db.get(PlatformConfig, pid) or PlatformConfig(project_id=pid)
    cfg.sync_graph = False
    db.add(cfg)
    db.commit()
    assert ds_svc.propose_tier(db, pid, ["/x"])[0] == "UNBACKED"


def test_closed_prd_freezes_the_set_and_refuses_writes(db, pid):
    prd = _prd(db, pid)
    out = ds_svc.open_design(db, pid, prd.id)
    ds_svc.confirm_tier(db, pid, out["id"], "home", "HALF", "partly")
    dispositions = [{"section": s, "disposition": "deferred", "reason": "n/a"}
                    for s in prd_svc.dropped_intent(db, prd)]
    prd_svc.close_prd(db, prd, dispositions=dispositions, closed_by="user:1")
    assert db.get(DesignSet, out["id"]).status == "frozen"
    assert ds_svc.get_design_set(db, pid, out["id"])["screens"]  # still readable
    with pytest.raises(errors.Validation):
        ds_svc.put_set_constraints(db, pid, out["id"], "x")
    with pytest.raises(errors.Validation):
        ds_svc.confirm_tier(db, pid, out["id"], "home", "BACKED", "x")
    with pytest.raises(errors.Validation):
        ds_svc.open_design(db, pid, prd.id)


def test_mcp_round_trip(client, auth, db, pid):
    from tests.test_documents import _mcp

    base = _prd(db, pid, title="Visual system")
    prd = _prd(db, pid)
    key = client.post("/api/api-keys", json={"name": "ds-e2e"}, headers=auth).json()["plaintext"]
    h = {"X-API-Key": key}

    def call(name, args, n):
        r = _mcp(client, h, name, {**args, "project_id": pid}, n)
        assert "error" not in r.json(), r.text
        return r.json()["result"]["structuredContent"]

    call("put_preamble", {"body": "Calm.", "cites_prd_id": base.id}, 1)
    opened = call("open_design", {"prd_id": prd.id}, 2)
    assert opened["preamble_version"] == 1
    call("put_set_constraints", {"design_set_id": opened["id"], "body": "Teal.",
                                  "screens": [{"screen": "home", "routes": ["/home"]}]}, 3)
    got = call("confirm_tier", {"design_set_id": opened["id"], "screen": "home",
                                 "tier": "UNBACKED", "note": "no route yet"}, 4)
    assert got["screens"][0]["tier_confirmed"] is True
    assert call("get_design_set", {"design_set_id": opened["id"]}, 5)["status"] == "open"


def _org(db, org_id="org-a"):
    from app.models import Organization

    db.add(Organization(id=org_id, name=org_id))
    db.commit()
    return org_id


def _other_project(db, org_id=None):
    db.add(Project(id="console", name="Console", tag="GBC", org_id=org_id))
    db.commit()
    return "console"


def test_preamble_cites_a_baselined_prd_in_another_project_and_follows_its_baseline(db, pid):
    org = _org(db)
    db.get(Project, pid).org_id = org
    db.commit()
    other = _other_project(db, org)
    base = _prd(db, pid, title="Visual system")
    pre = ds_svc.put_preamble(db, other, "Be calm.", base.id, created_by=KEY)
    assert pre["cites_prd_id"] == base.id
    assert pre["prd_hash"] == content_hash(prd_svc.baseline_of(db, base.id).body)
    out = ds_svc.open_design(db, other, _prd(db, other).id)
    _rebaseline(db, base, BODY.replace("teal", "amber"))
    got = ds_svc.get_design_set(db, other, out["id"])
    assert got["status"] == "stale" and got["stale_reason"] == "prd_baseline"


def test_cross_project_cite_still_needs_a_baseline(db, pid):
    org = _org(db)
    db.get(Project, pid).org_id = org
    db.commit()
    other = _other_project(db, org)
    with pytest.raises(errors.Validation):
        ds_svc.put_preamble(db, other, "x", _prd(db, pid, baselined=False, title="d").id,
                            created_by=KEY)


def test_cross_project_cite_is_refused_across_orgs_and_between_orgless_projects(db, pid):
    # Two orgless projects are not one tenant: no org means no cross-project layer.
    assert db.get(Project, pid).org_id is None
    other = _other_project(db)
    with pytest.raises(errors.NotFound) as orgless:
        ds_svc.put_preamble(db, other, "x", _prd(db, pid, title="e").id, created_by=KEY)
    # Different orgs: refused, with the same message a missing PRD gets (no existence oracle).
    db.get(Project, pid).org_id = _org(db, "org-x")
    db.get(Project, other).org_id = _org(db, "org-y")
    db.commit()
    with pytest.raises(errors.NotFound) as cross:
        ds_svc.put_preamble(db, other, "x", _prd(db, pid, title="f").id, created_by=KEY)
    with pytest.raises(errors.NotFound) as missing:
        ds_svc.put_preamble(db, other, "x", "GRPH-P9999", created_by=KEY)
    def stem(e):
        return str(e.value).rsplit(":", 1)[0]

    assert stem(cross) == stem(missing) == stem(orgless)


def _two_screens(db, pid):
    prd = _prd(db, pid)
    out = ds_svc.open_design(db, pid, prd.id)
    ds_svc.put_set_constraints(db, pid, out["id"], "Shared constraints.", screens=[
        {"screen": "home", "brief": "HOMEBRIEF"}, {"screen": "cart", "brief": "CARTBRIEF"}])
    for s in ("home", "cart"):
        ds_svc.confirm_tier(db, pid, out["id"], s, "UNBACKED", "none")
    db.get(DesignSet, out["id"]).constraints_accepted = True
    db.commit()
    return prd, out["id"]


def test_prompt_carries_only_its_own_brief_and_the_rendered_prd_key(db, pid):
    prd, sid = _two_screens(db, pid)
    got = {s["screen"]: s["brief"] for s in ds_svc.get_design_set(db, pid, sid)["screens"]}
    assert got == {"home": "HOMEBRIEF", "cart": "CARTBRIEF"}
    ds_svc.compile_prompts(db, pid, sid, actor="agent:C")
    texts = {d.screen: "\n".join(c.text for c in d.chunks)
             for d in db.scalars(select(Document).where(Document.kind == "design_prompt"))}
    assert "HOMEBRIEF" in texts["home"] and "CARTBRIEF" not in texts["home"]
    assert "Shared constraints." in texts["home"] and "Shared constraints." in texts["cart"]
    assert f"{prd.key} " in texts["home"]


def test_accept_prompts_is_all_or_nothing_and_compiler_may_relay(db, pid):
    from app.models import DesignAcceptance

    _, sid = _two_screens(db, pid)
    out = ds_svc.compile_prompts(db, pid, sid, actor="agent:C")["prompts"]
    hashes = {p["screen"]: p["prompt_hash"] for p in out}
    bad = [{"screen": "home", "prompt_hash": hashes["home"]},
           {"screen": "cart", "prompt_hash": "nope"}]
    with pytest.raises(errors.Validation):
        ds_svc.accept_prompts(db, pid, sid, bad, "agent:C", "dana")
    assert db.scalars(select(DesignAcceptance)).first() is None
    with pytest.raises(errors.Validation, match="compiler"):
        ds_svc.accept_prompts(db, pid, sid, [{"screen": "home", "prompt_hash": hashes["home"]}],
                              "agent:D", "agent:C")
    good = [{"screen": k, "prompt_hash": v} for k, v in hashes.items()]
    res = ds_svc.accept_prompts(db, pid, sid, good, "agent:C", "dana")
    assert len(res["accepted"]) == 2
    rows = list(db.scalars(select(DesignAcceptance)))
    assert sorted(r.screen for r in rows) == ["cart", "home"] and {r.person for r in rows} == {"dana"}


def test_screen_without_routes_has_empty_proposal(db, pid):
    _, sid = _two_screens(db, pid)
    for s in ds_svc.get_design_set(db, pid, sid)["screens"]:
        assert s["tier_proposal"] == "" and s["tier_proposal_basis"] == ""


# ---- A stored PRD id two projects hold (GRPH-2830) -------------------------------------------
#
# A stored id is unique per project only (GRPH-2537). `get_prd(db, id)` then names nobody and
# `baseline_of(db, id)` returns the newest baseline of either, so the other project is always
# baselined last here: an id-only read answers with ITS rows.

SID = "PRD-9002"  # not a display key, so once shared the bare id names nobody
OURS, THEIRS = "core", "other-holder"
THEIR_BODY = "## Platypus\nIt swims.\n\n### Acceptance\n- it swims\n"


def _held(db, project_id, body):
    from app.models import Prd

    prd = Prd(id=SID, number=9100, project_id=project_id, title="Shared", status="approved",
              version="v0.1", body=body, linked=[])
    db.add(prd)
    db.commit()
    prd_svc.freeze_baseline(db, prd)
    return prd


@pytest.fixture()
def shared(db):
    """Ours, then theirs: two baselined PRDs on one stored id, theirs the newest baseline."""
    from app.models import GrillTurn

    ours = _held(db, OURS, BODY)
    db.add(Project(id=THEIRS, name="Other holder", tag="OTHR"))
    db.commit()
    theirs = _held(db, THEIRS, THEIR_BODY)
    db.add_all([
        GrillTurn(prd_id=SID, project_id=OURS, seq=1, role="user", text="Ours."),
        GrillTurn(prd_id=SID, project_id=THEIRS, seq=1, role="agent", text="Their question?"),
        GrillTurn(prd_id=SID, project_id=THEIRS, seq=2, role="user", text="Theirs."),
    ])
    db.commit()
    assert prd_svc.get_prd(db, SID) is None, "the id is not shared; nothing to prove"
    assert prd_svc.baseline_of(db, SID).project_id == THEIRS, "theirs must be the newest"
    return ours, theirs


def _move(db, prd, how):
    if how == "invalidate":
        prd_svc.invalidate_approval(db, prd, reason="the standard was wrong")
        return
    prd.body = prd.body.replace("- ", "- now ", 1)
    db.commit()
    prd_svc.freeze_baseline(db, prd)


def test_constraints_pin_the_sets_own_baseline_when_the_stored_id_is_shared(db, shared):
    ours, theirs = shared
    opened = ds_svc.open_design(db, OURS, SID)
    assert opened["prd_baselined"] is True and opened["prd_hash"] == content_hash(BODY)
    out = ds_svc.put_set_constraints(db, OURS, opened["id"], "Teal Tokens; Spacing on a grid.",
                                     screens=[{"screen": "home"}])
    assert out["status"] == "open" and out["prd_hash"] == content_hash(BODY)
    assert out["prd_hash"] != content_hash(THEIR_BODY)
    # Compiling reads the same PRD: the prompt carries our text and none of theirs.
    prompt = ds_svc.compile_prompts(db, OURS, opened["id"], actor="agent")["prompts"][0]
    doc = db.get(Document, prompt["document_id"])
    text = "\n".join(f"{c.heading}\n{c.text}" for c in doc.chunks)
    assert prompt["acceptable"] is True and doc.prd_hash == content_hash(BODY)
    assert "teal accent" in text and "Platypus" not in text


@pytest.mark.parametrize("how", ["rebaseline", "invalidate"])
@pytest.mark.parametrize("mover", [OURS, THEIRS])
def test_a_baseline_move_stales_only_the_movers_own_set(db, shared, mover, how):
    prds = dict(zip((OURS, THEIRS), shared))
    sets = {p: ds_svc.open_design(db, p, SID) for p in (OURS, THEIRS)}
    for p in sets:  # each pins its own baseline before anything moves
        assert sets[p]["prd_hash"] == content_hash(prds[p].body)
    still = OURS if mover == THEIRS else THEIRS

    _move(db, prds[mover], how)

    moved = ds_svc.get_design_set(db, mover, sets[mover]["id"])
    assert moved["status"] == "stale" and moved["stale_reason"] == "prd_baseline"
    detail = moved["stale_detail"]["prd_baseline"]
    assert detail["was"] == sets[mover]["prd_hash"]
    assert detail["now"] == ("" if how == "invalidate" else content_hash(prds[mover].body))
    assert ds_svc.get_design_set(db, still, sets[still]["id"]) == sets[still]


def test_open_is_not_refused_for_a_set_another_project_holds_on_the_stored_id(db, shared):
    theirs = ds_svc.open_design(db, THEIRS, SID)
    ours = ds_svc.open_design(db, OURS, SID)
    assert ours["id"] != theirs["id"] and ours["project_id"] == OURS
    with pytest.raises(errors.Validation, match=ours["id"]):  # still one set per PRD
        ds_svc.open_design(db, OURS, SID)
    # Ours is the newer set. Their external artifact still lands on theirs, and reads back
    # from theirs alone.
    ds_svc.register_external_artifact(
        db, THEIRS, SID, "https://design.test/f", {"Tokens": ["Home"]})
    assert ds_svc.get_design_set(db, OURS, ours["id"])["external_artifact"] is None
    assert ds_svc.named_design(db, SID, "Tokens", "", project_id=THEIRS)["pages"] == ["Home"]
    assert ds_svc.named_design(db, SID, "Tokens", "", project_id=OURS) is None


def test_decompose_takes_neither_gate_nor_pages_from_another_holders_set(db, shared):
    ours, _theirs = shared
    theirs_set = ds_svc.open_design(db, THEIRS, SID)
    ds_svc.put_set_constraints(db, THEIRS, theirs_set["id"], "Constraints.", sections=["Tokens"])
    ds_svc.register_external_artifact(
        db, THEIRS, SID, "https://design.test/theirs",
        {"Spacing": ["Grid page"], "Goals": ["Mood page"]})
    # A section that talks about a UI and names no page, and one that is not build work.
    ours.body = BODY.replace("Eight point grid.", "The UI snaps to an eight point grid.") \
        + "\n## Goals\nBe calm.\n"
    db.commit()
    out = prd_svc.decompose(db, ours)
    rows = {p["section"]: p for p in out["proposals"]}
    assert set(rows) == {"Tokens", "Spacing"}
    told = str(rows)
    assert theirs_set["id"] not in told and "design.test/theirs" not in told
    assert not any("design" in (r.get("blocker") or "") for r in rows.values())
    # Their pages for our headings are not ours: the UI mention is still without a design.
    assert out["ui_without_design"] == ["Spacing"] and out["ui_skipped"] == []


def test_closing_a_prd_freezes_only_its_own_projects_set(db, shared):
    ours, _theirs = shared
    sets = {p: ds_svc.open_design(db, p, SID) for p in (OURS, THEIRS)}
    dispositions = [{"section": s, "disposition": "deferred", "reason": "n/a"}
                    for s in prd_svc.dropped_intent(db, ours)]
    prd_svc.close_prd(db, ours, dispositions=dispositions, closed_by="user:1")
    assert db.get(DesignSet, sets[OURS]["id"]).status == "frozen"
    assert db.get(DesignSet, sets[THEIRS]["id"]).status == "open"


def test_a_stale_set_blocks_and_a_rebaseline_request_withdraws_only_its_own_project(db, shared):
    from app.models import DesignFinding, Item

    ours, theirs = shared
    sets = {p: ds_svc.open_design(db, p, SID) for p in (OURS, THEIRS)}
    for n, p in enumerate((OURS, THEIRS)):
        ds_svc.put_set_constraints(db, p, sets[p]["id"], "Constraints.",
                                   screens=[{"screen": "home"}])
        db.add(Document(id=f"DOC-rev{n}", project_id=p, kind="design_review", set_id=sets[p]["id"],
                        screen="", version=1, status="active", content_hash="h", governing=True))
        db.add(Item(id=f"IT-98{n}", number=9800 + n, title="Build", project_id=p, prd_id=SID,
                    status="next", description=f"{ds_svc.REVISION_MARK}DOC-rev{1 - n}"))
        heading = "Tokens" if p == OURS else "Platypus"
        ds_svc.file_finding(db, p, sets[p]["id"], "home", "spec_gap",
                            f"{heading} says nothing about dark mode", actor="agent")
    db.commit()
    # Each item cites the OTHER project's revision id: by PRD id alone, our stale set blocks it.
    _move(db, ours, "rebaseline")
    assert db.get(Item, "IT-981").status == "next"

    prd_svc.request_rebaseline(db, theirs, reason_type="correction", reason="x",
                               requested_by="agent")
    status = {db.get(DesignSet, f.design_set_id).project_id: f.status
              for f in db.scalars(select(DesignFinding))}
    assert status == {OURS: "open", THEIRS: "withdrawn"}


def test_ungating_a_section_releases_only_its_own_projects_items(db, shared):
    from app.models import Item

    ours_set = ds_svc.open_design(db, OURS, SID)
    ds_svc.put_set_constraints(db, OURS, ours_set["id"], "Constraints.", sections=["Tokens"])
    for n, p in enumerate((OURS, THEIRS)):
        db.add(Item(id=f"IT-99{n}", number=9900 + n, title="Build", project_id=p, prd_id=SID,
                    prd_section="Tokens", status="blocked", blocker="design: no design set"))
    db.commit()
    ds_svc.put_set_constraints(db, OURS, ours_set["id"], "Constraints.", sections=[])
    assert (db.get(Item, "IT-990").status, db.get(Item, "IT-991").status) == ("backlog", "blocked")


def test_a_preamble_follows_the_baseline_of_the_holder_it_cited(db, shared):
    ours, theirs = shared
    ds_svc.put_preamble(db, OURS, "Be calm.", SID, created_by=KEY)
    plain = prd_svc.create_prd(db, title="Screens", project_id=OURS, body=BODY)
    out = ds_svc.open_design(db, OURS, plain.id)
    assert out["status"] == "open" and out["preamble_hash"] == content_hash(BODY)
    _move(db, theirs, "rebaseline")  # the other holder's baseline is not the one cited
    assert ds_svc.get_design_set(db, OURS, out["id"])["status"] == "open"
    _move(db, ours, "rebaseline")
    got = ds_svc.get_design_set(db, OURS, out["id"])
    assert got["status"] == "stale"
    assert got["stale_detail"]["prd_baseline"]["now"] == content_hash(ours.body)


def test_the_baseline_and_grill_routes_answer_for_the_requested_project(client, auth, db, shared):
    from app.models import GrillDimension

    ours, theirs = shared
    api = f"/api/prds/{ours.key}"
    assert ours.key != SID and prd_svc.get_prd(db, ours.key).project_id == OURS

    base = client.get(f"{api}/baseline", headers=auth)
    assert base.status_code == 200, base.text
    assert base.json()["body"] == BODY
    chain = client.get(f"{api}/baselines", headers=auth).json()
    assert [v["body"] for v in chain] == [BODY]

    grill = client.get(f"{api}/grill", headers=auth).json()
    assert [t["text"] for t in grill["turns"]] == ["Ours."]
    assert (grill["questions"], grill["answers"]) == (0, 1)

    # Their verdict on the same dimension: by id alone the deferral is written onto it.
    db.add(GrillDimension(prd_id=SID, project_id=THEIRS, dimension="contracts",
                          outcome="resolved"))
    db.commit()
    deferred = client.post(f"{api}/grill/defer", headers=auth,
                           json={"dimension": "contracts", "reason": "later"})
    assert deferred.status_code == 200, deferred.text
    assert [t["text"] for t in deferred.json()["turns"]] == ["Ours."]
    assert deferred.json()["dimensions"]["contracts"]["outcome"] == "deferred"
    db.expire_all()
    rows = db.scalars(select(GrillDimension).where(GrillDimension.prd_id == SID)).all()
    assert {(r.project_id, r.dimension, r.outcome) for r in rows} == {
        (OURS, "contracts", "deferred"), (THEIRS, "contracts", "resolved")}


def test_other_readers_of_a_shared_stored_id_report_the_prds_own_baseline(db, shared):
    from app.models import Item
    from app.services import items as items_svc
    from app.services import project_sync_payload as payload
    from app.services import publication_tree
    from app.services import specs as spec_svc

    ours, theirs = shared
    _move(db, theirs, "rebaseline")  # theirs is now v2.0; ours stays v1.0
    mine = prd_svc.baseline_of(db, SID, project_id=OURS)
    assert mine.version != prd_svc.baseline_of(db, SID, project_id=THEIRS).version
    ours_set = ds_svc.open_design(db, OURS, SID)
    ds_svc.open_design(db, THEIRS, SID)  # the newer set, on the same stored id

    facts = spec_svc.prd_facts(db, OURS, SID)
    assert facts["baseline_hash"] == content_hash(BODY)
    assert facts["design_set"]["id"] == ours_set["id"]
    row = next(r for r in spec_svc.library(db, OURS)["prds"] if r["id"] == ours.key)
    assert row["baseline_hash"] == content_hash(BODY)

    item = Item(id="IT-9700", number=9700, title="Build", project_id=OURS, prd_id=SID,
                status="in_progress")
    db.add(item)
    db.commit()
    items_svc.stamp_baseline_at_start(db, item)
    assert item.baseline_at_claim == mine.version

    spec = next(s for s in publication_tree.load_earned(db).specs
                if (s.project_id, s.prd_id) == (OURS, SID))
    assert spec.baseline_hash == content_hash(BODY) and spec.version == mine.version

    body = payload._prd_body(db, ours)
    assert body["baseline_hash"] == prd_svc.body_hash(BODY)
    assert (body["grill_state"]["questions"], body["grill_state"]["answers"]) == (0, 1)
