"""GRPH-3461 (GRPH-P160 S4): security labels in a diagram."""
from __future__ import annotations

from app.services import diagrams as dg
from app.services import spec_evidence as ev
from tests.test_documents import (  # noqa: F401 — fixtures and builders shared with that module
    _accept, _idea, db, pid)
from tests.test_spec_match import _map

HEAD = "%% type: architecture\nflowchart LR\n"
BASE = (HEAD + "browser[Browser]\napi[API]\ndb[(DB)]\nbrowser --> api\napi --> db\n"
        "%% group edge \"Edge\": browser\n%% boundary edge\n"
        "%% stack browser: web/\n%% stack api: api/\n")


def _spec(db, pid, diagram):
    body = "## Design\n```mermaid\n" + diagram + "\n```\nbuilt\n\n## Rules\nmust hold"
    _idea(db, pid, body, by="user:u1")
    _accept(db, pid, by="user:u2", slug="auth-flow")


def test_a_crossing_with_both_labels_is_labelled_and_one_label_is_not(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, BASE + "%% link browser > api: auth=session, transit=tls\n")
    got = ev.labels(db, pid)
    assert got["counts"]["crossings"] == 1 and got["counts"]["crossings_labelled"] == 1


def test_a_crossing_with_one_label_is_not_labelled(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, BASE + "%% link browser > api: auth=none\n")
    assert ev.labels(db, pid)["counts"]["crossings_unlabelled"] == 1


def test_tls_against_plain_http_in_the_map_is_contradicted(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, BASE + "%% link browser > api: auth=session, transit=tls\n")
    assert ev.labels(db, pid)["counts"]["crossings_contradicted"] == 1


def test_no_protocol_in_the_map_is_not_a_contradiction(db, pid, monkeypatch):
    _map(monkeypatch, edges=(("app:web", "app:api", ""),))
    _spec(db, pid, BASE + "%% link browser > api: auth=session, transit=tls\n")
    assert ev.labels(db, pid)["counts"]["crossings_contradicted"] == 0


def test_stores_are_counted_by_shape_or_data_line(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, BASE + "%% data db: personal, credentials\n")
    got = ev.labels(db, pid)
    assert got["counts"]["stores"] == 1 and got["counts"]["stores_labelled"] == 1


def test_bad_lines_are_problems_with_line_numbers_and_never_refuse(client, auth, pid):
    """A bad stack, off-map, undrawn, boundary, data or link line is reported with its
    line number. Saving the idea still succeeds: the problems ride on the reply."""
    diagram = (HEAD + "a[A]\nb[B]\na-->b\n"
               "%% stack\n%% off-map a\n%% undrawn x\n"
               "%% boundary nope\n%% data a: secret\n"
               "%% link a > c: auth=x\n%% link a > b: transit=tls\n")
    body = "## Design\n```mermaid\n" + diagram + "```\n"
    saved = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": pid, "slug": "labelled", "title": "Labelled", "body": body,
    })
    assert saved.status_code == 200, saved.text
    reply = saved.json()
    assert reply["status"] == "idea"
    probs = reply["diagram_problems"]
    reasons = " | ".join(p["reason"] for p in probs)
    for word in ("stack", "off-map", "undrawn", "boundary", "secret", "auth=x"):
        assert word in reasons, reasons
    assert all("line" in p for p in probs)
    lines = {p["line"] for p in probs}
    body_lines = body.split("\n")
    for needle in ("%% stack", "%% off-map a", "%% undrawn x",
                   "%% boundary nope", "%% data a: secret", "%% link a > c"):
        at = next(i for i, line in enumerate(body_lines, 1) if line.strip() == needle
                  or line.strip().startswith(needle))
        assert at in lines, (needle, at, lines)
    stored = client.get(f"/api/specs/documents/{reply['id']}",
                        params={"project_id": pid}, headers=auth)
    assert stored.status_code == 200, stored.text
    assert "%% boundary nope" in stored.json()["body"]
    d = dg.read_diagram(HEAD + "a-->b\n%% link a > b: transit=tls\n")
    assert d.links[("a", "b")] == {"transit": "tls"}


# GRPH-3547: unprotected and local counts on labelled crossings.
THREE = (HEAD + "gw[Gateway]\na[A]\nb[B]\nc[C]\n"
         "gw --> a\ngw --> b\ngw --> c\n"
         "%% group edge \"Edge\": gw\n%% boundary edge\n"
         "%% link gw > a: auth=session, transit=none\n"
         "%% link gw > b: auth=token, transit=local\n"
         "%% link gw > c: auth=session, transit=tls\n")


def test_three_labelled_crossings_count_unprotected_and_local(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, THREE)
    got = ev.labels(db, pid)
    counts = got["counts"]
    assert counts["labelled"] == 3
    assert counts["unprotected"] == 1
    assert counts["local"] == 1
    named_unprotected = [c["connection"] for c in got["crossings"] if c["unprotected"]]
    named_local = [c["connection"] for c in got["crossings"] if c["local"]]
    assert named_unprotected == ["auth-flow:gw > a"]
    assert named_local == ["auth-flow:gw > b"]
    assert counts["unprotected"] == len(named_unprotected)
    assert counts["local"] == len(named_local)
    sent = ev.labels_sent(db, pid)
    assert sent["labelled"] == 3 and sent["unprotected"] == 1 and sent["local"] == 1
    assert "auth-flow" not in str(sent) and "gw > a" not in str(sent)


def test_auth_none_with_tls_adds_nothing_to_unprotected_or_local(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, BASE + "%% link browser > api: auth=none, transit=tls\n")
    counts = ev.labels(db, pid)["counts"]
    assert counts["labelled"] == 1
    assert counts["unprotected"] == 0 and counts["local"] == 0


def test_a_crossing_with_one_label_is_in_neither_unprotected_nor_local(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, BASE + "%% link browser > api: transit=none\n")
    got = ev.labels(db, pid)
    assert got["counts"]["crossings_unlabelled"] == 1
    assert got["counts"]["unprotected"] == 0 and got["counts"]["local"] == 0
    assert got["crossings"][0]["unprotected"] is False
    assert got["crossings"][0]["local"] is False


def test_labels_route_names_unprotected_and_local_crossings(client, auth, pid, db, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, THREE)
    reply = client.get("/api/specs/labels", params={"project_id": pid}, headers=auth)
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body["counts"]["labelled"] == 3
    assert body["counts"]["unprotected"] == 1 and body["counts"]["local"] == 1
    unprotected = [c["connection"] for c in body["crossings"] if c["unprotected"]]
    local = [c["connection"] for c in body["crossings"] if c["local"]]
    assert unprotected == ["auth-flow:gw > a"]
    assert local == ["auth-flow:gw > b"]
