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
        #: Drains the asking key may not read: elected on, never named.
        self.unnamed: set[str] = set()

    def ask(self, *, agent_id: str, drain: str = "", scope: str = "",
            release: bool = False) -> dict:
        self.asks.append((agent_id, drain, scope))
        if self.down is not None:
            raise self.down
        name = drain or self.scopes.get(scope)
        if name is None:
            return {"drain": None, "in_drain": False, "held": True, "holder": None,
                    "expires_at": None}
        # A drain in a sibling project is elected on and not described (the server's reply
        # for a scope whose drain this key may not read): no name, no holder.
        hidden = name in self.unnamed
        shown = None if hidden else name
        if self.holder in (None, agent_id):
            self.holder = agent_id
            return {"drain": shown, "in_drain": True, "held": True, "holder": None,
                    "expires_at": "t+150"}
        return {"drain": shown, "in_drain": True, "held": False,
                "holder": None if hidden else self.holder, "expires_at": "t+150"}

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


# ---- a drain in a sibling project (the GRPH-2398 bounce) ---------------------------------------

def test_a_drain_the_key_cannot_name_still_elects_one_merger():
    """A `--prd` Merger whose PRD sits in another project's drain: the server elects on that
    drain and names nothing (`in_drain: true, drain: null`). `held` decides, not the name, so
    the second host does not merge — and neither host reads the missing name as "no drain".

    Sabotage: read `drain: null` as "in no drain" (return True when the reply names no drain)
    and host B looks the item up while host A holds the lease.
    """
    election = _Election({"P1": "theirs"})
    election.unnamed = {"theirs"}
    a, a_asked = _merger(_items(), election, "host-a", prd_id="P1")
    b, b_asked = _merger(_items(), election, "host-b", prd_id="P1")
    a.tick(Wave())
    b.tick(Wave())
    assert a_asked == ["G-1"] and b_asked == []
    assert "another project" in a.lease_said and a.lease_said.startswith("merging for")
    assert "merge waits" in b.lease_said and "another host" in b.lease_said
    assert "None" not in a.lease_said + b.lease_said
    election.lapse()
    b.tick(Wave())
    assert b_asked == ["G-1"]


def test_a_scope_the_server_does_not_know_merges_nothing():
    """The server answers 404 for a scope that is no PRD or line this key may write (it may
    be in a drain the key cannot see). That is a lease this host does not hold."""
    election = _Election({})
    election.down = ObservationRefused("/api/fleet/merger-lease: HTTP 404 unknown scope 'P1'")
    a, asked = _merger(_items(), election, "host-a", prd_id="P1")
    a.tick(Wave())
    assert asked == [] and "could not be asked" in a.lease_said


# ---- `until --drain`: the run names its record -------------------------------------------------
#
# GRPH-2395 landed `until --drain`, whose Merger has neither a PRD nor a line. Left as built
# it had nothing to ask the lease by and merged unelected; and its planner declared no scope,
# so the review watcher covered none of the drain's PRDs.

def test_a_drain_run_asks_the_lease_by_its_record_and_registers_the_record(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """Sabotage: drop `drain=` from the Merger `until` builds and `ticks` holds only "";
    drop `drain_record=` from `_identify` and the registration carries no scope."""
    from gbfleet import watcher
    from gbfleet.client import Graphban
    from tests.test_until_drain_record import Board, Ledger, _go, _scope

    ticks: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        Merger, "tick",
        lambda self, wave, **kw: ticks.append((self.drain, self.prd_id, self.line_id)) or False)
    registered: list[dict] = []
    real_call = Graphban.call

    def call(self, tool, /, **kw):
        if tool == "register_agent":
            registered.append(dict(kw))
        return real_call(self, tool, **kw)
    monkeypatch.setattr(Graphban, "call", call)

    board = Board(Ledger([_scope("GRPH-P1"), _scope("GRPH-P2")]), {"GRPH-1": {"prd_id": "GRPH-P1"}})
    _go(git_repo, tmp_path, scripts, state, board)
    assert ticks and set(ticks) == {("main", "", "")}
    [planner] = [r for r in registered if r.get("role_hint") == "planner"]
    assert planner["capabilities"]["scope"] == {watcher.DRAIN_RECORD: "main"}
    # ...and that registration is what covers both PRDs of the record for the review watcher,
    # read from the record the run was serving.
    from tests.test_drain_review_coverage import _Server
    from tests.test_watcher_review_ready import _agent

    server = _Server([], [_agent("ag-drain", **planner["capabilities"])], board.ledger.payload())
    view = watcher.ReviewServerView(server, log=lambda _line: None)
    view.reviews()
    assert view.drain_scopes() == {"GRPH-P1", "GRPH-P2"}


def test_a_drain_merger_holds_the_lease_by_the_record_not_by_a_scope():
    """The Merger a `--drain` run builds: no PRD, no line, the record's name, its scopes."""
    election = _Election({})
    a, a_asked = _merger(_items(), election, "host-a", drain="main")
    b, b_asked = _merger(_items(), election, "host-b", drain="main")
    for m in (a, b):
        m.scopes = ({"P1"}, set())
    a.tick(Wave())
    b.tick(Wave())
    assert a_asked == ["G-1"] and b_asked == []
    assert election.asks[0] == ("host-a", "main", "")


def test_a_prd_run_registers_its_scope_as_before():
    from gbfleet.until import run_scope

    assert run_scope("GRPH-P1", None, None) == {"prd": "GRPH-P1"}
    assert run_scope(None, "", None) == {"line": "*"}
    assert run_scope(None, None, "main") == {"drain": "main"}
    assert run_scope(None, None, None) is None
