"""`gbfleet drain remove` and `gbfleet drain rekey <name>` (GRPH-1976).

Nothing here touches the real machine. `conftest.nowhere_near_your_home` points
`service.CONFIG_DIR`, `unit_dir` and `env_path_for` at a per-test temp tree, and every test:

- sets `$HOME` and `$GRAPHBAN_HOME` to temp directories;
- replaces `service.host()` with launchd or systemd (each test runs on both) and `service._run`
  with the fake supervisor from `test_drain_create`, extended to restart and unload. Its
  start runs the unit's command once for real against a stub `gbfleet`, and then makes the
  service's FIRST CALL: it reads the env file the unit points at and presents that key to the
  fake ledger. That call is the fake first-call signal `rekey` waits for (`last_used`). On
  launchd the fake keeps which labels are loaded: `print` finds only those, a bootstrap of a
  label it still has is refused the way macOS refuses it, and `lingers` keeps a booted-out
  job for that many `print` polls (GRPH-2799);
- replaces `service.time` with a clock only `sleep` moves, so a wait that runs out ends on
  the real `service.UNLOAD_WINDOW` and takes no wall time;
- replaces `drain.open_ledger` with a fake ledger that mints `gb_test_<hex>` keys, records
  every mint, revoke and call, and refuses a call with a revoked key the way the server does.

Every checkout and every key lives under the test's `tmp_path`.
"""
from __future__ import annotations

import os
import secrets
import socket
import subprocess
import time
from pathlib import Path

import pytest

from gbfleet import client as client_mod
from gbfleet import drain
from gbfleet import service
from gbfleet.cli import main

from test_drain_create import FakeSupervisor

posix_only = pytest.mark.skipif(os.name == "nt", reason="launchd / systemd units and a /bin/sh stub")
pytestmark = posix_only

PRD = "GRPH-P96"
#: The listing's display fragment: `gb_test_` and four hex characters, the server's shape.
PREFIX_LEN = len("gb_test_") + 4


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout.strip()


# ---- fakes --------------------------------------------------------------------------------

class KeyRefused(RuntimeError):
    """What the server answers a revoked or unknown key: 401."""


class FakeLedger:
    """The server's key registry, as the session sees it. Holds plaintexts only to play the
    server's hash check; nothing it returns from `list_keys` carries one."""

    def __init__(self) -> None:
        self.keys: dict[str, dict] = {}
        self.events: list[tuple[str, str]] = []
        self.minted: list[tuple[str, str, str]] = []
        self.opened: list[str] = []

    def add(self, key: str, label: str = "shared") -> str:
        key_id = f"key_{len(self.keys) + 1:02d}"
        self.keys[key_id] = {"id": key_id, "name": label, "prefix": key[:PREFIX_LEN],
                             "revoked": False, "last_used": None, "plaintext": key}
        return key_id

    def fresh_key(self) -> str:
        """A new random key whose display prefix no other key here shares.

        The prefix is only `PREFIX_LEN` chars (4 random hex), so two random keys collide on it
        about once in 65536 runs. `remove`/`rekey` rightly refuse to revoke a key whose prefix
        another drain's key shares, so a collision made a test exit non-zero at random on CI
        (GRPH-3413). The tests that want a collision build one on purpose (`twin`)."""
        taken = {row["prefix"] for row in self.keys.values()}
        while True:
            key = "gb_test_" + secrets.token_hex(16)
            if key[:PREFIX_LEN] not in taken:
                return key

    def open(self, server: str) -> "FakeLedger":
        self.opened.append(server)
        return self

    def mint_prd_key(self, prd: str, label: str, *, project: str = "") -> dict:
        key = self.fresh_key()
        key_id = self.add(key, label)
        self.minted.append((prd, label, project))
        self.events.append(("mint", key_id))
        return {"id": key_id, "plaintext": key, "project_id": project}

    def list_keys(self) -> list[dict]:
        return [{k: v for k, v in row.items() if k != "plaintext"} for row in self.keys.values()]

    def revoke_key(self, key_id: str) -> None:
        self.keys[key_id]["revoked"] = True
        self.events.append(("revoke", key_id))

    def call(self, key: str) -> str:
        """An authenticated call with `key`. Refused for a revoked or unknown key."""
        for row in self.keys.values():
            if row["plaintext"] == key:
                if row["revoked"]:
                    raise KeyRefused(f"{row['id']} is revoked")
                row["last_used"] = row["last_used"] or "2026-11-27T00:00:00Z"
                self.events.append(("call", row["id"]))
                return row["id"]
        raise KeyRefused("unknown key")

    def id_of(self, key: str) -> str:
        return next(r["id"] for r in self.keys.values() if r["plaintext"] == key)

    def plaintexts(self) -> list[str]:
        return [row["plaintext"] for row in self.keys.values()]


class Supervisor(FakeSupervisor):
    """`FakeSupervisor` plus restart and unload. A start runs the unit once, then makes the
    service's first call with whatever key the unit's env file holds at that moment."""

    def __init__(self, kind: str, ledger: FakeLedger) -> None:
        super().__init__(kind)
        self.ledger = ledger
        #: Set False to model a service that never comes up on its new key.
        self.calls_home = True
        self.unloaded: list[str] = []
        #: Every start that took. A refused launchd bootstrap is not one.
        self.restarted: list[str] = []
        #: The labels launchd has. `_install` adds one, as `drain create` leaves it loaded.
        self.loaded: set[str] = set()
        #: Bootout is asynchronous on launchd: how many `print` polls after it still find
        #: the old job. `float("inf")` is a job that never leaves. 0 drops it at once.
        self.lingers: float = 0
        self._leaving: dict[str, float] = {}

    def __call__(self, cmd: list[str], timeout: float = 20.0) -> tuple[int, str]:
        if cmd[:3] == ["launchctl", "kickstart", "-k"]:
            # GRPH-2601: on a job in "spawn scheduled" kickstart blocks until
            # ThrottleInterval. Nothing in a restart may reach for it.
            self.calls.append(list(cmd))
            raise AssertionError("launchctl kickstart -k hangs on a throttled job")
        if cmd[:2] == ["launchctl", "print"]:
            self.calls.append(list(cmd))
            label = cmd[2].split("/", 2)[2]
            if label in self._leaving:
                if self._leaving[label] <= 0:
                    del self._leaving[label]
                    self.loaded.discard(label)
                else:
                    self._leaving[label] -= 1
            if label in self.loaded:
                return 0, f"{cmd[2]} = {{\n\tstate = spawn scheduled\n}}"
            # What macOS prints, exit 113, for a label it does not have.
            return 113, f'Bad request.\nCould not find service "{label}" in domain for user gui'
        if cmd[:2] == ["launchctl", "bootstrap"]:
            name = Path(cmd[3]).name[len(service.LABEL_PREFIX) + 1:-len(".plist")]
            if service.label_for(name) in self.loaded:
                # The old job is still there: nothing starts and nothing reads the env file.
                self.calls.append(list(cmd))
                return 5, "Bootstrap failed: 5: Input/output error"
            self.restarted.append(name)
            code, said = super().__call__(cmd, timeout)
            self.loaded.add(service.label_for(name))
            self._first_call(name)
            return code, said
        if cmd[:3] == ["systemctl", "--user", "restart"]:
            self.calls.append(list(cmd))
            name = cmd[3][len(service.UNIT_PREFIX):-len(".service")]
            self.restarted.append(name)
            self._first_run_systemd(cmd[3])
            self._first_call(name)
            return 0, ""
        if cmd[:2] == ["launchctl", "bootout"]:
            label = cmd[2].split("/", 2)[2]
            self.unloaded.append(label[len(service.LABEL_PREFIX) + 1:])
            if self.lingers > 0 and label in self.loaded:
                self._leaving[label] = self.lingers
            else:
                self.loaded.discard(label)
        if cmd[:4] == ["systemctl", "--user", "disable", "--now"]:
            self.unloaded.append(cmd[4][len(service.UNIT_PREFIX):-len(".service")])
        return super().__call__(cmd, timeout)

    def _first_call(self, name: str) -> None:
        if not self.calls_home:
            return
        key = drain._read_key(service.env_path_for(name))
        try:
            self.ledger.call(key)
        except KeyRefused:
            pass


class Clock:
    """`service.time` with a clock that only `sleep` moves; everything else is `time`'s."""

    def __init__(self) -> None:
        self.start = self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    @property
    def waited(self) -> float:
        return self.now - self.start

    def __getattr__(self, name: str):
        return getattr(time, name)


# ---- the world ----------------------------------------------------------------------------

@pytest.fixture(params=["launchd", "systemd"])
def kind(request) -> str:
    return request.param


