"""A prd-approved watcher adopts PRDs an older one left on per-PRD drain records (GRPH-2753).

Before the shared record, the watcher started `until --prd X --wave watch-<event>-X`, which
recorded a drain named X. `add_to_drain` on the shared record is refused while that drain
holds X, and the old `until` no longer runs. The pid file `{X}.pid` in the watcher's state
directory is the proof this watcher started that command: `spawn_drain` wrote it and a
person's `until --prd` never does.
"""
from __future__ import annotations

import os

from gbfleet import watcher
from gbfleet.client import ToolFailed

REC = watcher.drain_record_name(watcher.PRD_APPROVED)


class FakeView:
    def __init__(self, *prds: dict) -> None:
        self._prds = list(prds)

    def prds(self) -> list[dict]:
        return self._prds


def _prd(pid="P1", status="approved", opt=True, tasks=3, **extra) -> dict:
    return {"id": pid, "status": status, "watcher_opt_in": opt, "task_count": tasks, **extra}


class Records:
    """The shared record plus the other drains `fleet_status` would list."""

    def __init__(self, shared: list[str] | None = None, drains: list[dict] | None = None,
                 agents: list[dict] | None = None) -> None:
        self.name = REC
        self.shared = list(shared or [])
        self.drains = drains if drains is not None else []
        self.agents = list(agents or [])
        self.agent_id = ""
        self.removed: list[tuple[str, str]] = []
        self.added: list[tuple[str, str]] = []
        self.refuse_add = ""

    def prds(self) -> list[str]:
        return list(self.shared)

    def rows(self):
        shared = {"name": self.name, "id": f"drn_{self.name}",
                  "scopes": [{"scope": s, "kind": "prd"} for s in self.shared]}
        return [shared, *self.drains], self.agents

    def add(self, prd: str, *, drain: str | None = None) -> None:
        target = drain or self.name
        self.added.append((target, prd))
        if target == self.name:
            if self.refuse_add:
                raise ToolFailed("add_to_drain", "validation", self.refuse_add)
            for row in self.drains:
                if any(s.get("scope") == prd for s in row.get("scopes") or []):
                    name, did = row.get("name"), row.get("id")
                    raise ToolFailed(
                        "add_to_drain", "validation",
                        f"{prd} is already in drain {name!r} ({did}); a prd can be in one "
                        "drain only — remove_from_drain there first")
            if prd not in self.shared:
                self.shared.append(prd)
            return
        for row in self.drains:
            if row.get("name") == target:
                row.setdefault("scopes", []).append({"scope": prd, "kind": "prd"})
                return
        raise ToolFailed("add_to_drain", "validation", f"no drain {target!r}")

    def remove(self, prd: str, *, drain: str | None = None) -> None:
        target = drain or self.name
        self.removed.append((target, prd))
        if target == self.name:
            self.shared = [s for s in self.shared if s != prd]
            return
        for row in self.drains:
            if row.get("name") == target:
                row["scopes"] = [s for s in row.get("scopes") or [] if s.get("scope") != prd]
                return
        raise ToolFailed("remove_from_drain", "validation", f"{prd!r} is not in drain {target!r}")


def _old(prd: str, *, wave: str | None = None, added_by: str | None = None,
         scopes: list[str] | None = None, name: str | None = None) -> dict:
    held = scopes if scopes is not None else [prd]
    scope_rows = [{"scope": s, "kind": "prd", "added_by": added_by} for s in held]
    row = {"name": name or prd, "id": f"drn_{name or prd}", "scopes": scope_rows}
    if wave is not None:
        row["wave"] = wave
    return row


def _run(tmp_path, record, view, logs, started, **kw):
    def start(rec, merge_prds=()):
        started.append(rec)
        (tmp_path / f"{rec}.pid").write_text(str(os.getpid()))
    return watcher.cycle(view, directory=tmp_path, start=start, record=record,
                         log=logs.append, **kw)


