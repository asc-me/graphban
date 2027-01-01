"""GRPH-3460 (GRPH-P160 S3): does a live design match the recorded Stack map."""
from __future__ import annotations

from app.services import diagrams as dg
from app.services import spec_evidence as ev
from app.services import stack as stack_svc
from tests.test_documents import (  # noqa: F401 — fixtures and builders shared with that module
    _accept, _idea, db, pid)

HEAD = "%% type: architecture\nflowchart LR\n"


def _spec(db, pid, diagram, slug="auth-flow"):
    body = "## Design\n```mermaid\n" + diagram + "\n```\nbuilt\n\n## Rules\nmust hold"
    _idea(db, pid, body, by="user:u1")
    _accept(db, pid, by="user:u2", slug=slug)


def _map(monkeypatch, *, freshness="mapped", nodes=("app:web", "app:api", "infra:db"),
         edges=(("app:web", "app:api", "http"), ("app:api", "infra:db", "sql"))):
    doc = {"freshness": freshness, "gaps": [], "commit": "abc",
           "boxes": [{"id": n, "label": n, "kind": "deployable"} for n in nodes]
           + [{"id": "graphban:api", "label": "gb", "kind": "deployable"}],
           "connections": [{"from": a, "to": b, "protocol": p} for a, b, p in edges]}
    monkeypatch.setattr(stack_svc, "export_map", lambda db, project_id, **_k: doc)


FULL = (HEAD + "web[Web]\napi[API]\ndb[(DB)]\nweb -->|http| api\napi -->|sql| db\n"
        "%% stack web: web/\n%% stack api: api/\n%% stack db: db\n")


def test_a_full_match_counts_everything_matched(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, FULL)
    got = ev.match(db, pid)
    assert got["status"] == "measured"
    assert got["components"]["matched"] == ["app:api", "app:web", "infra:db"]
    assert got["counts"]["components_recorded_not_drawn"] == 0
    assert len(got["connections"]["matched"]) == 2 and got["counts"]["exceptions"] == 0


def test_a_box_with_no_stack_line_is_unlinked_even_when_named_like_a_component(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, HEAD + "web[web]\napi[api]\nweb --> api\n%% stack api: api/\n")
    got = ev.match(db, pid)["components"]
    assert got["unlinked"] == ["auth-flow:web"]
    assert "app:web" in got["recorded_not_drawn"] and got["matched"] == ["app:api"]


def test_missing_component_box_and_connection_each_direction_and_exceptions(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, HEAD + "web[Web]\napi[API]\ncourier[C]\nghost[G]\nweb --> ghost\n"
          "api --> web\n%% stack web: web/\n%% stack api: api/\n%% stack ghost: nope/\n"
          '%% off-map courier: "a person carries the drive"\n%% undrawn infra:db: "not drawn"\n')
    got = ev.match(db, pid)
    assert got["components"]["recorded_not_drawn"] == []          # db is an exception
    assert got["components"]["drawn_not_recorded"] == ["auth-flow:ghost"]
    assert got["counts"]["exceptions"] == 2
    assert "auth-flow:courier" not in got["components"]["unlinked"]
    assert got["components"]["matched"] == ["app:api", "app:web"]
    # the map has web>api; the diagram draws api>web: matches either way round
    assert got["connections"]["matched"] == ["app:web > app:api"]
    assert got["connections"]["recorded_not_drawn"] == []         # api>db ends at an exception
    assert got["connections"]["unlinked"] == 1


def test_a_recorded_connection_not_drawn_and_one_drawn_not_recorded(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, HEAD + "web[Web]\napi[API]\ndb[(DB)]\nweb --> db\n"
          "%% stack web: web/\n%% stack api: api/\n%% stack db: db\n")
    got = ev.match(db, pid)["connections"]
    assert sorted(got["recorded_not_drawn"]) == ["app:api > infra:db", "app:web > app:api"]
    assert got["drawn_not_recorded"] == ["app:web > infra:db"]


def test_protocol_difference_is_shown_and_does_not_break_the_match(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, FULL.replace("-->|sql|", "-->|grpc|"))
    got = ev.match(db, pid)["connections"]
    assert len(got["matched"]) == 2
    assert got["protocol_differences"] == [
        {"connection": "app:api > infra:db", "drawn": "grpc", "recorded": "sql"}]


def test_unresolved_entry_in_the_map_is_counted_as_unresolved(db, pid, monkeypatch):
    _map(monkeypatch, nodes=("app:web", "unresolved:mystery"), edges=())
    _spec(db, pid, HEAD + "web[Web]\n%% stack web: web/\n")
    got = ev.match(db, pid)["components"]
    assert got["unresolved"] == ["unresolved:mystery"] and got["matched"] == ["app:web"]


def test_no_map_stale_map_and_unreadable_line_carry_no_counts(db, pid, monkeypatch):
    _spec(db, pid, FULL)
    _map(monkeypatch, freshness="unmapped")
    assert ev.match(db, pid)["status"] == "no_map"
    _map(monkeypatch, freshness="stale")
    assert ev.match(db, pid)["status"] == "map_stale"
    _map(monkeypatch)
    db.expire_all()
    _spec(db, pid, FULL + "%% stack web\n")
    got = ev.match(db, pid)
    assert got["status"] == "incomplete"
    for key in ("counts", "components", "connections"):
        assert key not in got
    for s in ("no_map", "map_stale"):
        assert s in ev.MATCH_STATUSES


def test_an_empty_map_is_measured_with_zero_counts(db, pid, monkeypatch):
    _map(monkeypatch, nodes=(), edges=())
    _spec(db, pid, FULL)
    got = ev.match(db, pid)
    assert got["status"] == "measured" and got["counts"]["components_matched"] == 0


def test_parser_reads_the_three_lines_and_flags_bad_ones():
    d = dg.read_diagram(HEAD + 'a[A]\nb[B]\n%% stack a: web/\n%% stack a: api/\n'
                        '%% off-map b: ""\n%% undrawn app:x: "later"\n%% stack zz: q\n')
    assert d.stack_links["a"] == "web/" and d.undrawn == {"app:x": "later"}
    reasons = " | ".join(p["reason"] for p in d.problems)
    assert "one box links to one id" in reasons and "needs a reason" in reasons
    assert '"zz" is not a box' in reasons
