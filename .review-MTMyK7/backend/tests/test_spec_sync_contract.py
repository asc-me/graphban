"""GRPH-2530: spec sync, protocol 2 — the client against a fake that enforces the contract.

The contract is graphban-control ``docs/spec-sync-contract.md`` (protocol 2, PR #614). The fake
answers in the contract's shapes; a box-chosen shape the console would refuse is refused here
(GRPH-1842, GRPH-1927 passed against box-shaped fakes and never worked against the console).
"""
import json

import httpx
import pytest

from app.db import SessionLocal
from app.models import SyncLink
from app.security import secrets
from app.services import project_sync_client as psc
from tests.project_sync_fake import FakeConsole

CONSOLE = "https://console.example"
ADA = "gb_dep_SPEC_ADA_TOKEN_MUST_NOT_LEAK_51c0"
BEA = "gb_dep_SPEC_BEA_TOKEN_MUST_NOT_LEAK_7d22"
STRANGER = "gb_dep_SPEC_STRANGER_TOKEN_0e9f"
PROJECT = "cp_spec_1"
BOARD = "kind: board\nid: BOARD-1\ntitle: Launch\nstate: open\n"


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def fake():
    console = FakeConsole()
    console.add_deployment(ADA, engineer="eng-ada", label="Ada")
    console.add_deployment(BEA, engineer="eng-bea", label="Bea")
    console.add_deployment(STRANGER, engineer="eng-sam", label="Sam")
    console.specs.reach(PROJECT, ADA, BEA)
    return console


def _link(db, token):
    row = db.get(SyncLink, "instance")
    if row is None:
        row = SyncLink(id="instance", console_url=CONSOLE, cloud_url=CONSOLE)
        db.add(row)
    row.token_enc = secrets.encrypt(token)
    db.commit()


@pytest.fixture()
def ada(db):
    _link(db, ADA)


def _push(db, fake, doc_id="PRD-1", *, body="## Problem\nx\n", parent=None, **kw):
    base = kw.pop("base_hash", None) or psc.derive_base_hash(body, parent)
    return psc.push_spec(db, project=PROJECT, doc_id=doc_id, base_hash=base,
                         parent_hash=parent, body=body, transport=fake.transport(), **kw)


def _raw(fake, method, path, *, body=None, token=ADA, protocol="2", params=None):
    headers = {"Authorization": f"Bearer {token}", "X-Cloud-Project": PROJECT}
    if protocol:
        headers["X-Spec-Protocol"] = protocol
    with httpx.Client(transport=fake.transport()) as c:
        return c.request(method, f"{CONSOLE}{path}", headers=headers, json=body, params=params)


# ---- section 2: the marker ------------------------------------------------------------------

def test_every_call_sends_the_marker_and_the_answer_carries_it(db, fake, ada):
    result = _push(db, fake)
    assert result.status == "ok" and result.served is True
    sent = fake.requests[-1]["headers"]
    assert sent["x-spec-protocol"] == "2"
    assert sent["x-cloud-project"] == PROJECT


def test_a_console_without_the_marker_is_not_served_and_never_a_refusal(db, fake, ada):
    fake.specs.served = False
    result = psc.pull_specs(db, project=PROJECT, transport=fake.transport())
    assert (result.status, result.served, result.reason) == ("unknown", False, psc.SPEC_NOT_SERVED)


def test_a_protocol_2_auth_refusal_still_carries_the_marker(db, fake, ada):
    fake.revoke(ADA)
    result = psc.pull_specs(db, project=PROJECT, transport=fake.transport())
    assert (result.status, result.served, result.reason) == ("refused", True, "token_revoked")


def test_a_project_the_token_does_not_reach_is_no_project_access(db, fake):
    _link(db, STRANGER)
    result = psc.pull_specs(db, project=PROJECT, transport=fake.transport())
    assert (result.status, result.reason) == ("refused", "no_project_access")


# ---- section 4 / 5: hashes and push ---------------------------------------------------------

def test_push_requires_parent_hash_to_be_said():
    with pytest.raises(TypeError):
        psc.push_spec(None, project=PROJECT, doc_id="PRD-1", base_hash="h", body="x")