@pytest.fixture
def world(tmp_path, monkeypatch, kind):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GRAPHBAN_HOME", str(tmp_path / "graphban"))
    monkeypatch.setattr(service, "host", lambda: service.Host(kind))
    monkeypatch.setattr(service, "linger", lambda: True)
    monkeypatch.setattr(service, "SETTLE", 0)
    monkeypatch.setattr(service, "HEALTH_WINDOW", 0)
    monkeypatch.setattr(service, "HEALTH_POLL", 0)
    monkeypatch.setattr(drain, "FIRST_CALL_WINDOW", 0)
    monkeypatch.setattr(drain, "FIRST_CALL_POLL", 0)
    ledger = FakeLedger()
    monkeypatch.setattr(drain, "open_ledger", ledger.open)
    fake = Supervisor(kind, ledger)
    monkeypatch.setattr(service, "_run", fake)
    clock = Clock()
    monkeypatch.setattr(service, "time", clock)

    stub = tmp_path / "bin" / "gbfleet"
    stub.parent.mkdir()
    stub.write_text(
        "#!/bin/sh\n"
        'echo "gbfleet $*"\n'
        'if [ -n "$GBFLEET_API_KEY" ]; then echo "key: present (${#GBFLEET_API_KEY} chars)"; fi\n'
        "echo '{\"reason\": \"idle\", \"exit\": 0}'\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setattr(service, "_this_gbfleet", lambda: str(stub))

    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "config", "user.email", "t@example.invalid")
    _git(seed, "config", "user.name", "T")
    (seed / "README.md").write_text("x\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-qm", "first")
    _git(seed, "push", "-q", str(origin), "main")
    return {"kind": kind, "tmp": tmp_path, "origin": origin, "stub": stub, "fake": fake,
            "ledger": ledger, "clock": clock}


def _install(world, name: str, key: str, *, marker: str | None = None,
             record_id: bool = True) -> Path:
    """A drain the way `drain create` leaves it: a clone (marked `marker`), a unit, an env
    file. `record_id=False` is a drain someone set up by hand with a copied key."""
    repo = world["tmp"] / "checkouts" / name
    repo.parent.mkdir(exist_ok=True)
    subprocess.run(["git", "clone", "-q", str(world["origin"]), str(repo)], check=True)
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "T")
    if marker is not None:
        drain._write_marker(repo, marker)
    plan = service.make_plan(
        ["--repo", str(repo), "--server", "http://ledger.invalid:9", "--project", "proj",
         "--adapter", "claude", "--prd", PRD],
        name=name, kind=world["kind"], binary=str(world["stub"]))
    plan.unit_path.parent.mkdir(parents=True, exist_ok=True)
    plan.log_path.parent.mkdir(parents=True, exist_ok=True)
    plan.unit_path.write_bytes(service.render(plan))
    service.write_env(plan, key)
    if world["kind"] == "launchd":
        world["fake"].loaded.add(plan.label)
    if record_id:
        drain._record_key_id(name, world["ledger"].id_of(key))
    return repo


def _key(world) -> str:
    key = world["ledger"].fresh_key()
    world["ledger"].add(key)
    return key


def _cli(capsys, *argv: str) -> tuple[int, str, str]:
    code = main(["drain", *argv])
    got = capsys.readouterr()
    return code, got.out, got.err


def _unpushed(repo: Path) -> None:
    (repo / "work.txt").write_text("mine\n", encoding="utf-8")
    _git(repo, "add", "work.txt")
    _git(repo, "commit", "-qm", "work nobody pushed")


# ---- clause 1: remove revokes, uninstalls, keeps a checkout with unpushed work ------------

@pytest.mark.parametrize("spoil", ["unpushed", "uncommitted"])
def test_remove_revokes_uninstalls_and_keeps_a_checkout_with_unpushed_work(world, capsys, spoil):
    key = _key(world)
    repo = _install(world, "d1", key, marker="d1")
    world["ledger"].call(key)  # the key works before
    if spoil == "unpushed":
        _unpushed(repo)
    else:
        (repo / "README.md").write_text("edited, not committed\n", encoding="utf-8")

    code, out, err = _cli(capsys, "remove", "d1")
    assert code == 0, err
    with pytest.raises(KeyRefused):
        world["ledger"].call(key)
    assert ("revoke", world["ledger"].id_of(key)) in world["ledger"].events
    assert "d1" in world["fake"].unloaded
    assert not service.unit_path_for("d1", world["kind"]).exists()
    assert not service.env_path_for("d1").exists()
    assert not drain.key_id_path("d1").exists()
    assert repo.is_dir() and (repo / "README.md").exists()
    assert f"checkout: kept {repo}" in out
    assert ("unpushed commit" if spoil == "unpushed" else "uncommitted changes") in out


# ---- clause 2: remove deletes a clean checkout it owns, keeps and names any other ---------

def test_remove_deletes_a_clean_checkout_whose_marker_names_the_drain(world, capsys):
    key = _key(world)
    repo = _install(world, "d2", key, marker="d2")
    code, out, err = _cli(capsys, "remove", "d2")
    assert code == 0, err
    assert not repo.exists()
    assert f"checkout: deleted {repo}" in out
    assert repo.parent.is_dir(), "only the checkout goes, not its parent"


@pytest.mark.parametrize("marker", [None, "someone-else"])
def test_remove_keeps_and_names_a_checkout_with_no_marker_or_another_drains(
        world, capsys, marker):
    key = _key(world)
    repo = _install(world, "d3", key, marker=marker)
    code, out, err = _cli(capsys, "remove", "d3")
    assert code == 0, err
    assert repo.is_dir() and (repo / ".git").is_dir()
    assert f"checkout: kept {repo}" in out
    assert ("no .git/gbfleet-drain marker" if marker is None
            else "names drain 'someone-else'") in out
    with pytest.raises(KeyRefused):
        world["ledger"].call(key)


def test_remove_does_not_revoke_a_key_another_drain_still_holds(world, capsys):
    shared = _key(world)
    _install(world, "a", shared, marker="a", record_id=False)
    _install(world, "b", shared, marker="b", record_id=False)
    code, out, err = _cli(capsys, "remove", "a")
    assert code == 0, err
    assert "key: NOT revoked" in out and "b" in out
    assert world["ledger"].call(shared)
    assert service.env_path_for("b").exists()


def test_remove_with_no_session_changes_nothing(world, capsys, monkeypatch):
    key = _key(world)
    repo = _install(world, "d4", key, marker="d4")
    monkeypatch.setattr(drain, "open_ledger", client_mod.LedgerSession.open)
    code, _out, err = _cli(capsys, "remove", "d4")
    assert code == drain.EXIT_NO_SESSION and "login" in err
    assert service.unit_path_for("d4", world["kind"]).exists()
    assert service.env_path_for("d4").exists() and repo.exists()
    assert world["fake"].unloaded == []


# ---- clause 3: rekey leaves the service running on a new key, the old one revoked ---------

def test_rekey_runs_the_service_on_a_new_key_and_revokes_the_old_after_its_first_call(
        world, capsys):
    ledger = world["ledger"]
    old = _key(world)
    _install(world, "d5", old, marker="d5")
    old_id = ledger.id_of(old)

    code, out, err = _cli(capsys, "rekey", "d5")
    assert code == 0, err
    new = drain._read_key(service.env_path_for("d5"))
    assert new and new != old
    new_id = ledger.id_of(new)
    assert ledger.minted == [(PRD, f"d5@{socket.gethostname()}", "proj")]
    assert drain.key_id_path("d5").read_text(encoding="utf-8").strip() == new_id
    assert world["fake"].restarted == ["d5"]
    assert service.unit_path_for("d5", world["kind"]).exists()
    # The restarted service called home with the new key BEFORE the old one was revoked.
    events = ledger.events
    assert events.index(("call", new_id)) < events.index(("revoke", old_id))
    assert ledger.call(new) == new_id
    with pytest.raises(KeyRefused):
        ledger.call(old)
    assert f"old key: revoked ({old_id})" in out


def test_rekey_leaves_the_old_key_alive_when_the_new_one_is_never_used(world, capsys):
    ledger = world["ledger"]
    old = _key(world)
    _install(world, "d6", old, marker="d6")
    world["fake"].calls_home = False
    code, out, err = _cli(capsys, "rekey", "d6")
    # The old key is alive and only the person can retire it now: exit 4 with its id.
    assert code == drain.EXIT_MANUAL_REVOKE, (out, err)
    assert "old key is left alive" in err
    lines = [line for line in out.splitlines() if line.startswith("manual_revoke_needed:")]
    assert lines == [f"manual_revoke_needed: {ledger.id_of(old)}"], out
    assert ledger.call(old)
    assert not any(e[0] == "revoke" for e in ledger.events)


# ---- GRPH-1983: a failed restart never advises revoking the key the old service runs on ----

