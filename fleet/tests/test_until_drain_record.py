"""`until --drain` reads the drain record every cycle; `--prd` / `--line` keep working (GRPH-2395).

PRD GRPH-P122 "Service reads the record": a scope added with `add_to_drain` to a RUNNING drain
is run on the next cycle, with no restart and no new key — the same planner and supervisor
clients mint every seat of every scope. A `--prd` or `--line` run creates or reuses its own
one-scope record, best effort, and otherwise runs exactly as it did.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gbfleet import service, until
from gbfleet.client import ToolFailed
from gbfleet.until import ConfigError, Report

KEY = "gbk_test_drain_record"


class Ledger:
    """The server's half: `fleet_status.drains` from a mutable record, and every call kept."""

    def __init__(self, scopes: list[dict] | None = None, name: str = "main"):
        self.record = {"id": "drn_1", "name": name, "scopes": list(scopes or [])}
        self.calls: list[tuple[str, dict]] = []
        self.refuse_add: str | None = None

    def add(self, key: str, kind: str = "prd", priority=None) -> None:
        self.record["scopes"].append({"scope": key, "kind": kind, "priority": priority})

    def remove(self, key: str) -> None:
        self.record["scopes"] = [s for s in self.record["scopes"] if s["scope"] != key]

    def call(self, tool, /, **kw):
        self.calls.append((tool, kw))
        if tool == "fleet_status":
            return {"agents": [], "drains": [json.loads(json.dumps(self.record))]}
        if tool == "get_prd":
            return {"id": kw["prd_id"]}
        if tool == "get_context":
            return {"maintenance_line": {"id": "GRPH-L1", "key": "GRPH-L1"}}
        if tool == "add_to_drain":
            if self.refuse_add:
                raise ToolFailed("add_to_drain", "validation", self.refuse_add)
            self.add(kw["scope"])
            return {"scopes": self.record["scopes"]}
        if tool == "mint_enrolment":
            return {"code": f"WORKER-{len(self.calls)}"}
        return {}

    def tools(self, name: str) -> list[dict]:
        return [kw for t, kw in self.calls if t == name]


def _scope(key, kind="prd", priority=None):
    return {"scope": key, "kind": kind, "priority": priority}


class Runs:
    """A one-scope `run` stand-in that mints the scoped seat `run` mints, through the client
    it was HANDED, and reports what the test scripts for that scope."""

    def __init__(self, ledger: Ledger, script=None):
        self.ledger = ledger
        self.script = script or {}
        self.seen: list[dict] = []

    def __call__(self, repo, factory, planner, supervisor, *, prd=None, line=None, **kw):
        key = prd or line
        self.seen.append({"scope": key, "prd": prd, "line": line, "planner": planner,
                          "supervisor": supervisor, "kw": kw})
        planner.call("mint_enrolment", agent_id="sup", role="worker",
                     **until._seat_scope(prd, line))
        step = self.script.get(key)
        got = step(len([s for s in self.seen if s["scope"] == key])) if callable(step) else step
        return got or Report(ok=True, reason="idle", exit=0)

    def scopes(self) -> list[str]:
        return [s["scope"] for s in self.seen]


def _drain(ledger, runs, **kw):
    sup = object()
    return until.run_drain(Path("/r"), None, ledger, sup, drain="main", run_one=runs,
                           **kw), sup


# ---- reading the record ------------------------------------------------------------------------

def test_the_record_is_found_by_name_or_id():
    ledger = Ledger([_scope("P1")])
    assert until.read_drain(ledger, "main")["id"] == "drn_1"
    assert until.read_drain(ledger, "drn_1")["name"] == "main"


def test_a_drain_the_project_does_not_have_names_how_one_is_made():
    with pytest.raises(ConfigError, match="add_to_drain"):
        until.read_drain(Ledger(), "other")


def test_a_server_without_the_record_is_refused_not_read_as_empty():
    class Old(Ledger):
        def call(self, tool, /, **kw):
            return {"agents": []}

    with pytest.raises(ConfigError, match="predates the drain record"):
        until.read_drain(Old(), "main")