def test_one_cycle_moves_p1_off_the_old_record_onto_the_shared_one(tmp_path):
    """The acceptance: a per-PRD record holds P1, the shared record is empty. After one
    cycle P1 is on the shared record and off the old one, and the log says it moved.

    The pid file is what `spawn_drain` wrote for `until --prd P1 --wave watch-prd-approved-P1`.
    The drain row is the shape that command recorded: named P1, only scope P1, no wave field
    (the server does not store one)."""
    (tmp_path / "P1.pid").write_text("1")  # the child has exited; the file remains
    record = Records(drains=[_old("P1")])
    started, logs = [], []
    got = _run(tmp_path, record, FakeView(_prd("P1")), logs, started)
    assert got == ["P1"]
    assert record.shared == ["P1"]
    assert record.drains[0]["scopes"] == []
    assert record.removed == [("P1", "P1")]
    assert started == [REC]
    assert any(f"P1 moved from drain P1 to drain {REC}" in line for line in logs)


def test_a_record_this_watcher_did_not_create_is_left_alone(tmp_path):
    """A person's drain, and an old-shaped drain with no pid file, are not removed from.
    The add is refused, and the notice names the PRD and the record that holds it."""
    (tmp_path / "P1.pid").write_text("1")  # we started P1, but it lives on someone else's drain
    record = Records(drains=[
        _old("P2"),  # named P2, the until --prd shape, but this watcher never started it
        {"name": "main", "id": "drn_main",
         "scopes": [{"scope": "P1", "kind": "prd", "added_by": "someone"}]},
    ])
    notices, started, logs = [], [], []
    got = _run(tmp_path, record, FakeView(_prd("P1"), _prd("P2")), logs, started,
               notify=lambda p, why: notices.append((p, why)))
    assert got == [] and started == []
    assert record.removed == []
    assert record.drains[0]["scopes"] == [{"scope": "P2", "kind": "prd", "added_by": None}]
    assert {p for p, _ in notices} == {"P1", "P2"}
    by_prd = dict(notices)
    assert "main" in by_prd["P1"] and "drn_main" in by_prd["P1"]
    assert "P2" in by_prd["P2"] and "drn_P2" in by_prd["P2"]


def test_a_persons_wave_on_the_same_shaped_record_is_not_taken(tmp_path):
    """`until --prd P1` with the default wave `wave` records the same name. When the row
    says so, the pid file is not enough to take it."""
    (tmp_path / "P1.pid").write_text("1")
    record = Records(drains=[_old("P1", wave="wave")])
    logs = []
    got = _run(tmp_path, record, FakeView(_prd()), logs, [])
    assert got == [] and record.removed == []
    assert record.drains[0]["scopes"][0]["scope"] == "P1"


def test_another_credentials_record_is_not_taken(tmp_path):
    """The state directory is per user, so two credentials can share a pid file. A scope
    `added_by` an agent on the other credential stays there."""
    (tmp_path / "P1.pid").write_text("1")
    record = Records(
        drains=[_old("P1", added_by="GRPH-OTHER")],
        agents=[{"id": "GRPH-AW", "key": "GRPH-AW", "credential": "gb_sk_mine"},
                {"id": "GRPH-OTHER", "key": "GRPH-OTHER", "credential": "gb_sk_theirs"}])
    record.agent_id = "GRPH-AW"
    logs = []
    got = _run(tmp_path, record, FakeView(_prd()), logs, [])
    assert got == [] and record.removed == []
    assert record.drains[0]["scopes"][0]["scope"] == "P1"


def test_a_prd_not_opted_in_is_not_moved_off_its_old_record(tmp_path):
    (tmp_path / "P1.pid").write_text("1")
    record = Records(drains=[_old("P1")])
    logs = []
    assert _run(tmp_path, record, FakeView(_prd(opt=False)), logs, []) == []
    assert record.removed == []
    assert record.drains[0]["scopes"][0]["scope"] == "P1"
    assert any("not opted in" in line for line in logs)