_RESTARTS = (["launchctl", "bootout"], ["systemctl", "--user", "restart"])
_RELOADS = (["launchctl", "bootstrap"], ["systemctl", "--user", "enable", "--now"])


def _failing(world, monkeypatch, *, reload_ok: bool = False):
    """The supervisor refuses the restart, and the reload too unless `reload_ok`.

    A bootout launchd refuses is a job it does not have, so on launchd nothing is loaded.
    """
    fake = world["fake"]
    fake.loaded.clear()

    def run(cmd: list[str], timeout: float = 20.0) -> tuple[int, str]:
        if any(cmd[:len(p)] == p for p in _RESTARTS):
            fake.calls.append(list(cmd))
            return 1, "restart refused"
        if not reload_ok and any(cmd[:len(p)] == p for p in _RELOADS):
            fake.calls.append(list(cmd))
            return 5, "load refused"
        return fake(cmd, timeout)

    monkeypatch.setattr(service, "_run", run)


def test_a_failed_restart_and_reload_exits_1_and_keeps_the_old_key_in_use(
        world, capsys, monkeypatch):
    ledger = world["ledger"]
    old = _key(world)
    _install(world, "d9", old, marker="d9")
    old_id = ledger.id_of(old)
    _failing(world, monkeypatch)

    code, out, err = _cli(capsys, "rekey", "d9")
    assert code == 1, (out, err)
    assert drain.MANUAL_REVOKE_LINE not in out + err
    if world["kind"] == "launchd":
        # Nothing is loaded, so neither stream says a service is running on the old key.
        assert "d9: installed but NOT loaded" in err
        assert "`gbfleet service install --name d9`" in err
        assert "running service" not in out + err
        assert "old key: NOT revoked, the drain starts on it when it is loaded again" in out
    else:
        assert "old key is still in use by the running service" in err
        assert "old key: still in use by the running service, NOT revoked" in out
    assert "new key was not adopted" in err
    # The env file and the record are back on the old key, which is alive.
    assert drain._same_key(drain._read_key(service.env_path_for("d9")), old)
    assert drain.key_id_path("d9").read_text(encoding="utf-8").strip() == old_id
    assert ledger.call(old) == old_id
    # The minted key was never used and is revoked, by id.
    (new_id,) = [k for k in ledger.keys if k != old_id]
    assert ("revoke", new_id) in ledger.events
    assert ("revoke", old_id) not in ledger.events
    assert f"new key: unused, revoked ({new_id})" in out


def test_a_failed_restart_names_the_unused_new_key_when_its_revoke_fails(
        world, capsys, monkeypatch):
    ledger = world["ledger"]
    old = _key(world)
    _install(world, "d10", old, marker="d10")
    old_id = ledger.id_of(old)
    _failing(world, monkeypatch)
    monkeypatch.setattr(drain, "open_ledger", lambda server: _ServerError(ledger))

    code, out, err = _cli(capsys, "rekey", "d10")
    assert code == 1, (out, err)
    assert drain.MANUAL_REVOKE_LINE not in out + err
    (new_id,) = [k for k in ledger.keys if k != old_id]
    assert f"new key: unused, left ALIVE ({new_id})" in out
    assert not ledger.keys[old_id]["revoked"]


def test_a_failed_restart_that_the_reload_recovers_keeps_the_existing_paths(
        world, capsys, monkeypatch):
    """The reload took, so the service read the new env file: the normal verdicts apply."""
    ledger = world["ledger"]
    old = _key(world)
    _install(world, "d11", old, marker="d11")
    old_id = ledger.id_of(old)
    _failing(world, monkeypatch, reload_ok=True)
    world["fake"].calls_home = False

    code, out, err = _cli(capsys, "rekey", "d11")
    # Up on the new key's env file but no call seen yet: the existing exit-4 path.
    assert code == drain.EXIT_MANUAL_REVOKE, (out, err)
    assert f"{drain.MANUAL_REVOKE_LINE} {old_id}" in out
    assert not any(e[0] == "revoke" for e in ledger.events)


def test_rekey_of_a_spawn_scheduled_launchd_drain_never_kickstarts(world, capsys):
    """GRPH-2601: the restart is bootout then bootstrap; kickstart -k would hang."""
    if world["kind"] != "launchd":
        pytest.skip("launchd only")
    ledger = world["ledger"]
    old = _key(world)
    _install(world, "d12", old, marker="d12")
    fake = world["fake"]

    code, out, err = _cli(capsys, "rekey", "d12")
    assert code == 0, (out, err)
    assert not any(c[:2] == ["launchctl", "kickstart"] for c in fake.calls), fake.calls
    verbs = [c[1] for c in fake.calls if c[:1] == ["launchctl"] and c[1] != "print"]
    assert verbs[-2:] == ["bootout", "bootstrap"], fake.calls
    assert fake.restarted == ["d12"]
    assert f"old key: revoked ({ledger.id_of(old)})" in out


def test_a_spawn_scheduled_drain_whose_bootstrap_fails_does_not_adopt_the_new_key(
        world, capsys, monkeypatch):
    if world["kind"] != "launchd":
        pytest.skip("launchd only")
    ledger = world["ledger"]
    old = _key(world)
    _install(world, "d13", old, marker="d13")
    old_id = ledger.id_of(old)
    fake = world["fake"]

    def run(cmd: list[str], timeout: float = 20.0) -> tuple[int, str]:
        if cmd[:2] == ["launchctl", "bootstrap"]:
            fake.calls.append(list(cmd))
            return 5, "Bootstrap failed: 5: Input/output error"
        return fake(cmd, timeout)

    monkeypatch.setattr(service, "_run", run)
    code, out, err = _cli(capsys, "rekey", "d13")
    assert code == 1, (out, err)
    assert not any(c[:2] == ["launchctl", "kickstart"] for c in fake.calls), fake.calls
    # Retried until the bound, not once: the old job had left and launchd still said no.
    assert len([c for c in fake.calls if c[:2] == ["launchctl", "bootstrap"]]) > 2
    assert world["clock"].waited >= service.UNLOAD_WINDOW, "gave up before the bound"
    assert "d13: installed but NOT loaded" in err
    assert "Bootstrap failed: 5: Input/output error" in err
    assert "`gbfleet service install --name d13`" in err
    assert "new key was not adopted" in err
    assert drain._same_key(drain._read_key(service.env_path_for("d13")), old)
    assert drain.key_id_path("d13").read_text(encoding="utf-8").strip() == old_id
    assert ("revoke", old_id) not in ledger.events


# ---- GRPH-2799: rekey waits out launchd's asynchronous bootout ------------------------------

def _launchctl_verbs(fake: Supervisor) -> list[str]:
    return [c[1] for c in fake.calls if c[:1] == ["launchctl"]]


def test_rekey_waits_for_a_busy_launchd_drain_to_leave_before_it_bootstraps(world, capsys):
    """The old job stays for two `print` polls after bootout, as a drain reaping its children
    does. Rekey bootstraps only once it is gone, and the drain comes up on the new key.

    Sabotage: in `drain.restart`, bootstrap straight after bootout and retry once (what it did
    before). Both bootstraps hit the old job, and this rekey exits 1 with nothing loaded.
    """
    if world["kind"] != "launchd":
        pytest.skip("launchd only")
    ledger = world["ledger"]
    old = _key(world)
    _install(world, "d14", old, marker="d14")
    old_id = ledger.id_of(old)
    fake = world["fake"]
    fake.lingers = 2

    code, out, err = _cli(capsys, "rekey", "d14")
    assert code == 0, (out, err)
    assert _launchctl_verbs(fake) == ["bootout", "print", "print", "print", "bootstrap"]
    assert fake.restarted == ["d14"]
    assert service.label_for("d14") in fake.loaded, "the drain was left unloaded"
    new = drain._read_key(service.env_path_for("d14"))
    assert new and not drain._same_key(new, old)
    events = ledger.events
    assert events.index(("call", ledger.id_of(new))) < events.index(("revoke", old_id))
    assert f"old key: revoked ({old_id})" in out