def test_scopes_run_by_priority_then_in_the_order_added():
    record = {"scopes": [_scope("A"), _scope("B", priority=2), _scope("C", "line", 1),
                         _scope("D"), {"scope": "", "kind": "prd"}]}
    assert [s["scope"] for s in until.drain_scopes(record)] == ["C", "B", "A", "D"]


# ---- the acceptance: a scope added to a running drain ------------------------------------------

def test_a_prd_added_to_a_running_drain_is_minted_for_on_the_next_cycle_with_the_same_key():
    """Acceptance 1. P1 runs and starts work; meanwhile a planner adds P2. The next cycle's
    read names P2, and its seat is minted through the SAME planner client (one key), scoped
    to P2 — no restart, no new client.

    Sabotage: read the record once before the loop instead of every cycle; P2 never runs.
    """
    ledger = Ledger([_scope("P1")])

    def p1(n):
        if n == 1:
            ledger.add("P2")  # add_to_drain by a planner, mid-run
            return Report(ok=True, reason="idle", exit=0, spawned=1, minted=1)
        return None

    runs = Runs(ledger, {"P1": p1})
    report, sup = _drain(ledger, runs)
    assert runs.scopes() == ["P1", "P1", "P2"]
    p2 = [s for s in runs.seen if s["scope"] == "P2"][0]
    assert p2["planner"] is ledger and p2["supervisor"] is sup
    assert {"agent_id": "sup", "role": "worker", "scope": "P2"} in ledger.tools("mint_enrolment")
    assert report.ok and report.reason == "idle" and report.exit == 0
    assert report.drain == "main"
    assert [(r["scope"], r["cycle"]) for r in report.scopes] == [("P1", 1), ("P1", 2), ("P2", 2)]
    assert len(ledger.tools("fleet_status")) == 2, "one read of the record per cycle"


def test_a_scope_removed_from_the_record_is_not_run_again():
    ledger = Ledger([_scope("P1"), _scope("P2")])

    def p1(n):
        if n == 1:
            ledger.remove("P2")
            return Report(ok=True, reason="idle", exit=0, spawned=1)
        return None

    runs = Runs(ledger, {"P1": p1})
    _drain(ledger, runs)
    assert runs.scopes() == ["P1", "P2", "P1"]


def test_a_line_scope_runs_as_a_line_run_and_mints_a_line_seat():
    ledger = Ledger([_scope("GRPH-L1", "line")])
    runs = Runs(ledger)
    _drain(ledger, runs)
    assert runs.seen[0]["line"] == "GRPH-L1" and runs.seen[0]["prd"] is None
    assert ledger.tools("mint_enrolment")[0]["line"] == "GRPH-L1"


def test_the_drain_exits_once_a_whole_cycle_starts_nothing():
    ledger = Ledger([_scope("P1"), _scope("P2")])
    runs = Runs(ledger)
    report, _ = _drain(ledger, runs)
    assert runs.scopes() == ["P1", "P2"]
    assert report.reason == "idle" and report.exit == 0


def test_a_scope_local_ending_leaves_the_drain_running_the_rest():
    ledger = Ledger([_scope("P1"), _scope("P2")])
    runs = Runs(ledger, {"P1": Report(ok=False, reason="review-unsigned", exit=1)})
    report, _ = _drain(ledger, runs)
    assert runs.scopes() == ["P1", "P2"]
    assert report.reason == "review-unsigned" and report.exit == 1


def test_a_host_wide_ending_stops_the_drain_with_that_scopes_reason():
    ledger = Ledger([_scope("P1"), _scope("P2")])
    runs = Runs(ledger, {"P1": Report(ok=False, reason="vendor_limit", exit=1,
                                      detail="out of quota")})
    report, _ = _drain(ledger, runs)
    assert runs.scopes() == ["P1"]
    assert report.reason == "vendor_limit" and report.exit == 1
    assert "P1" in report.detail and "out of quota" in report.detail


def test_one_refused_scope_does_not_stop_the_others_but_all_refused_is_config():
    ledger = Ledger([_scope("P1"), _scope("P2")])
    refused = Report(ok=False, reason="config", exit=2, detail="not approved")
    runs = Runs(ledger, {"P1": refused})
    report, _ = _drain(ledger, runs)
    assert runs.scopes() == ["P1", "P2"] and report.exit == 0
    runs = Runs(ledger, {"P1": refused, "P2": refused})
    report, _ = _drain(ledger, runs)
    assert report.reason == "config" and report.exit == 2 and "P1: not approved" in report.detail


