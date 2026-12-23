"""The shared PRD watcher adopts a PRD left on its own old per-PRD drain record (GRPH-2753).

Before GRPH-2729 the watcher started `until --prd X --wave watch-<event>-X`, and that run
recorded a one-scope drain named X. After the upgrade the watcher keeps ONE shared record
(`watch-<event>`); `add_to_drain` refuses a PRD already on another drain, so a PRD left on its
old record silently stopped draining. These tests start from the records an older watcher left
behind — not an empty set — and pin that the watcher moves its own onto the shared record, never
touches a record it did not create, and raises a drain notice for a PRD it still cannot add.

The record under test is the real `ServerRecord` over a fake client that models the server's
drain records and the seats that carry each old drain's wave, so the adoption logic (the shape
check and the wave check) is exercised as written, through the real `cycle`.
"""
from __future__ import annotations

import os

from gbfleet import watcher
from gbfleet.client import ToolFailed

#: The record a prd-approved watcher owns: deterministic per event, found again after a restart.
REC = watcher.drain_record_name(watcher.PRD_APPROVED)
#: The wave tag this watcher stamps on its children's seats (`wave_tag(PRD_APPROVED)`).
TAG = watcher.wave_tag(watcher.PRD_APPROVED)


class FakeView:
    def __init__(self, *prds: dict) -> None:
        self._prds = list(prds)

    def prds(self) -> list[dict]:
        return self._prds


def _prd(pid="GRPH-P1", status="approved", opt=True, tasks=3) -> dict:
    return {"id": pid, "status": status, "watcher_opt_in": opt, "task_count": tasks}


class FakeServerClient:
    """In-memory model of the server's drain records and the seats that mark their drain's wave.

    Answers the tool calls `ServerRecord` makes: `fleet_status` (optionally `agent_id` to read
    one minter's seats), `register_agent`, `add_to_drain`, `remove_from_drain`. `add_to_drain`
    reproduces the server's refusal of a scope already on another drain — the refusal that left
    the upgraded watcher's PRD stranded. An agent in `foreign_agents` stands for one registered
    on another credential: the server refuses to list its seats to this caller."""

    def __init__(self) -> None:
        self.drains: dict[str, dict] = {}
        self.seats: dict[str, list[dict]] = {}
        self.foreign_agents: set[str] = set()
        self.calls: list[tuple[str, dict]] = []
        self.off: list[str] = []

    def add_drain(self, name: str, scopes: list[str], agent: str | None = None,
                  waves: tuple[str, ...] = ()) -> None:
        self.drains[name] = {
            "id": f"drn_{name}", "name": name,
            "scopes": [{"scope": s, "kind": "prd"} for s in scopes],
            "hosts": [{"agent_id": agent}] if agent else [],
            "leases": [],
        }
        if agent:
            self.seats[agent] = [{"wave": w} for w in waves]

    def call(self, tool: str, **kw) -> dict:
        self.calls.append((tool, kw))
        if tool == "fleet_status":
            aid = kw.get("agent_id")
            if aid is not None:
                if aid in self.foreign_agents or aid not in self.seats:
                    raise ToolFailed("fleet_status", "validation",
                                     f"agent {aid!r} was registered on a different credential")
                return {"agents": [], "drains": list(self.drains.values()),
                        "seats": self.seats[aid]}
            return {"agents": [], "drains": list(self.drains.values())}
        if tool == "register_agent":
            return {"agent_id": "GRPH-AW", "tools_off_limits": self.off}
        if tool == "add_to_drain":
            drain, scope = kw["drain"], kw["scope"]
            for name, rec in self.drains.items():
                if name != drain and any(s["scope"] == scope for s in rec["scopes"]):
                    raise ToolFailed(
                        "add_to_drain", "validation",
                        f"{scope} is already in drain {name!r} ({rec['id']}); a prd can be in "
                        f"one drain only — remove_from_drain there first")
            rec = self.drains.setdefault(
                drain, {"id": f"drn_{drain}", "name": drain, "scopes": [],
                        "hosts": [], "leases": []})
            if not any(s["scope"] == scope for s in rec["scopes"]):
                rec["scopes"].append({"scope": scope, "kind": "prd"})
            return {}
        if tool == "remove_from_drain":
            drain, scope = kw["drain"], kw["scope"]
            rec = self.drains.get(drain)
            if rec is not None:
                rec["scopes"] = [s for s in rec["scopes"] if s["scope"] != scope]
            return {}
        return {}


def _scopes(client: FakeServerClient, name: str) -> list[str]:
    return [s["scope"] for s in client.drains.get(name, {}).get("scopes", [])]