def test_rekey_of_a_launchd_drain_that_never_leaves_says_not_loaded_and_keeps_the_old_key(
        world, capsys):
    """The bound runs out with the old job still there: installed but NOT loaded, the command
    that loads it, and a new key nobody adopted.

    Sabotage: in `drain.restart`, ignore the False from `service._bootout_and_bootstrap`.
    Rekey then waits for a first call that cannot come and asks for the OLD key to be revoked
    by hand, the key the drain needs to start again.
    """
    if world["kind"] != "launchd":
        pytest.skip("launchd only")
    ledger = world["ledger"]
    old = _key(world)
    _install(world, "d15", old, marker="d15")
    old_id = ledger.id_of(old)
    fake = world["fake"]
    fake.lingers = float("inf")

    code, out, err = _cli(capsys, "rekey", "d15")
    assert code == 1, (out, err)
    assert world["clock"].waited >= service.UNLOAD_WINDOW, "gave up before the bound"
    assert "bootstrap" not in _launchctl_verbs(fake), "bootstrapped onto the old job"
    assert fake.restarted == []
    assert "d15: installed but NOT loaded" in err
    assert "`gbfleet service install --name d15`" in err
    assert "new key was not adopted" in err
    assert "running service" not in out + err
    assert drain.MANUAL_REVOKE_LINE not in out + err
    # The env file and the record are back on the old key, alive, for that install to use.
    assert drain._same_key(drain._read_key(service.env_path_for("d15")), old)
    assert drain.key_id_path("d15").read_text(encoding="utf-8").strip() == old_id
    assert ledger.call(old) == old_id
    (new_id,) = [k for k in ledger.keys if k != old_id]
    assert ("revoke", new_id) in ledger.events
    assert ("revoke", old_id) not in ledger.events
    assert "old key: NOT revoked, the drain starts on it when it is loaded again" in out


def test_restart_has_no_launchd_reload_of_its_own(world, monkeypatch):
    """`drain.restart` hands launchd to `service._bootout_and_bootstrap` and issues nothing.

    Sabotage: put a `launchctl bootout` / `bootstrap` back in `drain.restart`; the fake
    supervisor records it.
    """
    if world["kind"] != "launchd":
        pytest.skip("launchd only")
    _install(world, "d16", _key(world), marker="d16")
    asked: list[tuple[str, Path]] = []

    def reload(label: str, unit: Path) -> tuple[bool, str]:
        asked.append((label, unit))
        return True, "ok"

    monkeypatch.setattr(service, "_bootout_and_bootstrap", reload)
    assert drain.restart("d16", "launchd") == "ok"
    assert asked == [(service.label_for("d16"), service.unit_path_for("d16", "launchd"))]
    assert world["fake"].calls == []


def test_rekey_where_launchd_has_no_numeric_uid_is_refused_not_a_traceback(
        world, capsys, monkeypatch):
    """`service._bootout_and_bootstrap` refuses with `service.Refused`, which is not the
    `drain.Refused` rekey catches.

    Sabotage: drop the `except service.Refused` in `drain.restart`; rekey raises.
    """
    if world["kind"] != "launchd":
        pytest.skip("launchd only")
    ledger = world["ledger"]
    old = _key(world)
    _install(world, "d17", old, marker="d17")
    monkeypatch.setattr(service, "_launchd_gui_domain", lambda: None)

    code, out, err = _cli(capsys, "rekey", "d17")
    assert code == 1, (out, err)
    assert "os.getuid is absent" in err
    assert "The old key is left alive" in err
    assert _launchctl_verbs(world["fake"]) == []
    assert not any(e[0] == "revoke" for e in ledger.events)
    assert ledger.call(old)


class _ServerError:
    """A revoke the server answers with an error; every other call goes to the fake ledger."""

    def __init__(self, ledger: FakeLedger) -> None:
        self.ledger = ledger

    def __getattr__(self, attr):
        return getattr(self.ledger, attr)

    def revoke_key(self, key_id: str) -> None:
        raise client_mod.ToolFailed("revoke_key", "server_error", "500 from the server")


@pytest.mark.parametrize("verb", ["remove", "rekey"])
def test_a_failed_revoke_exits_1_and_names_the_key_still_alive(world, capsys, monkeypatch, verb):
    ledger = world["ledger"]
    old = _key(world)
    old_id = ledger.id_of(old)
    _install(world, "f1", old, marker="f1")
    monkeypatch.setattr(drain, "open_ledger", lambda server: _ServerError(ledger))
    code, out, err = _cli(capsys, verb, "f1")
    assert code == 1, (out, err)
    assert f"{old_id} was NOT revoked and is still ALIVE" in err
    assert "manual_revoke_needed" not in out + err
    assert ledger.call(old)


# ---- which server is asked: the unit's, or the one a failed uninstall saved (GRPH-2814) ----

#: The `--server` `_install` writes into the unit, and a default login that is another server.
UNIT_SERVER = "http://ledger.invalid:9"
DEFAULT_SERVER = "http://default.invalid"


def _failed_uninstall(world, capsys, monkeypatch, name: str) -> None:
    """`service uninstall` whose revoke the server refuses: the unit goes, the key file, its
    id and the server the unit named are kept (GRPH-2800). The ledger is the fake again after."""
    ledger = world["ledger"]

    def refusing(server: str) -> _ServerError:
        ledger.opened.append(server)
        return _ServerError(ledger)

    monkeypatch.setattr(drain, "open_ledger", refusing)
    assert main(["service", "uninstall", "--name", name]) == 1
    capsys.readouterr()
    monkeypatch.setattr(drain, "open_ledger", ledger.open)
    assert not service.unit_path_for(name, world["kind"]).exists()
    assert service.env_path_for(name).exists() and drain.key_id_path(name).exists()
    ledger.opened.clear()
    world["fake"].unloaded.clear()


def test_remove_asks_the_server_the_unit_names_not_the_default_login(world, capsys, monkeypatch):
    """Sabotage: make `drain._key_server` return `client_mod.gban_url()` and `opened` is the
    default login, so this test fails."""
    monkeypatch.setattr(client_mod, "gban_url", lambda: DEFAULT_SERVER)
    key = _key(world)
    _install(world, "s1", key, marker="s1")
    code, _out, err = _cli(capsys, "remove", "s1")
    assert code == 0, err
    assert world["ledger"].opened == [UNIT_SERVER], "remove asked another server than the unit's"
    assert ("revoke", world["ledger"].id_of(key)) in world["ledger"].events


def test_remove_after_a_failed_uninstall_revoke_asks_the_server_that_uninstall_saved(
        world, capsys, monkeypatch):
    """The unit is gone, so nothing but `<name>.revoke-server` says where the key lives.

    Sabotage: read the server in `drain.remove` as `value_of(args, "--server") or gban_url()`
    again and `opened` is the default login; keep `<name>.revoke-server` out of the unlink
    loop and the last assertion fails."""
    ledger = world["ledger"]
    monkeypatch.setattr(client_mod, "gban_url", lambda: DEFAULT_SERVER)
    key = _key(world)
    _install(world, "s2", key, marker="s2")
    _failed_uninstall(world, capsys, monkeypatch, "s2")
    saved = service.revoke_server_path("s2")
    assert saved.read_text(encoding="utf-8").strip() == UNIT_SERVER
    assert ledger.call(key), "the failed uninstall left the key alive"

    code, out, err = _cli(capsys, "remove", "s2")
    assert code == 0, (out, err)
    assert ledger.opened == [UNIT_SERVER], "remove guessed the default login"
    assert f"key: revoked ({ledger.id_of(key)})" in out
    with pytest.raises(KeyRefused):
        ledger.call(key)
    assert not service.env_path_for("s2").exists()
    assert not drain.key_id_path("s2").exists()
    assert not saved.exists(), "the record of the server outlived the record of the key"


def test_remove_with_no_unit_and_no_saved_server_asks_none_and_changes_nothing(
        world, capsys, monkeypatch):
    """A key file an earlier version kept: no unit, no `<name>.revoke-server`. The default
    login may be another server, which calls a live key "not one of your keys".

    Sabotage: return `client_mod.gban_url()` from `drain._key_server` when the file is missing
    and a server is opened and the env file deleted, so this test fails."""
    ledger = world["ledger"]
    monkeypatch.setattr(client_mod, "gban_url", lambda: DEFAULT_SERVER)
    key = _key(world)
    repo = _install(world, "s3", key, marker="s3")
    service.unit_path_for("s3", world["kind"]).unlink()
    env, record = service.env_path_for("s3"), drain.key_id_path("s3")

    code, out, err = _cli(capsys, "remove", "s3")
    assert code == drain.EXIT_REFUSED, (out, err)
    assert ledger.opened == [], "a server was guessed"
    assert world["fake"].unloaded == []
    assert env.exists() and record.exists() and repo.exists()
    assert ledger.call(key)
    assert "nothing was changed" in err and "s3.revoke-server" in err
    assert f"key {ledger.id_of(key)}" in err and str(env) in err and str(record) in err
    assert key not in out + err


