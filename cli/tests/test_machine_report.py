"""Machine reports from `gban doctor` / `gban setup` (GRPH-1442)."""
from __future__ import annotations

import pytest

from gban import config, doctor, machine
from gban.cli import main
from gban.client import NoSession, Unreachable


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_PATH", str(tmp_path / "claude.json"))
    monkeypatch.setenv("GROK_CONFIG_PATH", str(tmp_path / "grok" / "config.toml"))
    monkeypatch.chdir(tmp_path)
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV, doctor.SUPERVISOR_KEY_ENV):
        monkeypatch.delenv(var, raising=False)
    config.save_settings(url="http://gb.invalid", project="core")
    return tmp_path


class _Rec:
    def __init__(self):
        self.calls = []

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        return {}


def _doctor(monkeypatch, lines, code, extra=()):
    monkeypatch.setattr("gban.cli.doctor_mod.run", lambda *a, **k: (list(lines), code))
    monkeypatch.setattr("gban.cli.doctor_mod.resolve_supervisor_key", lambda *a, **k: "")
    # The hourly pack poll is its own line (test_playbooks); these tests are about the report.
    monkeypatch.setattr("gban.cli._poll", lambda args: None)
    return main(["doctor", *extra])


def test_machine_id_is_stable_and_wiping_home_makes_a_new_one(home):
    first = machine.machine_id()
    assert first == machine.machine_id()
    (home / machine.MACHINE_FILE).unlink()
    assert machine.machine_id() != first


def test_doctor_posts_its_lines_with_the_machine_id(home, monkeypatch):
    rec = _Rec()
    monkeypatch.setattr("gban.machine.authenticated", lambda url, act="": rec)
    code = _doctor(monkeypatch, [doctor._line("ledger", "PASS", "server", "ok"),
                                 doctor._line("local", "FAIL", "gbfleet", "bad")], 1)
    assert code == 1
    (method, path, body), = rec.calls
    assert (method, path) == ("POST", "/api/machines/report")
    assert body["machine_id"] == machine.machine_id() and body["project"] == "core"
    assert [l["status"] for l in body["lines"]] == ["PASS", "FAIL"]


def test_no_report_sends_nothing(home, monkeypatch):
    rec = _Rec()
    monkeypatch.setattr("gban.machine.authenticated", lambda url, act="": rec)
    assert _doctor(monkeypatch, [doctor._line("ledger", "PASS", "server")], 0, ["--no-report"]) == 0
    assert rec.calls == []


@pytest.mark.parametrize("error", [Unreachable("could not reach http://gb.invalid: down"),
                                   NoSession("no stored session")])
def test_an_undeliverable_report_prints_unknown_and_keeps_the_exit_code(home, monkeypatch, capsys, error):
    """Sabotage: block the server. The command still exits on its own checks."""
    def boom(url, act=""):
        raise error
    monkeypatch.setattr("gban.machine.authenticated", boom)
    code = _doctor(monkeypatch, [doctor._line("ledger", "PASS", "server")], 0)
    out = capsys.readouterr().out
    assert code == 0
    assert "Not checked:" in out and "could not report to http://gb.invalid" in out
    assert "Checks: 1 passed, 1 not checked" in out  # never counted as a pass
    code = _doctor(monkeypatch, [doctor._line("ledger", "FAIL", "session")], 1)
    assert code == 1  # the report's own failure never turns a FAIL into success


def test_undelivered_line_is_unknown_never_pass(home):
    line = machine._unreported("http://s", "why")
    assert line["status"] == "UNKNOWN" and line["detail"] == "could not report to http://s: why"


# --- Harness detection (GRPH-P106 Detection, GRPH-2040) ---------------------------------------

class _Resp:
    def __init__(self, body):
        self._b = body

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _bridge(home, token="tok"):
    config._write(home / machine.BRIDGE_FILE, {"port": 18999, "token": token})


def test_no_bridge_installed_reads_bridge_not_running(home, monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("must not probe"))
    assert machine.probe("claude")["state"] == "bridge_not_running"


