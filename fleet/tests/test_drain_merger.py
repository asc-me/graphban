"""Only one host merges a drain's PRs at a time (GRPH-2398, PRD GRPH-P122 "Merge and review").

Two Mergers on two hosts serve one drain. Before each merge a Merger asks the server for the
drain's merger lease (`post_merger_lease`); only the holder merges. The server's side — one
conditional UPDATE, lapse on the presence timeout — is pinned in
backend/tests/test_drain_merger_lease.py. Here a stand-in election plays the server so the
Merger's half is pinned: it asks before EVERY merge, merges nothing when refused or when the
lease could not be asked, and keeps the refused item due for when it does hold the lease.

Sabotage anchor: make `Merger._hold_merge_lease` return True and
`test_two_hosts_on_one_drain_never_both_merge` fails — both hosts look the item up.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet.client import ObservationRefused
from gbfleet.supervisor import Merger, Wave

from tests.test_merge_after_sign_off import _done_item, _Ledger

REPO = Path("/tmp/does-not-matter")


class _Election:
    """The server's lease, reduced to what the Merger can see: one holder at a time."""

    def __init__(self, scopes: dict[str, str]):
        self.scopes = scopes  # scope -> drain name; a scope absent here is in no drain
        self.holder: str | None = None
        self.asks: list[tuple[str, str, str]] = []
        self.down: Exception | None = None

    def ask(self, *, agent_id: str, drain: str = "", scope: str = "",
            release: bool = False) -> dict:
        self.asks.append((agent_id, drain, scope))
        if self.down is not None:
            raise self.down
        name = drain or self.scopes.get(scope)
        if name is None:
            return {"drain": None, "held": True, "holder": None, "expires_at": None}
        if self.holder in (None, agent_id):
            self.holder = agent_id
            return {"drain": name, "held": True, "holder": None, "expires_at": "t+150"}
        return {"drain": name, "held": False, "holder": self.holder, "expires_at": "t+150"}

    def lapse(self) -> None:
        """The holder died: it stopped renewing and its lease ran out."""
        self.holder = None


class _Host(_Ledger):
    def __init__(self, items, election: _Election):
        super().__init__(items)
        self.election = election

    def post_merger_lease(self, **kw) -> dict:
        return self.election.ask(**kw)


def _merger(items, election, agent: str, **scope) -> tuple[Merger, list[str]]:
    asked: list[str] = []
    merger = Merger(REPO, _Host(items, election), enabled=True, agent_id=agent, **scope)

    def attempt(wave, item_id, release=""):
        asked.append(item_id)
        return None
    merger._attempt = attempt  # type: ignore[method-assign]
    merger._release = lambda: ""  # type: ignore[method-assign]
    return merger, asked


def _items() -> dict:
    row = _done_item("G-1")
    row.update(prd_id="P1", pr="https://github.com/o/r/pull/1")
    return {"G-1": row}


def test_two_hosts_on_one_drain_never_both_merge():
    election = _Election({"P1": "main"})
    a, a_asked = _merger(_items(), election, "host-a", prd_id="P1")
    b, b_asked = _merger(_items(), election, "host-b", prd_id="P1")
    a.tick(Wave())
    b.tick(Wave())
    assert a_asked == ["G-1"] and b_asked == []
    assert "merged by host-a" in b.lease_said
    # The Merger finds its drain through the scope it was started on.
    assert election.asks[0] == ("host-a", "", "P1")


def test_when_the_merging_host_dies_another_takes_over():
    election = _Election({"P1": "main"})
    a, a_asked = _merger(_items(), election, "host-a", prd_id="P1")
    b, b_asked = _merger(_items(), election, "host-b", prd_id="P1")
    a.tick(Wave())
    b.tick(Wave())
    assert b_asked == []
    election.lapse()
    # Refused, b stamped nothing: the item is due again at once, not after the recheck window.
    b.tick(Wave())
    assert b_asked == ["G-1"] and election.holder == "host-b"


def test_an_unreadable_lease_merges_nothing_and_keeps_the_item_due():
    """Fails closed: two hosts that each read "could not ask" as "mine" is the race."""
    election = _Election({"P1": "main"})
    election.down = ObservationRefused("/api/fleet/merger-lease: HTTP 503")
    a, asked = _merger(_items(), election, "host-a", prd_id="P1")
    a.tick(Wave())
    assert asked == [] and "could not be asked" in a.lease_said
    assert "G-1" in a.watching and "G-1" not in a.asked_at
    election.down = None
    a.tick(Wave())
    assert asked == ["G-1"]


def test_a_merger_with_no_agent_does_not_merge_a_drains_prs():
    election = _Election({"P1": "main"})
    a, asked = _merger(_items(), election, "", prd_id="P1")
    a.tick(Wave())
    assert asked == [] and election.asks == []


def test_a_scope_in_no_drain_merges_as_before():
    election = _Election({})
    a, asked = _merger(_items(), election, "host-a", prd_id="P1")
    b, b_asked = _merger(_items(), election, "host-b", prd_id="P1")
    a.tick(Wave())
    b.tick(Wave())
    assert asked == ["G-1"] and b_asked == ["G-1"]


def test_a_named_drain_is_asked_by_name():
    election = _Election({})
    a, asked = _merger(_items(), election, "host-a", prd_id="P1", drain="main")
    a.tick(Wave())
    assert asked == ["G-1"] and election.asks == [("host-a", "main", "")]


def test_an_unscoped_merger_asks_nothing():
    """`gbfleet up --merge` with no PRD or line: no drain to share, behaviour unchanged."""
    election = _Election({"P1": "main"})
    a, asked = _merger(_items(), election, "host-a")
    a.tick(Wave())
    assert asked == ["G-1"] and election.asks == []