def test_a_failed_revoke_keeps_the_key_file_and_a_second_remove_revokes_it(
        world, capsys, monkeypatch):
    """Revoke, then delete. The unit goes either way, so the server it named is saved for the
    retry, which has no unit to read it from.

    Sabotage: call `service.uninstall(name, kind=kind)` without `keep_env=failed` in
    `drain.remove` and the env file is gone after the first run; drop the write of
    `<name>.revoke-server` there and the second run refuses instead of revoking."""
    ledger = world["ledger"]
    monkeypatch.setattr(client_mod, "gban_url", lambda: DEFAULT_SERVER)
    key = _key(world)
    key_id = ledger.id_of(key)
    _install(world, "s4", key, marker="s4")
    env, record = service.env_path_for("s4"), drain.key_id_path("s4")
    monkeypatch.setattr(drain, "open_ledger", lambda server: _ServerError(ledger))

    code, out, err = _cli(capsys, "remove", "s4")
    assert code == 1, (out, err)
    assert f"{key_id} was NOT revoked and is still ALIVE on {UNIT_SERVER}" in err
    assert "gbfleet drain remove s4" in err, "the message does not say how to retry"
    assert not service.unit_path_for("s4", world["kind"]).exists(), "the service still runs"
    assert env.exists() and record.exists(), "the key file went while its key is alive"
    assert service.revoke_server_path("s4").read_text(encoding="utf-8").strip() == UNIT_SERVER
    assert ledger.call(key)
    assert key not in out + err

    monkeypatch.setattr(drain, "open_ledger", ledger.open)
    code, out, err = _cli(capsys, "remove", "s4")
    assert code == 0, (out, err)
    assert ledger.opened == [UNIT_SERVER], "the retry asked another server"
    assert f"key: revoked ({key_id})" in out
    with pytest.raises(KeyRefused):
        ledger.call(key)
    assert not env.exists() and not record.exists()
    assert not service.revoke_server_path("s4").exists()


def test_a_failed_revoke_after_a_failed_uninstall_still_keeps_the_key_file(
        world, capsys, monkeypatch):
    """The unit is already gone: the second failure in a row loses nothing either."""
    ledger = world["ledger"]
    monkeypatch.setattr(client_mod, "gban_url", lambda: DEFAULT_SERVER)
    key = _key(world)
    _install(world, "s5", key, marker="s5")
    _failed_uninstall(world, capsys, monkeypatch, "s5")
    monkeypatch.setattr(drain, "open_ledger", lambda server: _ServerError(ledger))

    code, out, err = _cli(capsys, "remove", "s5")
    assert code == 1, (out, err)
    assert f"{ledger.id_of(key)} was NOT revoked and is still ALIVE on {UNIT_SERVER}" in err
    assert service.env_path_for("s5").exists() and drain.key_id_path("s5").exists()
    assert service.revoke_server_path("s5").read_text(encoding="utf-8").strip() == UNIT_SERVER
    assert ledger.call(key)


class _NoListing(_ServerError):
    """A session that opens and then cannot list the person's keys."""

    def list_keys(self) -> list[dict]:
        raise client_mod.ServerUnreachable("could not reach the server: reset")


def test_remove_changes_nothing_when_the_keys_cannot_be_listed(world, capsys, monkeypatch):
    """The server was not heard, so nothing is known about the key. It used to read as "left
    alive, revoke it by hand": the env file and the record of its id were deleted, and the
    `manual_revoke_needed:` line named no key.

    Sabotage: drop the `lookup.unheard` return in `drain.remove` and the unit and env file
    are gone, so this test fails."""
    ledger = world["ledger"]
    key = _key(world)
    repo = _install(world, "s6", key, marker="s6")
    monkeypatch.setattr(drain, "open_ledger", lambda server: _NoListing(ledger))

    code, out, err = _cli(capsys, "remove", "s6")
    assert code == drain.EXIT_REFUSED, (out, err)
    assert "cannot list your keys" in err and "Nothing was changed" in err
    assert "manual_revoke_needed" not in out + err
    assert world["fake"].unloaded == []
    assert service.unit_path_for("s6", world["kind"]).exists()
    assert service.env_path_for("s6").exists() and drain.key_id_path("s6").exists()
    assert repo.exists() and ledger.call(key)


# ---- clause 4: a copied shared key is revoked only when no other drain holds it -----------

def test_rekey_of_a_shared_key_drain_leaves_the_others_running_and_names_them(world, capsys):
    ledger = world["ledger"]
    shared = _key(world)
    for name in ("a", "b", "c"):
        _install(world, name, shared, marker=name, record_id=False)

    code, out, err = _cli(capsys, "rekey", "a")
    assert code == 0, err
    assert "old key: NOT revoked" in out and "b, c" in out
    assert ledger.call(shared), "b and c still call with the shared key"
    assert not any(e[0] == "revoke" for e in ledger.events)
    for other in ("b", "c"):
        assert _same_file_key(other, shared)
    mine = drain._read_key(service.env_path_for("a"))
    assert mine != shared
    assert ledger.keys[ledger.id_of(mine)]["name"] == f"a@{socket.gethostname()}"

    # b next: c still shares it. Then c: nobody does, but no create ever recorded the shared
    # key's id, so it is left alive and the person is sent to Settings with the candidates.
    assert _cli(capsys, "rekey", "b")[0] == 0
    assert ledger.call(shared)
    code, out, err = _cli(capsys, "rekey", "c")
    assert code == drain.EXIT_MANUAL_REVOKE, err
    assert ledger.call(shared)
    assert not any(e[0] == "revoke" for e in ledger.events)
    _assert_left_alive_guidance(out, ledger, shared)


def _same_file_key(name: str, key: str) -> bool:
    return drain._read_key(service.env_path_for(name)) == key


def test_an_unrecorded_key_whose_prefix_is_ambiguous_is_never_revoked(world, capsys):
    ledger = world["ledger"]
    old = _key(world)
    twin = old[:PREFIX_LEN] + secrets.token_hex(14)
    ledger.add(twin)
    _install(world, "d7", old, marker="d7", record_id=False)
    code, out, err = _cli(capsys, "rekey", "d7")
    assert code == drain.EXIT_MANUAL_REVOKE, err
    assert ledger.call(old) and ledger.call(twin)
    assert not any(e[0] == "revoke" for e in ledger.events)
    _assert_left_alive_guidance(out, ledger, old)


# ---- never revoke a guessed key (GRPH-1976 bounce, probes P3 / P3b / P3c) ------------------

def _assert_left_alive_guidance(out: str, ledger: FakeLedger, *alive: str) -> None:
    """The old key is said to be left alive, every live key is named by id and label (and by
    nothing else: not its prefix, not its value), and the person is sent to Settings. A key a
    drain's record names (another drain's, or the one `rekey` just minted) is never offered
    as a candidate: revoking it would stop that drain."""
    assert "old key: left ALIVE, not revoked" in out
    assert "Settings" in out
    manual = [line for line in out.splitlines() if line.startswith("manual_revoke_needed:")]
    assert len(manual) == 1, out
    minted = {p.read_text(encoding="utf-8").strip() for p in service.CONFIG_DIR.glob("*.key-id")}
    for row in ledger.keys.values():
        line = f"    {row['id']}  {row['name']}"
        if row["id"] in minted:
            assert line not in out, "the drain's new key was offered for revocation"
        elif not row["revoked"]:
            assert line in out
        assert row["prefix"] not in out
        assert row["plaintext"] not in out
    for key in alive:
        assert ledger.call(key)


@pytest.mark.parametrize("verb", ["remove", "rekey"])
def test_a_legacy_drain_holding_the_gban_setup_key_never_revokes_it(world, capsys, verb):
    """P3 / P3c: an old drain installed from $GBFLEET_API_KEY holds the person's own `gban
    setup` key. No other drain holds it, so sharers() is empty — and it is still never
    revoked, because nothing recorded which key it is."""
    ledger = world["ledger"]
    setup = "gb_test_" + secrets.token_hex(16)
    setup_id = ledger.add(setup, "gban setup")
    repo = _install(world, "old", setup, marker="old", record_id=False)

    code, out, err = _cli(capsys, verb, "old")
    assert code == drain.EXIT_MANUAL_REVOKE, err
    assert not any(e[0] == "revoke" for e in ledger.events)
    assert not ledger.keys[setup_id]["revoked"]
    _assert_left_alive_guidance(out, ledger, setup)
    if verb == "remove":
        assert not service.unit_path_for("old", world["kind"]).exists()
        assert not service.env_path_for("old").exists()
        assert not repo.exists(), "the clean checkout it owns still goes"
    else:
        new = drain._read_key(service.env_path_for("old"))
        assert new and new != setup and ledger.call(new)
        assert world["fake"].restarted == ["old"]
        assert ("call", ledger.id_of(new)) in ledger.events