def test_every_push_carries_base_hash_and_parent_hash(db, fake, ada):
    first = _push(db, fake)
    second = _push(db, fake, body="## Problem\ny\n", parent=first.base_hash)
    sent = [json.loads(r) for r in fake.specs.bodies[-2:]]
    assert [(b["base_hash"], b["parent_hash"]) for b in sent] == \
        [(first.base_hash, None), (second.base_hash, first.base_hash)]
    assert second.status == "ok" and second.stored is True
    versions = fake.specs.spec(PROJECT, "PRD-1").versions
    assert versions[0].parent_hash is None
    assert versions[1].parent_hash == first.base_hash
    assert versions[1].base_hash == second.base_hash != first.base_hash


def test_a_restore_of_earlier_text_is_a_new_version_because_parent_is_mixed_in(db, fake, ada):
    v1 = _push(db, fake, body="A")
    v2 = _push(db, fake, body="B", parent=v1.base_hash)
    v3 = _push(db, fake, body="A", parent=v2.base_hash)
    assert v3.stored is True and v3.base_hash != v1.base_hash
    assert len(fake.specs.spec(PROJECT, "PRD-1").versions) == 3


def test_a_repeat_answers_stored_false(db, fake, ada):
    assert _push(db, fake).stored is True
    again = _push(db, fake)
    assert (again.status, again.stored, again.doc_id) == ("ok", False, "PRD-1")


def test_a_clash_at_link_time_is_renumbered_and_a_repeat_answers_the_same_id(db, fake, ada):
    _push(db, fake, body="ada's")
    _link(db, BEA)
    clash = _push(db, fake, body="bea's")
    assert (clash.status, clash.doc_id, clash.was, clash.renumbered, clash.stored) == \
        ("ok", "PRD-2", "PRD-1", True, True)
    again = _push(db, fake, body="bea's")
    assert (again.doc_id, again.was, again.renumbered, again.stored) == \
        ("PRD-2", "PRD-1", True, False)
    assert fake.specs.renumberings[0]["was"] == "PRD-1"


def test_a_parent_the_console_does_not_hold_is_unknown_parent(db, fake, ada):
    assert _push(db, fake, "PRD-9", parent="never").reason == "unknown_parent"
    _push(db, fake)
    assert _push(db, fake, body="z", parent="never").reason == "unknown_parent"


def test_behind_is_judged_on_parent_hash_and_recorded_without_the_body(db, fake, ada):
    v1 = _push(db, fake, body="## A\n1\n")
    v2 = _push(db, fake, body="## A\n2\n", parent=v1.base_hash)
    _link(db, BEA)
    behind = _push(db, fake, body="## B\nmine\n", parent=v1.base_hash)
    assert (behind.status, behind.reason, behind.current_hash) == \
        ("refused", "stale_base_hash", v2.base_hash)
    assert len(fake.specs.spec(PROJECT, "PRD-1").versions) == 2
    record = fake.specs.stale_refusals[-1]
    assert record["behind"] == v1.base_hash and record["landed"] is False
    assert "body" not in record
    retry = _push(db, fake, body="## A\n2\n## B\nmine\n", parent=behind.current_hash)
    assert retry.stored is True
    assert fake.specs.stale_refusals[-1]["landed"] is True


# ---- box-chosen shapes the console refuses --------------------------------------------------

@pytest.mark.parametrize("body,field", [
    ({"doc_id": "PRD-1", "prd_id": "PRD-2", "base_hash": "h", "body": "x"}, "doc_id"),
    ({"base_hash": "h", "body": "x"}, "doc_id"),
    ({"doc_id": "PRD-1", "body": "x"}, "base_hash"),
    ({"doc_id": "PRD-1", "base_hash": "h"}, "body"),
    ({"doc_id": "PRD-1", "base_hash": "h", "body": "x", "body_markdown": "y"}, "body"),
    ({"doc_id": "BOARD-1", "kind": "board", "base_hash": "h", "body": BOARD}, "format"),
    ({"doc_id": "BOARD-1", "kind": "board", "format": "yaml", "base_hash": "h",
      "body": "kind: board\nid: BOARD-1\ntitle: t\n"}, "state"),
    ({"doc_id": "PRD-1", "kind": "spec", "base_hash": "h", "body": "x"}, "kind"),
    ({"doc_id": "PRD-1", "kind": "prd", "format": "yaml", "base_hash": "h", "body": "x"},
     "format"),
])
def test_a_bad_field_is_422_naming_it(fake, body, field):
    resp = _raw(fake, "POST", "/api/sync/specs", body=body)
    assert resp.status_code == 422
    assert resp.json()["field"] == field
    assert resp.headers["x-spec-protocol"] == "2"