def test_a_drain_with_no_scopes_idles():
    report, _ = _drain(Ledger([]), Runs(Ledger()))
    assert report.ok and report.reason == "idle" and report.scopes == []


def test_an_unreadable_record_is_a_server_error_not_idle():
    class Down(Ledger):
        def call(self, tool, /, **kw):
            raise ToolFailed("fleet_status", "internal", "boom")

    report, _ = _drain(Down(), Runs(Ledger()))
    assert report.reason == "server_error" and report.exit == 1


def test_the_report_names_the_drain_and_each_scope_in_its_json():
    ledger = Ledger([_scope("P1")])
    report, _ = _drain(ledger, Runs(ledger))
    got = report.as_json()
    assert got["drain"] == "main"
    assert got["scopes"][0]["scope"] == "P1" and got["scopes"][0]["reason"] == "idle"
    assert "drain" not in Report(ok=True, reason="idle", exit=0).as_json()


def test_run_drain_refuses_a_scope_flag_beside_the_record():
    with pytest.raises(ValueError):
        until.run_drain(Path("/r"), None, Ledger(), object(), drain="main",
                        run_one=Runs(Ledger()), prd="P9")


def test_the_planner_may_write_its_one_scope_record():
    assert "add_to_drain" in until.PLANNER_TOOLS
    assert "fleet_status" in until.PLANNER_TOOLS


# ---- --prd / --line: a one-scope record, best effort -------------------------------------------

def test_a_prd_run_records_its_one_scope_drain_under_the_service_name():
    ledger = Ledger([])
    note = until.ensure_scope_record(ledger, prd="P7", name="drain-p7")
    assert ledger.tools("add_to_drain") == [{"drain": "drain-p7", "scope": "P7"}]
    assert "drain-p7" in note


def test_a_prd_already_in_a_drain_is_reused_not_added():
    ledger = Ledger([_scope("P7")])
    note = until.ensure_scope_record(ledger, prd="P7")
    assert ledger.tools("add_to_drain") == []
    assert "'main'" in note


def test_a_line_run_records_the_line_under_its_key():
    ledger = Ledger([])
    until.ensure_scope_record(ledger, line="")
    assert ledger.tools("add_to_drain") == [{"drain": "GRPH-L1", "scope": "GRPH-L1"}]


def test_a_refused_record_is_a_note_and_never_stops_the_run():
    """An unapproved PRD, coverage gaps, an old server, a key that may not plan: the run goes
    on exactly as it did before the record existed."""
    ledger = Ledger([])
    ledger.refuse_add = "P7 is draft, not approved"
    note = until.ensure_scope_record(ledger, prd="P7")
    assert "draft" in note and "as before" in note

    class Broken:
        def call(self, *a, **k):
            raise RuntimeError("no transport")

    assert "as before" in until.ensure_scope_record(Broken(), prd="P7")


# ---- the CLI and the service unit --------------------------------------------------------------

class _FakeGB:
    made: list = []

    def __init__(self, base_url, api_key, allowed=None, **_kw):
        self.allowed = allowed
        self.ledger = Ledger([_scope("P1")])
        _FakeGB.made.append(self)

    def call(self, tool, /, **kw):
        return self.ledger.call(tool, **kw)

    def close(self):
        pass


@pytest.fixture
def cli_env(monkeypatch):
    from gbfleet import cli

    _FakeGB.made = []
    monkeypatch.setenv("GBFLEET_API_KEY", KEY)
    monkeypatch.setattr(cli, "Graphban", _FakeGB)
    monkeypatch.setattr(cli, "make_adapter_factory", lambda *a, **k: object())
    return cli


def _until_argv(repo, *extra):
    return ["until", "--repo", str(repo), "--server", "http://gb.invalid",
            "--adapter", "gbagent", *extra]