@pytest.mark.parametrize("verb", ["remove", "rekey"])
def test_an_unrelated_live_key_sharing_the_prefix_is_never_revoked(world, capsys, verb):
    """P3b: the env key is not one of the person's live keys (revoked already, or not theirs),
    and an unrelated live key — box sync — shares its display prefix. Box sync stays alive."""
    ledger = world["ledger"]
    stranger = "gb_test_" + secrets.token_hex(16)  # never added: not in the person's list
    box = stranger[:PREFIX_LEN] + secrets.token_hex(14)
    box_id = ledger.add(box, "box sync")
    _install(world, "stray", stranger, marker="stray", record_id=False)

    code, out, err = _cli(capsys, verb, "stray")
    assert code == drain.EXIT_MANUAL_REVOKE, err
    assert not ledger.keys[box_id]["revoked"]
    assert not any(e[0] == "revoke" for e in ledger.events)
    _assert_left_alive_guidance(out, ledger, box)


def test_a_recorded_id_is_still_revoked_without_guidance(world, capsys):
    """The record is the one path to a revoke, and it still works (control for the above)."""
    ledger = world["ledger"]
    key = _key(world)
    _install(world, "rec", key, marker="rec")
    code, out, err = _cli(capsys, "remove", "rec")
    assert code == 0, err
    assert f"key: revoked ({ledger.id_of(key)})" in out
    assert "left ALIVE" not in out


# ---- keep any checkout holding work (GRPH-1976 bounce, probes P1 / P1b / P2 / P2b / P2c) --

def _remove_keeps(world, capsys, name: str, repo: Path, reason: str) -> str:
    code, out, err = _cli(capsys, "remove", name)
    assert code == 0, err
    assert repo.is_dir() and (repo / ".git").exists(), f"{repo} was deleted:\n{out}"
    assert f"checkout: kept {repo}" in out
    assert reason in out, out
    return out


def test_remove_keeps_a_checkout_with_a_detached_linked_worktree_holding_a_commit(world, capsys):
    """P1: the only copy of a commit is a linked worktree's detached HEAD."""
    key = _key(world)
    repo = _install(world, "w1", key, marker="w1")
    tree = world["tmp"] / "w1-linked"
    _git(repo, "worktree", "add", "-q", "--detach", str(tree))
    (tree / "only-here.txt").write_text("work\n", encoding="utf-8")
    _git(tree, "add", "only-here.txt")
    _git(tree, "commit", "-qm", "unbranched")
    sha = _git(tree, "rev-parse", "HEAD")
    _remove_keeps(world, capsys, "w1", repo, f"linked worktree(s): {tree.resolve()}")
    assert _git(repo, "cat-file", "-t", sha) == "commit"


def test_remove_keeps_a_checkout_with_a_clean_linked_worktree(world, capsys):
    """P1b: a clean linked worktree on a pushed commit still runs on this .git."""
    key = _key(world)
    repo = _install(world, "w2", key, marker="w2")
    tree = world["tmp"] / "w2-linked"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(tree), "origin/main")
    _remove_keeps(world, capsys, "w2", repo, "linked worktree(s)")
    assert (tree / "README.md").exists()


def test_remove_keeps_untracked_work_that_show_untracked_files_no_hides(world, capsys):
    """P2: status.showUntrackedFiles=no must not hide an untracked file."""
    key = _key(world)
    repo = _install(world, "u1", key, marker="u1")
    _git(repo, "config", "status.showUntrackedFiles", "no")
    (repo / "notes").mkdir()
    (repo / "notes" / "draft.md").write_text("mine\n", encoding="utf-8")
    assert _git(repo, "status", "--porcelain") == "", "the setting hides it, as in the probe"
    _remove_keeps(world, capsys, "u1", repo, "untracked file(s): notes/draft.md")


def test_remove_keeps_and_names_ignored_files_that_are_not_caches(world, capsys):
    """P2b: an ignored scratch dir (.git/info/exclude) is work; it is named. A cache beside it
    is not named."""
    key = _key(world)
    repo = _install(world, "i1", key, marker="i1")
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text("scratch/\n.venv/\n", encoding="utf-8")
    (repo / "scratch").mkdir()
    (repo / "scratch" / "plan.txt").write_text("mine\n", encoding="utf-8")
    (repo / ".venv" / "bin").mkdir(parents=True)
    (repo / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    out = _remove_keeps(world, capsys, "i1", repo,
                        "ignored file(s) that are not caches: scratch/plan.txt")
    assert ".venv" not in out


def test_remove_keeps_a_commit_only_an_unpushed_tag_reaches(world, capsys):
    """P2c: the commit is on no branch and no remote; only a tag holds it."""
    key = _key(world)
    repo = _install(world, "t1", key, marker="t1")
    _git(repo, "checkout", "-q", "--detach")
    _unpushed(repo)
    _git(repo, "tag", "v-mine")
    _git(repo, "checkout", "-q", "main")
    _remove_keeps(world, capsys, "t1", repo,
                  "its tag v-mine points at a commit that is on no remote")


def test_remove_keeps_a_commit_only_a_non_branch_ref_reaches(world, capsys):
    """A commit only `git notes` reaches: no branch, no tag, no HEAD. `--all` sees it."""
    key = _key(world)
    repo = _install(world, "n1", key, marker="n1")
    _git(repo, "notes", "add", "-m", "why this was done")
    _remove_keeps(world, capsys, "n1", repo, "unpushed commit(s)")


def test_remove_deletes_a_clean_pushed_checkout_carrying_only_caches(world, capsys):
    """Control: fully pushed, nothing untracked, and the only ignored files are the fixed
    regenerable set (.venv/, node_modules/, __pycache__/, the tool caches, *.pyc)."""
    key = _key(world)
    repo = _install(world, "c1", key, marker="c1")
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text(
        ".venv/\nnode_modules/\n__pycache__/\n.pytest_cache/\n.mypy_cache/\n.ruff_cache/\n"
        "*.pyc\n", encoding="utf-8")
    for rel in (".venv/lib/site.py", "node_modules/x/index.js", "pkg/__pycache__/m.cpython.pyc",
                ".pytest_cache/v/x", ".mypy_cache/x.json", ".ruff_cache/x", "stray.pyc"):
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("cache\n", encoding="utf-8")
    code, out, err = _cli(capsys, "remove", "c1")
    assert code == 0, err
    assert not repo.exists(), out
    assert f"checkout: deleted {repo}" in out


# ---- the recorded id must still name the env file's key (reviewer's SD gap) -----------------

@pytest.mark.parametrize("verb", ["remove", "rekey"])
def test_a_recorded_id_that_names_a_different_key_than_the_env_file_is_never_revoked(
        world, capsys, verb):
    """`<name>.key-id` names key A, but the env file holds key B (the record is stale, or was
    copied). A is someone else's live key: it is not revoked, and neither is B by a guess."""
    ledger = world["ledger"]
    a = _key(world)
    a_id = ledger.id_of(a)
    b = _key(world)
    _install(world, "mm", b, marker="mm", record_id=False)
    drain._record_key_id("mm", a_id)

    code, out, err = _cli(capsys, verb, "mm")
    assert code == drain.EXIT_MANUAL_REVOKE, err
    assert not ledger.keys[a_id]["revoked"], "the recorded id was revoked though it is not " \
                                              "the env file's key"
    assert not any(e[0] == "revoke" for e in ledger.events)
    assert f"the recorded key {a_id} is not the key in mm's env file" in out
    assert ledger.call(a) and ledger.call(b)


# ---- exit 3 and the machine-readable line when a manual revoke is needed -------------------

@pytest.mark.parametrize("verb", ["remove", "rekey"])
def test_an_unrecorded_key_left_alive_exits_3_with_a_manual_revoke_line(world, capsys, verb):
    ledger = world["ledger"]
    setup = "gb_test_" + secrets.token_hex(16)
    setup_id = ledger.add(setup, "gban setup")
    other = _key(world)
    other_id = ledger.id_of(other)
    _install(world, "legacy", setup, marker="legacy", record_id=False)

    code, out, err = _cli(capsys, verb, "legacy")
    assert code == 4 == drain.EXIT_MANUAL_REVOKE != drain.EXIT_NO_SESSION, (out, err)
    lines = [line for line in out.splitlines() if line.startswith("manual_revoke_needed:")]
    assert lines == [f"manual_revoke_needed: {setup_id},{other_id}"], out
    assert "Settings" in out, "the line comes alongside the guidance, not instead of it"
    assert not any(e[0] == "revoke" for e in ledger.events)


@pytest.mark.parametrize("verb", ["remove", "rekey"])
def test_a_recorded_revoke_exits_0_with_no_manual_revoke_line(world, capsys, verb):
    ledger = world["ledger"]
    key = _key(world)
    _install(world, "ok", key, marker="ok")
    code, out, err = _cli(capsys, verb, "ok")
    assert code == 0, (out, err)
    assert "manual_revoke_needed" not in out + err
    assert ("revoke", ledger.id_of(key)) in ledger.events


def test_a_shared_key_left_alive_for_its_other_holders_exits_0(world, capsys):
    """Left alive because another drain still runs on it is not a manual revoke: exit 0."""
    shared = _key(world)
    _install(world, "a", shared, marker="a", record_id=False)
    _install(world, "b", shared, marker="b", record_id=False)
    for verb in ("rekey", "remove"):
        code, out, err = _cli(capsys, verb, "a")
        assert code == 0, (verb, out, err)
        assert "manual_revoke_needed" not in out + err


# ---- submodules, hidden edits, reflog-only commits, symlinks (reviewer N1, N1b, N4, N6) ----

def _sub_origin(world) -> Path:
    """A bare repo to use as a submodule's remote, with one pushed commit."""
    origin = world["tmp"] / "sub-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = world["tmp"] / "sub-seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "config", "user.email", "t@example.invalid")
    _git(seed, "config", "user.name", "T")
    (seed / "lib.txt").write_text("lib\n", encoding="utf-8")
    _git(seed, "add", "lib.txt")
    _git(seed, "commit", "-qm", "lib")
    _git(seed, "push", "-q", str(origin), "main")
    return origin