def test_probe_asks_the_bridge_with_its_token_and_caches_for_display(home, monkeypatch):
    _bridge(home)
    seen = []

    def urlopen(req, timeout):
        seen.append((req.full_url, req.get_header("Authorization")))
        return _Resp(b'{"state": "not_signed_in", "detail": "login"}')
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    assert machine.probe("claude", now=1000)["state"] == "not_signed_in"
    assert seen == [("http://127.0.0.1:18999/v1/harnesses/claude/probe", "Bearer tok")]
    assert machine.probe("claude", now=1030)["state"] == "not_signed_in" and len(seen) == 1
    machine.probe("claude", now=1000 + machine.PROBE_TTL_SECONDS + 1)
    assert len(seen) == 2  # the cache is ~60 s, never longer


def test_a_bridge_that_went_away_is_not_a_remembered_sign_in(home, monkeypatch):
    import urllib.error
    _bridge(home)

    def down(req, timeout):
        raise urllib.error.URLError("connection refused")
    monkeypatch.setattr("urllib.request.urlopen", down)
    assert machine.probe("grok", now=1)["state"] == "bridge_not_running"
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _Resp(b'{"state": "available"}'))
    assert machine.probe("grok", now=2)["state"] == "available"  # "down" was not cached


def test_a_probe_keeps_the_time_it_ran(home, monkeypatch):
    """The bridge probe is a test. A cache hit repeats that time; it does not start another."""
    _bridge(home)
    monkeypatch.setattr("urllib.request.urlopen",
                        lambda req, timeout: _Resp(b'{"state": "available", "detail": "ok"}'))
    first = machine.probe("claude", now=1_700_000_000)
    assert first["state"] == "available" and first["tested_at"].startswith("2023-11-14T22:13:20")
    second = machine.probe("claude", now=1_700_000_030)
    assert second["tested_at"] == first["tested_at"] and second["state"] == "available"


def test_an_unknown_bridge_answer_is_an_error_not_a_sign_in_state(home, monkeypatch):
    _bridge(home)
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _Resp(b'{"state": "maybe"}'))
    assert machine.probe("claude")["state"] == "error"


def _no_gbfleet(monkeypatch):
    monkeypatch.setattr("gban.machine._read_gbfleet_roster",
                        lambda: {"ok": False, "installed": False})


def _on_path(*names):
    found = set(names)

    def which(binary):
        return f"/bin/{binary}" if binary in found else None

    return which


def test_a_path_holding_two_binaries_lists_every_roster_harness(home, monkeypatch):
    """GRPH-2760: two of the eight binaries are on PATH. The other six are reported
    not installed, not left out."""
    _no_gbfleet(monkeypatch)
    monkeypatch.setattr("gban.machine._version", lambda dist: "")
    monkeypatch.setattr("gban.machine.shutil.which", _on_path("claude", "codex"))
    monkeypatch.setattr("gban.machine._binary_version", lambda exe: "2.1.0")
    probed = []
    monkeypatch.setattr("gban.machine.probe",
                        lambda name: probed.append(name) or {"state": "available", "detail": ""})
    got = {h["name"]: h for h in machine._harnesses()}
    assert len(got) == 8
    assert set(got) == {name for name, _binary, _offered in machine.HARNESSES}
    assert got["claude"]["installed"] is True and got["claude"]["version"] == "2.1.0"
    assert got["claude"]["state"] == "available" and got["claude"]["detail"] == ""
    assert got["codex"]["installed"] is True and got["codex"]["state"] == "not_tested"  # not offered, and not tested
    assert probed == ["claude"]  # grok is not on PATH, so nothing asks the bridge about it
    for name, row in got.items():
        if name in ("claude", "codex"):
            continue
        assert row["installed"] is False and row["state"] == "not_installed" and row["version"] == ""
    body = machine.payload("graphban", [])
    assert [h["name"] for h in body["harnesses"]] == [h["name"] for h in machine._harnesses()]
    assert body["roster"] == {
        "source": "gban", "version": "0.8.x",
        "note": "list from gban 0.8.x — install gbfleet for the full list",
    }


def test_report_lists_gbagent_and_qwen_code_when_on_path_never_probed(home, monkeypatch):
    _no_gbfleet(monkeypatch)
    monkeypatch.setattr("gban.machine.shutil.which", _on_path("gbagent", "qwen"))
    monkeypatch.setattr("gban.machine._binary_version", lambda exe: "0.4.0")
    monkeypatch.setattr("gban.machine.probe", lambda name: pytest.fail(f"probed {name}"))
    got = {h["name"]: h for h in machine._harnesses()}
    assert set(got) == {name for name, _binary, _offered in machine.HARNESSES}
    for name in ("gbagent", "qwen-code"):
        assert got[name]["installed"] is True and got[name]["version"] == "0.4.0"
        assert got[name]["state"] == "not_tested" and got[name]["detail"] == ""
        assert "tested_at" not in got[name]  # the binary is not a test
    assert got["claude"]["state"] == "not_installed"