def test_until_drain_runs_the_record_with_one_pair_of_clients(cli_env, monkeypatch, git_repo,
                                                              capsys):
    seen = []

    def fake_run(repo, factory, planner, supervisor, **kw):
        seen.append((kw.get("prd"), kw.get("line"), planner, supervisor))
        return Report(ok=True, reason="idle", exit=0)

    monkeypatch.setattr(cli_env, "run_until", fake_run)
    code = cli_env.main(_until_argv(git_repo, "--drain", "main"))
    assert code == 0
    assert [(p, ln) for p, ln, _, _ in seen] == [("P1", None)]
    planner, supervisor = seen[0][2], seen[0][3]
    assert planner.allowed == until.PLANNER_TOOLS and len(_FakeGB.made) == 2
    last = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert last["drain"] == "main" and last["scopes"][0]["scope"] == "P1"


@pytest.mark.parametrize("extra", [["--prd", "P1"], ["--line"], ["--seats-file", "x"]])
def test_until_drain_refuses_a_second_scope_source(cli_env, git_repo, extra, capsys):
    assert cli_env.main(_until_argv(git_repo, "--drain", "main", *extra)) == 2
    assert "--drain" in capsys.readouterr().err


def test_an_existing_prd_run_is_unchanged_and_records_its_scope(cli_env, monkeypatch, git_repo):
    """Acceptance 2. `--prd` still calls the one-scope `run` with its PRD, and the record is
    written beside it."""
    seen = []

    def fake_run(repo, factory, planner, supervisor, **kw):
        seen.append(kw)
        return Report(ok=True, reason="idle", exit=0)

    monkeypatch.setattr(cli_env, "run_until", fake_run)
    monkeypatch.setattr(until, "run_drain", lambda *a, **k: pytest.fail("not a drain run"))
    code = cli_env.main(_until_argv(git_repo, "--prd", "P5"))
    assert code == 0 and seen[0]["prd"] == "P5" and seen[0]["line"] is None
    planner = _FakeGB.made[0]
    assert planner.ledger.tools("add_to_drain") == [{"drain": "P5", "scope": "P5"}]


def test_an_existing_prd_run_whose_record_is_refused_still_runs(cli_env, monkeypatch, git_repo):
    seen = []
    monkeypatch.setattr(cli_env, "run_until",
                        lambda *a, **kw: seen.append(kw) or Report(ok=True, reason="idle", exit=0))
    real_init = _FakeGB.__init__

    def init(self, *a, **k):
        real_init(self, *a, **k)
        self.ledger.refuse_add = "P5 has coverage gaps"

    monkeypatch.setattr(_FakeGB, "__init__", init)
    assert cli_env.main(_until_argv(git_repo, "--prd", "P5")) == 0
    assert seen and seen[0]["prd"] == "P5"


def test_service_install_drain_puts_drain_on_the_unit(git_repo):
    plan = service.make_plan(
        ["--drain", "main", "--repo", str(git_repo), "--server", "http://gb.invalid",
         "--project", "p", "--adapter", "claude"], kind="systemd", binary="/opt/gbfleet",
        name="drain-main")
    assert service._value_of(plan.until_args, "--drain") == "main"


@pytest.mark.parametrize("scope", [["--prd", "P1"], ["--line"], ["--line=GRPH-L1"]])
def test_a_unit_with_drain_and_a_scope_flag_is_refused(git_repo, scope):
    with pytest.raises(service.Refused, match="--drain"):
        service.make_plan(
            ["--drain", "main", *scope, "--repo", str(git_repo), "--server", "http://x",
             "--project", "p", "--adapter", "claude"], kind="systemd", binary="/opt/gbfleet")


def test_service_install_drain_flag_reaches_the_until_args(monkeypatch, git_repo, capsys):
    from gbfleet import cli

    captured = {}

    def fake_plan(rest, **kw):
        captured["rest"] = rest
        raise service.Refused("stop here")

    monkeypatch.setattr(service, "make_plan", fake_plan)
    code = cli.main(["service", "install", "--name", "d", "--drain", "main", "--",
                     "--repo", str(git_repo), "--server", "http://x", "--adapter", "claude"])
    assert code == 2
    assert captured["rest"][:2] == ["--drain", "main"]