def _with_submodule(world, repo: Path) -> Path:
    """Add `sub` as a submodule, commit and push the superproject. Returns the submodule."""
    origin = _sub_origin(world)
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(origin), "sub")
    _git(repo, "commit", "-qm", "add sub")
    _git(repo, "push", "-q", "origin", "main")
    sub = repo / "sub"
    _git(sub, "config", "user.email", "t@example.invalid")
    _git(sub, "config", "user.name", "T")
    return sub


def _sub_commit(sub: Path, text: str) -> str:
    (sub / "mine.txt").write_text(text, encoding="utf-8")
    _git(sub, "add", "mine.txt")
    _git(sub, "commit", "-qm", "only in the submodule")
    return _git(sub, "rev-parse", "HEAD")


def test_remove_keeps_a_checkout_whose_submodule_holds_a_commit_on_a_side_branch(world, capsys):
    """N1: the submodule has a commit on a submodule-only branch and is checked back out to
    its recorded commit. The superproject is clean and fully pushed."""
    key = _key(world)
    repo = _install(world, "s1", key, marker="s1")
    sub = _with_submodule(world, repo)
    recorded = _git(sub, "rev-parse", "HEAD")
    _git(sub, "checkout", "-q", "-b", "side")
    sha = _sub_commit(sub, "side work\n")
    _git(sub, "checkout", "-q", recorded)
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == ""
    assert _git(repo, "rev-list", "--all", "--not", "--remotes") == ""

    _remove_keeps(world, capsys, "s1", repo, "submodule(s): sub")
    assert _git(sub, "cat-file", "-t", sha) == "commit"


def test_remove_keeps_a_checkout_whose_pushed_gitlink_names_an_unpushed_submodule_commit(
        world, capsys):
    """N1b: the gitlink bump is pushed on the superproject; the submodule commit it names
    was never pushed. This checkout holds the only copy."""
    key = _key(world)
    repo = _install(world, "s2", key, marker="s2")
    sub = _with_submodule(world, repo)
    sha = _sub_commit(sub, "bumped\n")
    _git(repo, "add", "sub")
    _git(repo, "commit", "-qm", "bump sub")
    _git(repo, "push", "-q", "origin", "main")
    assert _git(repo, "rev-list", "--all", "--not", "--remotes") == ""

    _remove_keeps(world, capsys, "s2", repo, "submodule(s): sub")
    assert _git(sub, "cat-file", "-t", sha) == "commit"


def test_remove_keeps_a_checkout_with_only_a_leftover_git_modules_dir(world, capsys):
    """Anything under .git/modules/ is a submodule's store, even with no .gitmodules."""
    key = _key(world)
    repo = _install(world, "s3", key, marker="s3")
    (repo / ".git" / "modules" / "old").mkdir(parents=True)
    (repo / ".git" / "modules" / "old" / "HEAD").write_text("ref: refs/heads/main\n",
                                                            encoding="utf-8")
    _remove_keeps(world, capsys, "s3", repo, "submodule(s): .git/modules/old")


@pytest.mark.parametrize("flag,tag", [("--assume-unchanged", "h"), ("--skip-worktree", "S")])
def test_remove_keeps_a_tracked_edit_hidden_from_status(world, capsys, flag, tag):
    """N6: `update-index --assume-unchanged` / `--skip-worktree` hide an edit from status."""
    key = _key(world)
    repo = _install(world, "h1", key, marker="h1")
    _git(repo, "update-index", flag, "README.md")
    (repo / "README.md").write_text("edited, hidden\n", encoding="utf-8")
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == ""
    assert _git(repo, "ls-files", "-v").startswith(f"{tag} ")
    _remove_keeps(world, capsys, "h1", repo,
                  "--assume-unchanged or --skip-worktree, so their edits are hidden: README.md")
    assert (repo / "README.md").read_text(encoding="utf-8") == "edited, hidden\n"


def test_remove_keeps_a_commit_only_a_reflog_reaches(world, capsys):
    """N4: commit, then `reset --hard` back to the pushed commit. No ref reaches it; the
    reflog does."""
    key = _key(world)
    repo = _install(world, "r1", key, marker="r1")
    _unpushed(repo)
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "reset", "-q", "--hard", "origin/main")
    assert _git(repo, "rev-list", "--all", "--not", "--remotes") == ""
    _remove_keeps(world, capsys, "r1", repo, "1 commit(s) only a reflog reaches")
    assert _git(repo, "cat-file", "-t", sha) == "commit"


def test_remove_keeps_a_checkout_reached_through_a_symlinked_path(world, capsys):
    """The unit's --repo is a symlink to the real checkout: kept with a reason, no traceback,
    and neither the link nor its target is touched."""
    key = _key(world)
    repo = _install(world, "l1", key, marker="l1")
    real = world["tmp"] / "real-l1"
    repo.rename(real)
    repo.symlink_to(real, target_is_directory=True)

    code, out, err = _cli(capsys, "remove", "l1")
    assert code == 0, err
    assert repo.is_symlink() and (real / ".git" / "gbfleet-drain").exists()
    assert f"checkout: kept {repo}: its path resolves through a symlink" in out
    assert "Traceback" not in out + err


def test_remove_keeps_a_checkout_whose_marker_is_a_symlink(world, capsys):
    """The marker resolves through a symlink to a file elsewhere that names the drain."""
    key = _key(world)
    repo = _install(world, "l2", key, marker=None)
    elsewhere = world["tmp"] / "elsewhere-marker"
    elsewhere.write_text("l2\n", encoding="utf-8")
    (repo / ".git" / "gbfleet-drain").symlink_to(elsewhere)

    out = _remove_keeps(world, capsys, "l2", repo, "marker is a symlink")
    assert elsewhere.read_text(encoding="utf-8") == "l2\n"
    assert "Traceback" not in out


# ---- remotes inside the checkout prove nothing (reviewer R7a / R7b / R7c) -----------------

def test_remove_keeps_a_commit_whose_only_remote_ref_is_the_checkout_itself(world, capsys):
    """R7a: `git remote add self .` + fetch gives the unpushed commit refs/remotes/self/main.
    That remote is the checkout being deleted, so the ref proves nothing."""
    key = _key(world)
    repo = _install(world, "r7a", key, marker="r7a")
    _unpushed(repo)
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "remote", "add", "self", ".")
    _git(repo, "fetch", "-q", "self")
    assert _git(repo, "rev-list", "--all", "--not", "--remotes") == ""
    out = _remove_keeps(world, capsys, "r7a", repo, "unpushed commit(s)")
    assert "remote(s) self point inside this checkout" in out
    assert _git(repo, "cat-file", "-t", sha) == "commit"


@pytest.mark.parametrize("form", ["file", "relative", "absolute"])
def test_remove_keeps_a_commit_pushed_only_to_a_remote_under_its_own_git_dir(
        world, capsys, form):
    """R7b: a bare remote at <checkout>/.git/backup.git, pushed to. Its copy goes with the
    checkout. Named as a file:// URL, a relative path and an absolute path."""
    key = _key(world)
    repo = _install(world, "r7b", key, marker="r7b")
    _unpushed(repo)
    sha = _git(repo, "rev-parse", "HEAD")
    backup = repo / ".git" / "backup.git"
    subprocess.run(["git", "init", "-q", "--bare", str(backup)], check=True)
    url = {"file": backup.as_uri(), "relative": ".git/backup.git",
           "absolute": str(backup)}[form]
    _git(repo, "remote", "add", "backup", url)
    _git(repo, "push", "-q", "backup", "main")
    assert _git(repo, "rev-list", "--all", "--not", "--remotes") == ""
    out = _remove_keeps(world, capsys, "r7b", repo, "unpushed commit(s)")
    assert "remote(s) backup point inside this checkout" in out
    assert _git(repo, "cat-file", "-t", sha) == "commit"