def test_the_protocol_1_names_are_accepted(fake):
    resp = _raw(fake, "POST", "/api/sync/specs",
                body={"prd_id": "PRD-1", "base_hash": "h1", "body_markdown": "x"})
    assert resp.status_code == 200
    assert resp.json() == {"doc_id": "PRD-1", "prd_id": "PRD-1", "base_hash": "h1",
                           "stored": True}


def test_a_singleton_under_another_id_or_a_second_one_is_singleton_exists(db, fake, ada):
    first = _push(db, fake, "INTENT", kind="intent", body="why")
    assert first.stored is True
    other = _push(db, fake, "INTENT-2", kind="intent", body="why 2")
    assert (other.reason, other.doc_id) == ("singleton_exists", "INTENT")
    second = _push(db, fake, "INTENT", kind="intent", body="another why")
    assert (second.reason, second.doc_id) == ("singleton_exists", "INTENT")
    assert _push(db, fake, "INTENT", kind="intent", body="why").stored is False


def test_an_intent_version_after_the_first_needs_a_note(db, fake, ada):
    first = _push(db, fake, "INTENT", kind="intent", body="why")
    bare = _push(db, fake, "INTENT", kind="intent", body="why now", parent=first.base_hash)
    assert (bare.status, bare.field) == ("refused", "note")
    noted = _push(db, fake, "INTENT", kind="intent", body="why now", parent=first.base_hash,
                  note="sharper")
    assert noted.stored is True


def test_a_protocol_2_purge_is_purge_in_console(fake):
    resp = _raw(fake, "DELETE", "/api/sync/specs", params={"prd_id": "PRD-1"})
    assert resp.status_code == 403 and resp.json() == {"detail": "purge_in_console"}


# ---- section 7: pull ------------------------------------------------------------------------

def test_pull_returns_the_console_served_hash_verbatim(db, fake, ada):
    v1 = _push(db, fake, body="## A\n1\n")
    served = fake.specs.console_edit(PROJECT, "PRD-1", body="## A\nedited\n", label="Pat")
    result = psc.pull_specs(db, project=PROJECT, transport=fake.transport())
    assert result.status == "ok"
    (row,) = result.specs
    latest = row["latest"]
    assert latest["base_hash"] == served
    assert latest["base_hash"] != psc.derive_base_hash("## A\nedited\n", v1.base_hash)
    assert latest["parent_hash"] == v1.base_hash
    assert latest["source"]["kind"] == "console" and latest["source"]["label"] == "Pat"
    assert row["home"] == {"kind": "console", "id": "console", "label": "Cloud console",
                           "is_you": False}
    assert row["rules"] == "reference" and row["grill_applies"] is True


def test_pull_carries_every_kind_and_board_has_no_body_markdown(db, fake, ada):
    _push(db, fake, "INTENT", kind="intent", body="why")
    _push(db, fake, "BOARD-1", kind="board", body=BOARD)
    rows = {r["doc_id"]: r for r in psc.pull_specs(db, project=PROJECT,
                                                    transport=fake.transport()).specs}
    assert rows["INTENT"]["grill_applies"] is False and rows["INTENT"]["grill_hold"] is None
    assert "body_markdown" in rows["INTENT"]["latest"]
    assert "body_markdown" not in rows["BOARD-1"]["latest"]
    assert rows["BOARD-1"]["format"] == "yaml"


def test_protocol_1_sees_only_prds_and_cannot_write_a_reference_spec(db, fake, ada):
    _push(db, fake)
    _push(db, fake, "INTENT", kind="intent", body="why")
    listing = _raw(fake, "GET", "/api/sync/specs", protocol=None, params={"project": PROJECT})
    assert "x-spec-protocol" not in listing.headers
    assert [s["prd_id"] for s in listing.json()["specs"]] == ["PRD-1"]
    push = _raw(fake, "POST", "/api/sync/specs", protocol=None,
                body={"prd_id": "PRD-1", "base_hash": "p1", "body_markdown": "x"})
    assert push.status_code == 403 and push.json() == {"detail": "not_home"}


