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


def test_bad_lines_are_problems_with_line_numbers_and_never_refuse():
    body = ("```mermaid\n" + HEAD + "a-->b\n%% boundary nope\n%% data a: secret\n"
            "%% link a > c: auth=x\n%% link a > b: transit=tls\n```\n")
    probs = dg.diagram_problems(body)
    reasons = " | ".join(p["reason"] for p in probs)
    assert "boundary" in reasons and "secret" in reasons and "auth=x" in reasons
    assert all("line" in p for p in probs)
    d = dg.read_diagram(HEAD + "a-->b\n%% link a > b: transit=tls\n")
    assert d.links[("a", "b")] == {"transit": "tls"}