def test_remove_keeps_a_commit_a_self_remote_maps_into_origins_namespace(world, capsys):
    """An inside remote whose fetch refspec writes refs/remotes/origin/*: those refs are no
    proof either, though they carry origin's name."""
    key = _key(world)
    repo = _install(world, "r7m", key, marker="r7m")
    _unpushed(repo)
    _git(repo, "remote", "add", "self", ".")
    _git(repo, "config", "--replace-all", "remote.self.fetch",
         "+refs/heads/*:refs/remotes/origin/*")
    _git(repo, "fetch", "-q", "self")
    assert _git(repo, "rev-list", "--all", "--not", "--remotes") == ""
    _remove_keeps(world, capsys, "r7m", repo, "remote(s) self point inside")


def test_remove_deletes_a_checkout_pushed_to_a_file_remote_outside_it(world, capsys):
    """R7c control: a file:// remote outside the checkout is a real copy, so it still proves
    the push, and the clean checkout is deleted."""
    key = _key(world)
    repo = _install(world, "r7c", key, marker="r7c")
    _unpushed(repo)
    mirror = world["tmp"] / "mirror.git"
    subprocess.run(["git", "init", "-q", "--bare", str(mirror)], check=True)
    _git(repo, "remote", "add", "mirror", mirror.as_uri())
    _git(repo, "push", "-q", "mirror", "main")
    code, out, err = _cli(capsys, "remove", "r7c")
    assert code == 0, err
    assert not repo.exists(), out
    assert f"checkout: deleted {repo}" in out


# ---- never revoke a key another drain names (reviewer R9) ----------------------------------

@pytest.mark.parametrize("y_recorded", [True, False], ids=["y-key-id", "y-env-only"])
@pytest.mark.parametrize("verb", ["remove", "rekey"])
def test_a_recorded_id_another_drain_names_is_never_revoked(world, capsys, verb, y_recorded):
    """R9: x.key-id is edited to name drain y's key id, and x's env key shares y's display
    prefix (forced). y-key-id: y's own record names that id. y-env-only: y has no record; only
    its env file holds the key the id names. Either way y's key stays alive: exit 4."""
    ledger = world["ledger"]
    y_key = _key(world)
    y_id = ledger.id_of(y_key)
    x_key = y_key[:PREFIX_LEN] + secrets.token_hex(14)
    ledger.add(x_key, "x")
    assert x_key.startswith(ledger.keys[y_id]["prefix"])
    _install(world, "y", y_key, marker="y", record_id=y_recorded)
    _install(world, "x", x_key, marker="x", record_id=False)
    drain._record_key_id("x", y_id)

    code, out, err = _cli(capsys, verb, "x")
    assert code == drain.EXIT_MANUAL_REVOKE, (out, err)
    assert not ledger.keys[y_id]["revoked"], "drain y's key was revoked"
    assert not any(e[0] == "revoke" for e in ledger.events)
    assert ledger.call(y_key)
    assert any(line.startswith("manual_revoke_needed:") for line in out.splitlines()), out
    assert ("also recorded for drain(s) y" if y_recorded else "drain(s) y hold") in out
    assert x_key not in out + err and y_key not in out + err


# ---- LFS objects and nested repos in caches (reviewer R6 / R4b) ----------------------------

def test_remove_keeps_a_checkout_holding_lfs_objects(world, capsys):
    """R6: an LFS object only in .git/lfs/objects (pushed with --no-verify). Not proved pushed:
    any object keeps the checkout."""
    key = _key(world)
    repo = _install(world, "lfs", key, marker="lfs")
    obj = repo / ".git" / "lfs" / "objects" / "ab" / "cd" / ("abcd" + "0" * 60)
    obj.parent.mkdir(parents=True)
    obj.write_bytes(b"big binary\n")
    out = _remove_keeps(world, capsys, "lfs", repo, ".git/lfs/objects holds Git LFS object(s)")
    assert obj.name in out
    assert obj.read_bytes() == b"big binary\n"


def test_remove_deletes_a_checkout_whose_lfs_objects_dir_is_empty(world, capsys):
    """Control for R6: an empty .git/lfs/objects tree holds nothing."""
    key = _key(world)
    repo = _install(world, "lfs0", key, marker="lfs0")
    (repo / ".git" / "lfs" / "objects" / "ab").mkdir(parents=True)
    code, out, err = _cli(capsys, "remove", "lfs0")
    assert code == 0, err
    assert not repo.exists(), out


@pytest.mark.parametrize("where,as_file", [("node_modules/pkg", False), (".venv/src/dep", True),
                                           ("pkg/__pycache__/vendored", False)])
def test_remove_keeps_a_nested_repo_inside_an_ignored_cache(world, capsys, where, as_file):
    """R4b: a nested git repo with an unpushed commit under an ignored cache dir is not a
    cache. `.git` as a directory (a clone) and as a file (`gitdir:`, a worktree or submodule
    checkout) both count."""
    key = _key(world)
    repo = _install(world, "r4b", key, marker="r4b")
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text(
        ".venv/\nnode_modules/\n__pycache__/\n", encoding="utf-8")
    nested = repo / where
    nested.mkdir(parents=True)
    if as_file:
        (nested / ".git").write_text(f"gitdir: {world['tmp'] / 'elsewhere.git'}\n",
                                     encoding="utf-8")
        (nested / "dep.py").write_text("x = 1\n", encoding="utf-8")
    else:
        _git(nested, "init", "-q", "-b", "main")
        _git(nested, "config", "user.email", "t@example.invalid")
        _git(nested, "config", "user.name", "T")
        (nested / "mine.js").write_text("work\n", encoding="utf-8")
        _git(nested, "add", "mine.js")
        _git(nested, "commit", "-qm", "nested work nobody pushed")
    out = _remove_keeps(world, capsys, "r4b", repo, "nested git repo(s) inside ignored caches")
    assert where in out
    assert (nested / ".git").exists()


# ---- clause 5: no key value on stdout or stderr --------------------------------------------

def test_neither_command_prints_a_key_value(world, capsys):
    ledger = world["ledger"]
    shared = _key(world)
    _install(world, "a", shared, marker="a", record_id=False)
    _install(world, "b", shared, marker="b", record_id=False)
    solo = _key(world)
    _install(world, "s", solo, marker="s")

    seen = ""
    # rekey b: a no longer shares the copied key and nothing recorded its id, so it is left
    # alive for the person to revoke (exit 3). Every other run is a plain success.
    for argv, want in ((("rekey", "a"), 0), (("rekey", "b"), drain.EXIT_MANUAL_REVOKE), (("rekey", "s"), 0),
                       (("remove", "a"), 0), (("remove", "s"), 0)):
        code, out, err = _cli(capsys, *argv)
        assert code == want, (argv, out, err)
        seen += out + err
    assert len(ledger.plaintexts()) == 5
    for key in ledger.plaintexts():
        assert key not in seen
        assert key[len("gb_test_"):] not in seen
    assert "revoked" in seen and "minted" in seen, "the commands said nothing at all"


# ---- the session client ---------------------------------------------------------------------

def test_the_session_lists_and_revokes_on_its_own_paths_only(tmp_path, monkeypatch):
    import httpx

    monkeypatch.setenv("GRAPHBAN_HOME", str(tmp_path))
    (tmp_path / "session.json").write_text('{"refresh_token": "rt_fake"}', encoding="utf-8")
    seen: list[tuple[str, str]] = []

    def server(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/api/auth/refresh":
            return httpx.Response(200, json={"access_token": "at_fake"})
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": "key_1", "prefix": "gb_sk_ab12",
                                              "last_used": None, "revoked": False}])
        return httpx.Response(204)

    session = client_mod.LedgerSession.open("http://ledger.invalid/",
                                            transport=httpx.MockTransport(server))
    assert session.list_keys()[0]["id"] == "key_1"
    session.revoke_key("key_1")
    assert seen == [("POST", "/api/auth/refresh"), ("GET", "/api/api-keys"),
                    ("DELETE", "/api/api-keys/key_1")]


def test_fresh_keys_never_share_a_display_prefix(monkeypatch):
    """GRPH-3413: the CI-only failure was a 1-in-65536 prefix collision between random keys.
    With the random part forced to collide, the ledger still hands out distinct prefixes."""
    ledger = FakeLedger()
    parts = iter(["a" * 32, "a" * 32, "b" * 32])
    monkeypatch.setattr(secrets, "token_hex", lambda n: next(parts))
    first = ledger.fresh_key()
    ledger.add(first)
    second = ledger.fresh_key()
    assert first[:PREFIX_LEN] != second[:PREFIX_LEN]