def test_version_read_and_a_version_not_held(db, fake, ada):
    v1 = _push(db, fake)
    got = psc.get_spec_version(db, project=PROJECT, doc_id="PRD-1", base_hash=v1.base_hash,
                               transport=fake.transport())
    assert got.status == "ok" and got.version["parent_hash"] is None
    assert got.version["kind"] == "prd"
    missing = psc.get_spec_version(db, project=PROJECT, doc_id="PRD-1", base_hash="nope",
                                   transport=fake.transport())
    assert (missing.status, missing.reason) == ("refused", "not_found")


def test_held_report_replaces_and_refuses_an_unknown_version(db, fake, ada):
    v1 = _push(db, fake)
    ok = psc.report_held_specs(db, project=PROJECT,
                               specs=[{"doc_id": "PRD-1", "base_hash": v1.base_hash}],
                               transport=fake.transport())
    assert (ok.status, ok.recorded) == ("ok", 1)
    bad = psc.report_held_specs(db, project=PROJECT,
                                specs=[{"doc_id": "PRD-1", "base_hash": "nope"}],
                                transport=fake.transport())
    assert (bad.status, bad.field) == ("refused", "base_hash")
    assert fake.specs.held_report(PROJECT, ADA) == [{"doc_id": "PRD-1",
                                                     "base_hash": v1.base_hash}]


# ---- section 8: grill hold ------------------------------------------------------------------

def test_grill_hold_gates_pushes_and_complete_freezes(db, fake, ada):
    v1 = _push(db, fake, grill_state="in_progress")
    hold = psc.take_grill_hold(db, project=PROJECT, doc_id="PRD-1", transport=fake.transport())
    assert (hold.status, hold.held) == ("ok", True) and hold.since
    _link(db, BEA)
    taken = psc.take_grill_hold(db, project=PROJECT, doc_id="PRD-1", transport=fake.transport())
    assert taken.reason == "grill_held"
    assert set(taken.by) == {"deployment_id", "label", "since"} and taken.by["label"] == "Ada"
    blocked = _push(db, fake, body="bea", parent=v1.base_hash, grill_state="in_progress")
    assert blocked.reason == "grill_held"
    _link(db, ADA)
    done = _push(db, fake, body="done", parent=v1.base_hash, grill_state="complete")
    assert done.stored is True
    assert fake.specs.spec(PROJECT, "PRD-1").hold is None
    _link(db, BEA)
    frozen = _push(db, fake, body="late", parent=done.base_hash, grill_state="complete")
    assert (frozen.reason, frozen.current_hash) == ("spec_frozen", done.base_hash)
    changed = _push(db, fake, body="late", parent=done.base_hash, grill_state="in_progress")
    assert changed.reason == "grill_not_held"


def test_release_is_ok_when_nothing_is_held(db, fake, ada):
    _push(db, fake)
    out = psc.release_grill_hold(db, project=PROJECT, doc_id="PRD-1", transport=fake.transport())
    assert (out.status, out.held) == ("ok", False)


def test_a_hold_on_a_board_is_422(db, fake, ada):
    _push(db, fake, "BOARD-1", kind="board", body=BOARD)
    out = psc.take_grill_hold(db, project=PROJECT, doc_id="BOARD-1", transport=fake.transport())
    assert (out.status, out.field) == ("refused", "doc_id")


# ---- section 9: ids -------------------------------------------------------------------------

def test_ids_are_never_reused_and_singletons_have_fixed_ids(db, fake, ada):
    _push(db, fake, "PRD-3")
    got = [psc.allocate_spec_id(db, project=PROJECT, kind="prd",
                                transport=fake.transport()).doc_id for _ in range(2)]
    assert got == ["PRD-4", "PRD-5"]
    assert psc.allocate_spec_id(db, project=PROJECT, kind="intent",
                                transport=fake.transport()).doc_id == "INTENT"
    assert psc.allocate_spec_id(db, project=PROJECT, kind="board",
                                transport=fake.transport()).doc_id == "BOARD-1"


def test_no_answer_carries_a_token(db, fake, ada):
    _push(db, fake, grill_state="in_progress")
    psc.take_grill_hold(db, project=PROJECT, doc_id="PRD-1", transport=fake.transport())
    resp = _raw(fake, "GET", "/api/sync/specs", params={"project": PROJECT}, token=BEA)
    assert ADA not in resp.text and BEA not in resp.text
    row = resp.json()["specs"][0]
    assert row["grill_hold"]["is_you"] is False and row["latest"]["source"]["is_you"] is False