def _run(view, tmp_path, started, logs, record, **kw):
    def start(rec):
        started.append(rec)
        (tmp_path / f"{rec}.pid").write_text(str(os.getpid()))  # a live pid
    return watcher.cycle(view, directory=tmp_path, start=start, record=record,
                         log=logs.append, **kw)


def _old_record(client: FakeServerClient, prd: str = "GRPH-P1") -> None:
    """The one-scope record the pre-2729 watcher left behind, drained by its own wave."""
    client.add_drain(prd, [prd], agent="GRPH-OLD", waves=(f"{TAG}{prd}",))


# ---- the acceptance: a PRD on its old record is adopted onto the shared one -------------------

def test_first_cycle_moves_prd_off_its_old_record_onto_the_shared_one(tmp_path):
    """Sabotage: drop the `adopt` call from `cycle` — the add is refused ('already in drain'),
    P1 stays on the old record, and this test goes red."""
    client = FakeServerClient()
    _old_record(client)
    record = watcher.ServerRecord(client, REC, label="w")
    started, logs = [], []
    added = _run(FakeView(_prd("GRPH-P1")), tmp_path, started, logs, record)
    assert added == ["GRPH-P1"]
    assert _scopes(client, REC) == ["GRPH-P1"]      # on the shared record...
    assert _scopes(client, "GRPH-P1") == []          # ...and off the old one
    assert started == [REC]                          # one shared drain starts for it
    assert any("GRPH-P1 moved off its old drain GRPH-P1" in line
               and f"onto drain {REC}" in line for line in logs)


def test_a_second_cycle_does_not_re_adopt_or_restart(tmp_path):
    client = FakeServerClient()
    _old_record(client)
    record = watcher.ServerRecord(client, REC, label="w")
    started, logs = [], []
    assert _run(FakeView(_prd("GRPH-P1")), tmp_path, started, logs, record) == ["GRPH-P1"]
    assert _run(FakeView(_prd("GRPH-P1")), tmp_path, started, logs, record) == []
    assert started == [REC]                          # the running child is not restarted
    assert _scopes(client, REC) == ["GRPH-P1"]


def test_adopt_alongside_a_prd_already_on_the_shared_record(tmp_path):
    """One PRD is adopted off its old record while another is simply added; both drain together."""
    client = FakeServerClient()
    _old_record(client, "GRPH-P1")
    client.add_drain(REC, ["GRPH-P2"])
    record = watcher.ServerRecord(client, REC, label="w")
    started, logs = [], []
    added = _run(FakeView(_prd("GRPH-P1"), _prd("GRPH-P2")), tmp_path, started, logs, record)
    assert added == ["GRPH-P1"]                      # P2 was already on the record
    assert sorted(_scopes(client, REC)) == ["GRPH-P1", "GRPH-P2"]
    assert _scopes(client, "GRPH-P1") == []
    assert started == [REC]


# ---- it does not touch a record it did not create ---------------------------------------------

def test_adopt_leaves_a_persons_own_per_prd_drain_alone(tmp_path):
    """Same per-PRD shape, but the seats carry wave `wave` (a person's `until --prd`), not this
    watcher's tag. Sabotage: make `_drained_by_my_wave` always True — this goes red."""
    client = FakeServerClient()
    client.add_drain("GRPH-P1", ["GRPH-P1"], agent="GRPH-PERSON", waves=("wave",))
    record = watcher.ServerRecord(client, REC, label="w")
    notices, started, logs = [], [], []
    added = _run(FakeView(_prd("GRPH-P1")), tmp_path, started, logs, record,
                 notify=lambda p, why: notices.append((p, why)))
    assert added == []
    assert _scopes(client, "GRPH-P1") == ["GRPH-P1"]   # untouched
    assert _scopes(client, REC) == []
    assert started == []
    assert notices and notices[0][0] == "GRPH-P1"
    assert "already in drain" in notices[0][1]


def test_adopt_leaves_a_differently_named_drain_alone(tmp_path):
    """The wave matches, but the record is not named after its one PRD — not the old shape.
    Sabotage: drop the `name != prd` shape check — this goes red."""
    client = FakeServerClient()
    client.add_drain("someones-drain", ["GRPH-P1"], agent="GRPH-OLD",
                     waves=(f"{TAG}GRPH-P1",))
    record = watcher.ServerRecord(client, REC, label="w")
    notices, started, logs = [], [], []
    added = _run(FakeView(_prd("GRPH-P1")), tmp_path, started, logs, record,
                 notify=lambda p, why: notices.append((p, why)))
    assert added == []
    assert _scopes(client, "someones-drain") == ["GRPH-P1"]
    assert notices and notices[0][0] == "GRPH-P1"
    assert "someones-drain" in notices[0][1]