def test_a_refused_add_for_any_reason_names_the_record_that_holds_the_prd(tmp_path):
    """The server's sentence need not name the holder. The notice still does."""
    record = Records(drains=[_old("P1")])
    record.refuse_add = "P1 has coverage gaps — sections with no task: Goals"
    notices = []
    got = _run(tmp_path, record, FakeView(_prd()), [], [],
               notify=lambda p, why: notices.append((p, why)))
    assert got == [] and record.removed == []  # no pid file: not our old record to release
    assert notices == [("P1", "add_to_drain: validation: " + record.refuse_add
                        + "; held by drain P1 (drn_P1)")]


def test_a_failed_add_after_the_release_puts_the_prd_back(tmp_path):
    (tmp_path / "P1.pid").write_text("1")
    record = Records(drains=[_old("P1")])
    record.refuse_add = "P1 is draft, not approved"
    notices, logs = [], []
    got = _run(tmp_path, record, FakeView(_prd()), logs, [],
               notify=lambda p, why: notices.append((p, why)))
    assert got == []
    assert record.shared == []
    assert record.drains[0]["scopes"][0]["scope"] == "P1"  # put back on the old record
    assert record.removed == [("P1", "P1")]
    assert notices and notices[0][0] == "P1"
    assert "drn_P1" in notices[0][1]
    assert not any("could not be put back" in line for line in logs)


def test_legacy_drain_ignores_a_shared_record_and_a_multi_scope_drain(tmp_path):
    (tmp_path / "P1.pid").write_text("1")
    drains = [
        {"name": REC, "scopes": [{"scope": "P1", "kind": "prd"}]},
        {"name": "P1", "scopes": [{"scope": "P1", "kind": "prd"},
                                  {"scope": "P2", "kind": "prd"}]},
    ]
    assert watcher.legacy_drain(drains, "P1", event=watcher.PRD_APPROVED,
                                directory=tmp_path) is None


def test_server_record_reads_rows_and_removes_from_the_named_drain():
    class Client:
        def __init__(self):
            self.calls = []

        def call(self, tool, **kw):
            self.calls.append((tool, kw))
            if tool == "fleet_status":
                return {"agents": [{"id": "GRPH-AW", "credential": "gb_sk_mine"}],
                        "drains": [{"name": "P1", "id": "drn_P1",
                                    "scopes": [{"scope": "P1", "kind": "prd"}]}]}
            if tool == "register_agent":
                return {"agent_id": "GRPH-AW", "tools_off_limits": []}
            return {}

    client = Client()
    record = watcher.ServerRecord(client, REC, label="w")
    assert record.agent_id == ""
    assert record.rows()[0][0]["name"] == "P1"
    # The credential check reads agent_id off the record rows() just filled. It is empty
    # until then, so a first cycle that skipped this would adopt another credential's record.
    assert record.agent_id == "GRPH-AW"
    assert client.calls[0][0] == "register_agent"
    record.remove("P1", drain="P1")
    assert ("remove_from_drain", {"drain": "P1", "scope": "P1", "agent_id": "GRPH-AW"}) in [
        (t, kw) for t, kw in client.calls]


def test_rows_still_lists_drains_when_registration_is_refused():
    """A key that cannot plan must not hide the drain list: the cycle reports the refusal
    on the write, and an unreadable list would take nothing off on a guess."""
    class Client:
        def call(self, tool, **kw):
            if tool == "register_agent":
                raise ToolFailed("register_agent", "forbidden", "not a planner")
            if tool == "fleet_status":
                return {"drains": [{"name": "P1", "scopes": []}], "agents": []}
            return {}

    record = watcher.ServerRecord(Client(), REC, label="w")
    drains, agents = record.rows()
    assert record.agent_id == ""
    assert drains[0]["name"] == "P1"
    assert agents == []
