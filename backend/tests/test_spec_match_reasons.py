"""GRPH-3634: match reasons for an unknown map age, and an exception is never matched."""
from __future__ import annotations

from app.services import spec_evidence as ev
from tests.test_documents import db, pid  # noqa: F401 — fixtures shared with that module
from tests.test_spec_match import FULL, HEAD, _map, _spec


def test_unknown_map_age_is_map_stale_without_saying_behind(db, pid, monkeypatch):
    _map(monkeypatch, freshness="freshness_unknown")
    _spec(db, pid, FULL)
    got = ev.match(db, pid)
    assert got["status"] == "map_stale" and "counts" not in got
    assert "could not be confirmed" in got["reason"] and "behind" not in got["reason"]


def test_a_stale_map_still_says_behind(db, pid, monkeypatch):
    _map(monkeypatch, freshness="stale")
    _spec(db, pid, FULL)
    got = ev.match(db, pid)
    assert got["status"] == "map_stale" and "behind the project's head" in got["reason"]


def test_linked_and_undrawn_is_an_exception_not_matched(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, FULL + '%% undrawn db: "drawn elsewhere"\n')
    got = ev.match(db, pid)
    assert "infra:db" not in got["components"]["matched"]
    assert got["counts"]["components_matched"] == 2
    assert [u["id"] for u in got["exceptions"]["undrawn"]] == ["db"]
