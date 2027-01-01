"""GRPH-3654: the review-ready dry run mints nothing, and an unowned key is not asked twice."""
from __future__ import annotations

import argparse
from types import SimpleNamespace

import pytest

from gbfleet import cli, watcher
from gbfleet.client import ObservationRefused

NO_OWNER = '{"detail":"this credential has no owner; run `gban login` and mint from that session"}'


def _row(iid, prd=None):
    return {"id": iid, "prd_id": prd, "line_id": None, "built_by": "A",
            "builder_vendor": "xai", "builder_model": "", "status": "review", "version": "v1"}


class View:
    def __init__(self, rows, scopes=()):
        self.rows, self.scopes = rows, set(scopes)

    def reviews(self):
        return self.rows

    def drain_scopes(self):
        return self.scopes


class Client:
    """The watcher's client as `SeatKeyMint` uses it: every key request gets `refusal`."""

    def __init__(self, body=NO_OWNER):
        self.body, self.asked = body, 0

    def mint_review_seat_key(self, **kw):
        self.asked += 1
        raise ObservationRefused(f"/api/fleet/keys: HTTP 422: {self.body}", status=422,
                                 body=self.body)


def _cycle(tmp_path, seat_key, minted, logs, rows):
    return watcher.review_cycle(
        View(rows, scopes={"GRPH-P1"}), adapter="claude", model="sonnet", directory=tmp_path,
        mint=lambda row: minted.append(row["id"]) or "CODE",
        start=lambda i, c: pytest.fail("started"), seat_key=seat_key,
        start_bound=lambda i, c, k: pytest.fail("started"), log=logs.append)


def _seat_key(client):
    return watcher.SeatKeyMint(client, SimpleNamespace(seat_ids={"CODE": "S"}), project="p")


def test_an_unowned_key_is_named_and_no_second_seat_is_minted(tmp_path):
    client = Client()
    seat_key, minted = _seat_key(client), []
    # The drained row is refused, so the unscoped one can only run on a limited key.
    rows = [_row("GRPH-1", "GRPH-P1"), _row("GRPH-9")]
    for _ in range(3):
        logs: list[str] = []
        assert _cycle(tmp_path, seat_key, minted, logs, rows) == []
        said = [x for x in logs if "GRPH-9 skipped" in x]
        assert len(said) == 1, logs
        assert "has no owner" in said[0] and "`gban login`" in said[0]
    assert minted == ["GRPH-9"] and client.asked == 1


def test_a_422_about_one_item_is_retried_on_the_next_cycle(tmp_path):
    client = Client('{"detail":"that item is not in review"}')
    seat_key, minted = _seat_key(client), []
    rows = [_row("GRPH-1", "GRPH-P1"), _row("GRPH-9")]
    for _ in range(2):
        logs: list[str] = []
        assert _cycle(tmp_path, seat_key, minted, logs, rows) == []
        assert any("that item is not in review" in x for x in logs)
    assert minted == ["GRPH-9", "GRPH-9"] and client.asked == 2 and not seat_key.cannot


class DryClient:
    """Answers the two reads and fails the test on anything that writes."""

    rows: list = []

    def __init__(self, **kw):
        pass

    def call(self, tool, **kw):
        if tool == "fleet_status":
            return {"agents": [], "drains": []}
        if tool == "search_items":
            return {"results": self.rows}
        pytest.fail(f"a dry run called {tool}")

    def __getattr__(self, name):
        if name == "close":
            return lambda: None
        pytest.fail(f"a dry run used {name}")


@pytest.mark.parametrize("prd,kind", [
    (None, "a review-only seat and a key limited to this item"),
    ("GRPH-P7", "a review-only seat scoped to PRD GRPH-P7, with a key limited to this item"),
])
def test_dry_run_says_the_item_and_seat_and_touches_nothing(tmp_path, monkeypatch, capsys,
                                                            prd, kind):
    monkeypatch.setattr(DryClient, "rows", [_row("GRPH-9", prd)])
    monkeypatch.setattr(cli, "Graphban", DryClient)
    monkeypatch.setattr(watcher, "reviewer_up_args",
                        lambda adapter, **kw: ("anthropic", "sonnet", ["up"]))
    monkeypatch.setattr(watcher, "spawn_reviewer", lambda *a, **k: pytest.fail("spawned"))
    monkeypatch.setattr(watcher, "watch_reviews", lambda *a, **k: pytest.fail("watched"))
    args = argparse.Namespace(server="http://x", project="P", adapter="claude", repo=tmp_path,
                              binary=None, on="review-ready", merge=True, base=None,
                              allow_outside_review=False, dry_run=True)
    state = tmp_path / "state"
    assert cli._watch_reviews(args, "KEY", state, gate=lambda: pytest.fail("gate")) == 0
    out = capsys.readouterr().out
    assert "GRPH-9 would be reviewed" in out and kind in out
    assert not state.exists()


def _until(tmp_path, monkeypatch, on):
    monkeypatch.setenv("GBFLEET_API_KEY", "KEY")
    monkeypatch.setattr(cli, "_adopt_service_key", lambda *a: pytest.fail("adopted a key"))
    return cli.main(["until", "--on", on, "--dry-run", "--server", "http://x", "--project", "P",
                     "--repo", str(tmp_path), "--adapter", "claude"])


def test_dry_run_reaches_the_review_watcher_without_adopting_a_key(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "_watch", lambda args, key: seen.append(args.dry_run) or 0)
    assert _until(tmp_path, monkeypatch, "review-ready") == 0
    assert seen == [True]


@pytest.mark.parametrize("on", ["stuck", "wait-decision", "prd-approved", "ruling-wanted"])
def test_the_other_watchers_refuse_dry_run(tmp_path, monkeypatch, capsys, on):
    monkeypatch.setattr(cli, "_watch", lambda *a: pytest.fail("ran a real watcher"))
    assert _until(tmp_path, monkeypatch, on) == 2
    assert "is not supported" in capsys.readouterr().err