def test_a_path_with_no_harness_reports_each_one_not_installed(home, monkeypatch):
    _no_gbfleet(monkeypatch)
    monkeypatch.setattr("gban.machine._version", lambda dist: "")
    monkeypatch.setattr("gban.machine.shutil.which", lambda b: None)
    monkeypatch.setattr("gban.machine._gbfleet_version", lambda: "")
    got = machine._harnesses()
    assert len(got) == 8
    assert all(h["installed"] is False and h["state"] == "not_installed" for h in got)
    body = machine.payload("graphban", [])
    assert [h["name"] for h in body["harnesses"]] == [h["name"] for h in got]


def test_gbfleet_roster_wins_when_it_disagrees_with_the_shipped_copy(home, monkeypatch):
    monkeypatch.setattr("gban.machine._read_gbfleet_roster", lambda: {
        "ok": True, "installed": True, "version": "9.9.9",
        "entries": [{
            "name": "agy", "binary": "agy", "display_name": "Antigravity",
            "vendor": "Google", "install": "install-agy-from-gbfleet", "sign_in": "agy",
        }],
    })
    monkeypatch.setattr("gban.machine.shutil.which", lambda b: None)
    monkeypatch.setattr("gban.machine.probe", lambda name: pytest.fail(f"probed {name}"))
    got = machine._harnesses()
    assert [h["name"] for h in got] == ["agy"]
    assert got[0]["installed"] is False and got[0]["state"] == "not_installed"
    assert got[0]["install"] == "install-agy-from-gbfleet"
    meta = machine.roster()
    assert meta["source"] == "gbfleet" and meta["note"] == "list from gbfleet 9.9.9"


def test_an_empty_answer_from_gbfleet_is_not_filled_from_the_shipped_copy(home, monkeypatch):
    monkeypatch.setattr("gban.machine._read_gbfleet_roster", lambda: {
        "ok": True, "installed": True, "version": "9", "entries": []})
    assert machine._harnesses() == []
    assert machine.roster()["source"] == "gbfleet"


def test_a_binary_the_roster_does_not_name_is_not_reported(home, monkeypatch):
    _no_gbfleet(monkeypatch)
    monkeypatch.setattr("gban.machine.shutil.which", _on_path("claude", "made-up-agent"))
    monkeypatch.setattr("gban.machine._binary_version", lambda exe: "1")
    monkeypatch.setattr("gban.machine.probe", lambda name: {"state": "available", "detail": ""})
    names = [h["name"] for h in machine._harnesses()]
    assert names.count("claude") == 1 and "made-up-agent" not in names and len(names) == 8


def test_a_gbfleet_that_does_not_answer_is_not_reported_as_missing(home, monkeypatch):
    monkeypatch.setattr("gban.machine._read_gbfleet_roster",
                        lambda: {"ok": False, "installed": True})
    monkeypatch.setattr("gban.machine._version", lambda dist: "0.8.45rc4")
    monkeypatch.setattr("gban.machine.shutil.which", lambda b: None)
    meta = machine.roster()
    assert meta["note"] == ("list from gban 0.8.45rc4 — gbfleet is installed but "
                            "`gbfleet harnesses --json` did not answer")
    assert len(machine._harnesses()) == 8


def test_gbfleet_not_on_path_is_not_executed(monkeypatch):
    monkeypatch.setattr("gban.machine.shutil.which", lambda b: None)

    def boom(*_a, **_k):
        raise AssertionError("ran gbfleet")

    monkeypatch.setattr("gban.machine.subprocess.run", boom)
    assert machine._read_gbfleet_roster() == {"ok": False, "installed": False}


def test_a_gbfleet_that_prints_garbage_is_not_a_roster(monkeypatch):
    monkeypatch.setattr("gban.machine.shutil.which",
                        lambda b: "/bin/gbfleet" if b == "gbfleet" else None)

    class _Done:
        returncode = 0
        stdout = "not-json"

    monkeypatch.setattr("gban.machine.subprocess.run", lambda *_a, **_k: _Done())
    assert machine._read_gbfleet_roster() == {"ok": False, "installed": True}