def test_adopt_leaves_a_multi_scope_drain_alone(tmp_path):
    """Named after the PRD but holding a second scope too — not the one-scope old record."""
    client = FakeServerClient()
    client.add_drain("GRPH-P1", ["GRPH-P1", "GRPH-P2"], agent="GRPH-OLD",
                     waves=(f"{TAG}GRPH-P1",))
    record = watcher.ServerRecord(client, REC, label="w")
    notices, started, logs = [], [], []
    added = _run(FakeView(_prd("GRPH-P1")), tmp_path, started, logs, record,
                 notify=lambda p, why: notices.append((p, why)))
    assert added == []
    assert _scopes(client, "GRPH-P1") == ["GRPH-P1", "GRPH-P2"]
    assert notices and notices[0][0] == "GRPH-P1"


def test_adopt_leaves_another_credentials_record_alone(tmp_path):
    """The old shape and wave, but the minter is on another credential: the server refuses to
    list its seats to this caller, so the record is not the watcher's to move."""
    client = FakeServerClient()
    client.add_drain("GRPH-P1", ["GRPH-P1"], agent="GRPH-OTHER",
                     waves=(f"{TAG}GRPH-P1",))
    client.foreign_agents.add("GRPH-OTHER")
    record = watcher.ServerRecord(client, REC, label="w")
    notices, started, logs = [], [], []
    added = _run(FakeView(_prd("GRPH-P1")), tmp_path, started, logs, record,
                 notify=lambda p, why: notices.append((p, why)))
    assert added == []
    assert _scopes(client, "GRPH-P1") == ["GRPH-P1"]
    assert notices and notices[0][0] == "GRPH-P1"


def test_adopt_needs_the_wave_evidence_not_just_the_shape(tmp_path):
    """The old shape with no host/lease to name a minter and no seats to read: nothing proves
    it is the watcher's, so it is left alone rather than moved on a guess."""
    client = FakeServerClient()
    client.add_drain("GRPH-P1", ["GRPH-P1"])           # no agent, no hosts, no seats
    record = watcher.ServerRecord(client, REC, label="w")
    notices, started, logs = [], [], []
    added = _run(FakeView(_prd("GRPH-P1")), tmp_path, started, logs, record,
                 notify=lambda p, why: notices.append((p, why)))
    assert added == []
    assert _scopes(client, "GRPH-P1") == ["GRPH-P1"]
    assert notices and notices[0][0] == "GRPH-P1"


# ---- a PRD it still cannot add raises a drain notice, not only a log line ---------------------

def test_a_prd_it_cannot_add_raises_a_notice_naming_prd_and_record(tmp_path):
    client = FakeServerClient()
    client.add_drain("someone-elses-drain", ["GRPH-P1"])
    record = watcher.ServerRecord(client, REC, label="w")
    notices, started, logs = [], [], []
    added = _run(FakeView(_prd("GRPH-P1")), tmp_path, started, logs, record,
                 notify=lambda p, why: notices.append((p, why)))
    assert added == []
    assert notices, "a refused add must post a drain notice, not only a log line"
    prd, why = notices[0]
    assert prd == "GRPH-P1"
    assert "someone-elses-drain" in why               # the record that holds it
    assert any("GRPH-P1 refused by the server" in line for line in logs)
    assert _scopes(client, "someone-elses-drain") == ["GRPH-P1"]   # untouched


# ---- ServerRecord.adopt on its own ------------------------------------------------------------

def test_server_record_adopt_removes_from_the_old_record_and_returns_its_name():
    client = FakeServerClient()
    _old_record(client)
    record = watcher.ServerRecord(client, REC, label="w")
    assert record.adopt("GRPH-P1") == "GRPH-P1"
    assert _scopes(client, "GRPH-P1") == []
    removes = [(kw["drain"], kw["scope"]) for t, kw in client.calls
               if t == "remove_from_drain"]
    assert removes == [("GRPH-P1", "GRPH-P1")]


def test_server_record_adopt_a_prd_on_no_record_is_none():
    client = FakeServerClient()
    record = watcher.ServerRecord(client, REC, label="w")
    assert record.adopt("GRPH-P1") is None
    assert not any(t == "remove_from_drain" for t, _ in client.calls)


def test_server_record_adopt_a_prd_already_on_the_shared_record_is_none():
    client = FakeServerClient()
    client.add_drain(REC, ["GRPH-P1"])
    record = watcher.ServerRecord(client, REC, label="w")
    assert record.adopt("GRPH-P1") is None
    assert _scopes(client, REC) == ["GRPH-P1"]         # not taken off the shared record