def test_a_gbfleet_list_with_a_hole_is_not_used_in_part(monkeypatch):
    monkeypatch.setattr("gban.machine.shutil.which",
                        lambda b: "/bin/gbfleet" if b == "gbfleet" else None)

    class _Done:
        returncode = 0
        stdout = '{"version": "1", "harnesses": [{"name": "agy"}, {"binary": "claude"}]}'

    monkeypatch.setattr("gban.machine.subprocess.run", lambda *_a, **_k: _Done())
    assert machine._read_gbfleet_roster()["ok"] is False


def test_the_report_uses_the_shipped_copy_when_gbfleet_is_absent(home, monkeypatch):
    """A hardcoded list that drifted from harness_roster.json would still be eight names."""
    import json
    from pathlib import Path

    _no_gbfleet(monkeypatch)
    monkeypatch.setattr("gban.machine.shutil.which", lambda b: None)
    raw = json.loads(Path(machine.__file__).with_name("harness_roster.json").read_text())
    assert [h["name"] for h in machine._harnesses()] == [e["name"] for e in raw["harnesses"]]
    assert [name for name, _binary, offered in machine.HARNESSES if offered] == ["claude", "grok"]


def test_an_older_server_that_refuses_not_installed_still_gets_the_report(home, monkeypatch):
    import json

    from gban.client import Refused

    _no_gbfleet(monkeypatch)
    monkeypatch.setattr("gban.machine.shutil.which", lambda b: None)
    monkeypatch.setattr("gban.machine._version", lambda dist: "")
    monkeypatch.setattr("gban.machine._gbfleet_version", lambda: "")
    sent = []

    class _Old:
        def call(self, method, path, body=None):
            sent.append(json.loads(json.dumps(body)))
            if any(isinstance(h, dict) and h.get("state") == "not_installed"
                   for h in body.get("harnesses") or []):
                raise Refused(422, "state: Input should be 'not_probed' or 'not_installed'")
            if "roster" in body:
                raise Refused(422, "body.roster: Extra inputs are not permitted")
            return {}

    monkeypatch.setattr("gban.machine.authenticated", lambda url, act: _Old())
    assert machine.send("http://gb.invalid", "core", []) == []
    assert len(sent) == 3
    last = sent[-1]
    assert last["harnesses"] and "roster" not in last
    assert all(h["state"] == "not_probed" and h["installed"] is False for h in last["harnesses"])


# --- The bridge token rides on the report (GRPH-2084) ------------------------------------------

def _quiet_payload(monkeypatch):
    # payload forwards probe_offered. This double stands in for "no rows", so it
    # has to take the keyword or the token and repo assertions never reach the body.
    monkeypatch.setattr("gban.machine._harnesses", lambda chosen=None, **_kw: [])
    monkeypatch.setattr("gban.machine.roster", lambda: {
        "entries": [], "source": "gban", "version": "0.8.x",
        "note": "list from gban 0.8.x — install gbfleet for the full list"})
    monkeypatch.setattr("gban.machine._gbfleet_version", lambda: "")


def test_report_gban_version_is_the_installed_graphban_cli(home, monkeypatch):
    """The report's gban_version is this environment's graphban-cli, and it is not empty.

    Looking the version up as distribution "gban" raises PackageNotFoundError and the
    field is always "". Settings then renders "—"."""
    from importlib.metadata import version

    _quiet_payload(monkeypatch)
    installed = version("graphban-cli")
    assert installed
    assert machine.payload("core", [])["gban_version"] == installed


def test_payload_carries_the_bridge_token_when_harness_json_has_one(home, monkeypatch):
    _quiet_payload(monkeypatch)
    _bridge(home, token="gbh_secret")
    assert machine.payload("core", [])["bridge_token"] == "gbh_secret"


def test_payload_omits_the_bridge_token_when_there_is_none(home, monkeypatch):
    _quiet_payload(monkeypatch)
    assert "bridge_token" not in machine.payload("core", [])
    config._write(home / machine.BRIDGE_FILE, {"port": 18999})
    assert "bridge_token" not in machine.payload("core", [])


def test_an_older_server_that_refuses_not_tested_still_gets_the_report(home, monkeypatch):
    """`not_tested` and `tested_at` are new. A server that names them in a 422 gets the
    report without those words, and the harness stays installed."""
    import json

    from gban.client import Refused

    _no_gbfleet(monkeypatch)
    monkeypatch.setattr("gban.machine.shutil.which", _on_path("qwen"))
    monkeypatch.setattr("gban.machine._binary_version", lambda exe: "0.4.0")
    monkeypatch.setattr("gban.machine._version", lambda dist: "")
    monkeypatch.setattr("gban.machine._gbfleet_version", lambda: "")
    monkeypatch.setattr("gban.machine.probe", lambda name: pytest.fail(f"probed {name}"))
    sent = []

    class _Old:
        def call(self, method, path, body=None):
            sent.append(json.loads(json.dumps(body)))
            detail = []
            for h in body.get("harnesses") or []:
                if isinstance(h, dict) and h.get("tested_at"):
                    detail.append("tested_at: Extra inputs are not permitted")
                if isinstance(h, dict) and h.get("state") == "not_tested":
                    detail.append("input_value='not_tested'")
            if detail:
                raise Refused(422, " ".join(detail))
            if "roster" in body:
                raise Refused(422, "body.roster: Extra inputs are not permitted")
            return {}

    monkeypatch.setattr("gban.machine.authenticated", lambda url, act: _Old())
    assert machine.send("http://gb.invalid", "core", []) == []
    last = sent[-1]
    qwen = next(h for h in last["harnesses"] if h["name"] == "qwen-code")
    assert qwen["installed"] is True and qwen["state"] == "not_probed"
    assert "tested_at" not in qwen and "roster" not in last


def test_an_older_server_that_refuses_the_field_still_gets_the_report(home, monkeypatch):
    from gban.client import Refused

    _quiet_payload(monkeypatch)
    _bridge(home, token="gbh_secret")
    sent = []

    class _Old:
        def call(self, method, path, body=None):
            sent.append(dict(body))
            if "bridge_token" in body:
                raise Refused(422, "body.bridge_token: Extra inputs are not permitted")
            return {}

    monkeypatch.setattr("gban.machine.authenticated", lambda url, act: _Old())
    assert machine.send("http://gb.invalid", "core", []) == []
    assert len(sent) == 2 and "bridge_token" not in sent[1]


# --- The report names the checkout setup / adopt wired (GRPH-2692) ----------------------------

def _git_checkout(path, remote="git@github.com:Acme/API.git"):
    import subprocess

    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    if remote:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    return path


def test_payload_carries_the_repo_path_and_normalized_remote(home, monkeypatch):
    _quiet_payload(monkeypatch)
    repo = _git_checkout(home / "api")
    (repo / "sub").mkdir()
    got = machine.payload("core", [], repo=repo / "sub")["repo"]
    # The checkout's toplevel, not the subdirectory it ran in; the remote as the server keys it.
    assert got == {"path": str(repo.resolve()), "remote": "github.com/acme/api"}


def test_payload_repo_without_a_remote_still_names_the_path(home, monkeypatch):
    _quiet_payload(monkeypatch)
    repo = _git_checkout(home / "local", remote="")
    assert machine.payload("core", [], repo=repo)["repo"] == {"path": str(repo.resolve()), "remote": ""}


def test_doctor_report_carries_no_repo(home, monkeypatch):
    _quiet_payload(monkeypatch)
    assert "repo" not in machine.payload("core", [])


def test_an_older_server_that_refuses_repo_still_gets_the_report(home, monkeypatch):
    from gban.client import Refused

    _quiet_payload(monkeypatch)
    _bridge(home, token="gbh_secret")
    repo = _git_checkout(home / "api")
    sent = []

    class _Old:
        def call(self, method, path, body=None):
            sent.append(dict(body))
            for f in ("repo", "bridge_token"):
                if f in body:
                    raise Refused(422, f"body.{f}: Extra inputs are not permitted")
            return {}

    monkeypatch.setattr("gban.machine.authenticated", lambda url, act: _Old())
    assert machine.send("http://gb.invalid", "core", [], repo=repo) == []
    assert len(sent) == 3 and "repo" not in sent[2] and "bridge_token" not in sent[2]
