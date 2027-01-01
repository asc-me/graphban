"""`gban setup` — everything between a session and a delegating agent (GRPH-792, GRPH-825).

These tests exist because the failure they describe is invisible when it happens.

- **The shadowed write.** Claude Code reads `~/.claude.json`'s per-project `mcpServers` in
  preference to a repository `.mcp.json`. A setup that wrote the repository file while a stale
  entry shadowed it would report success and leave the agent authenticating with the old key —
  and the harness reports that as a JSON parse error, because it is parsing a 401 body.
- **The committed credential.** This command's job is to write a key into a file. Pointed at a
  tracked file that becomes "commit a key", and a warning attached to it still does it.
- **The tier that is not a permission.** A manifest missing `fleet` does not refuse `delegate`;
  it does not advertise it. The symptom is an agent reporting that the tool does not exist.
- **The other harness.** Grok reads `~/.grok/config.toml` (`mcp_servers`, TOML). Writing only
  Claude's file while Grok holds a different key reports success and leaves `delegate`
  unadvertised (GRPH-825). Reuse that skips the write leaves `gbfleet` missing even on Claude.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gban import config, doctor as doctor_mod, gitignore, setup as setup_mod
from gban.doctor import _line
from gban.client import Refused

URL = "http://gb.invalid"


@pytest.fixture(autouse=True)
def no_supervisor(monkeypatch):
    """The local half is a separate question; every test here is about the ledger and the
    config. Left real, a machine with `gbfleet` installed and one without would disagree."""
    monkeypatch.setattr(doctor_mod, "find_supervisor", lambda: "")
    monkeypatch.setattr(doctor_mod, "offer_to_install", lambda *a, **k: False)


@pytest.fixture(autouse=True)
def no_grok_config(tmp_path_factory, monkeypatch):
    """A test that does not create this file is a Claude-only setup, which is still the
    common case. Tests that cover Grok write the file first. Pointed at the real
    `~/.grok/config.toml`, every test here would rewrite the developer's harness."""
    path = tmp_path_factory.mktemp("grokhome") / "config.toml"
    monkeypatch.setattr(setup_mod, "grok_home", lambda: path)
    return path


@pytest.fixture(autouse=True)
def gban_home(tmp_path, monkeypatch):
    """setup now stores the minted key next to session.json. Without this, every test
    here would write `~/.graphban/supervisor.json` on the developer's machine."""
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "gbanhome"))


class Server:
    """Mints, and answers `get_context` as the deployed one does."""

    def __init__(self, *, writable=("core",), missing=(), refuse=None, issued=(),
                 missing_for=None, scope_for=None, unscoped=(), roles_for=None,
                 wave_for=None, unowned=()):
        self.scope_for = dict(scope_for or {})
        self.writable, self.missing, self.refuse = list(writable), list(missing), refuse
        self.missing_for = dict(missing_for or {})
        #: Keys minted with no project — `key_project_id: None`, as a global key answers.
        self.unscoped = set(unscoped)
        #: Per-key ceiling. The live server always sends `eligible_roles`; an empty stored
        #: list resolves to planner and worker, which is what a setup mint stores.
        self.roles_for = dict(roles_for or {})
        #: Per-key `fleet_wave`. Absent means the field is sent as null: not a wave key.
        self.wave_for = dict(wave_for or {})
        #: Keys minted before owners. Setup must not reuse these (GRPH-2722).
        self.unowned = set(unowned)
        self.minted = []
        #: Every key this deployment knows. Anything else 401s, as a real one does.
        self.issued = set(issued)

    def call(self, method, path, body=None):
        if method == "GET" and path == "/api/projects":
            # A named project is checked against the readable ones first (GRPH-3047).
            return [{"id": "core", "name": "Core", "tag": "CORE"}]
        if method == "GET" and path == "/api/api-keys":
            return [{"prefix": key[:10], "unowned": key in self.unowned, "revoked": False}
                    for key in sorted(self.issued)]
        if path == "/api/api-keys":
            if self.refuse is not None:
                raise self.refuse
            self.minted.append(body)
            fresh = f"gb_sk_new{len(self.minted)}"
            self.issued.add(fresh)
            return {"id": f"key_{len(self.minted)}", "plaintext": fresh}
        raise AssertionError(f"unexpected {method} {path}")


def _context(server):
    """`get_context` as the deployment answers it — INCLUDING for a key it has never heard of.

    A mock that answered every key identically would make the stale-credential case
    untestable, which is the case this command exists for: the key in the config is not
    invalid in some abstract way, it is a credential the server does not know.

    Live `missing_tiers` objects use `tier`, not `name` (`mcp_server.py`). Spelling it
    `name` here made verify PASS against a key that could not see `delegate`.
    """
    def call(self, method, path, body=None):
        if self.api_key not in server.issued:
            raise Refused(401, "invalid api key", "")
        missing = server.missing_for.get(self.api_key, server.missing)
        ctx = {"project_id": "core", "writable_projects": server.writable,
               "key_project_id": None if self.api_key in server.unscoped
                                 else server.scope_for.get(self.api_key, "core"),
               "eligible_roles": server.roles_for.get(
                   self.api_key, ["planner", "worker"]),
               "fleet_wave": server.wave_for.get(self.api_key),
               "missing_tiers": [{"tier": t} for t in missing]}
        return {"result": {"content": [{"text": json.dumps(ctx)}]}}
    return call


@pytest.fixture()
def wired(monkeypatch):
    def _wire(server):
        monkeypatch.setattr(setup_mod.Client, "call", _context(server))
        return server
    return _wire


def _run(server, repo, home, scope="user", wired=None, install=False, tiers=None):
    wired(server)
    return setup_mod.run(server, URL, "core", repo, scope=scope, install=install, home=home,
                         tiers=tiers)


# ---- the happy path ---------------------------------------------------------------------------

def test_one_run_writes_both_servers_and_a_key_that_never_expires(tmp_path, wired):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    lines, code, made = _run(Server(), repo, home, wired=wired)

    assert code == 0, lines
    blob = json.loads(home.read_text())
    servers = blob["projects"][str(repo.resolve())]["mcpServers"]
    assert set(servers) == {"graphban", "gbfleet"}
    assert servers["graphban"]["headers"]["X-API-Key"].startswith("gb_sk_")
    assert servers["gbfleet"]["command"] == "gbfleet"
    assert "--project" in servers["gbfleet"]["args"]
    stored = config.stored_supervisor_key("core")
    assert stored == servers["graphban"]["headers"]["X-API-Key"]
    assert config.is_private(config.home() / config.SUPERVISOR_KEYS_FILE), (
        "a credential at rest is owner-only, same as session.json"
    )


def test_setup_refuses_to_store_a_refresh_token_as_the_supervisor_key(tmp_path):
    """session.json is a different credential. Mixing them is the remaining GRPH-782 hole."""
    assert config.save_supervisor_key("core", "refresh-token") is None
    assert config.stored_supervisor_key("core") == ""
    config.save_supervisor_key("core", "gb_sk_ok")
    config.save_supervisor_key("core", "refresh-token")
    assert config.stored_supervisor_key("core") == "gb_sk_ok", "a bad write must not clobber"


def test_the_credential_is_minted_with_no_expiry_and_the_fleet_tier(tmp_path, wired):
    """The decision this command exists to get right. `gban keys mint` posts to
    /api/fleet/keys, which sets FLEET_KEY_DAYS = 1 — correct for a wave, wrong for a project.
    Only seats expire."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    server = Server()
    _run(server, repo, home, wired=wired)

    body = server.minted[0]
    assert body["expires_in_days"] is None, "the delegation credential must not expire"
    assert "fleet" in body["tool_tiers"]
    assert body["project_id"] == "core"
    assert body["origin"] == "gban_setup"


def test_setup_tier_mints_fleet_prd_and_each_named_tier_and_writes_it(tmp_path, wired):
    """`gban setup --tier misc --tier codegraph` grants those on top of fleet and prd,
    and the key in the harness file is the one that mint returned."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    server = Server()
    lines, code, _ = _run(server, repo, home, wired=wired, tiers=["misc", "codegraph"])

    assert code == 0, lines
    assert server.minted[0]["tool_tiers"] == ["fleet", "prd", "misc", "codegraph"]
    servers = json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]
    assert servers["graphban"]["headers"]["X-API-Key"] == "gb_sk_new1"
    assert servers["gbfleet"]["env"][doctor_mod.SUPERVISOR_KEY_ENV] == "gb_sk_new1"


def test_a_repeated_tier_is_granted_once(tmp_path, wired):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    server = Server()
    _run(server, repo, home, wired=wired, tiers=["misc", "fleet", "misc"])

    assert server.minted[0]["tool_tiers"] == ["fleet", "prd", "misc"]


def test_an_unknown_tier_is_refused_before_any_mint(tmp_path, wired):
    """The name is rejected here. Waiting for the server's 422 would be the mint the
    refusal exists to avoid, and the message has to name the tiers that are valid."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    server = Server()
    lines, code, _ = _run(server, repo, home, wired=wired, tiers=["nope", "misc"])

    assert code == 1
    assert server.minted == [], "minted after refusing the tier"
    assert not home.exists(), "wrote a config for a key it refused to mint"
    detail = next(l["detail"] for l in lines if l["name"] == "tier")
    assert "nope" in detail
    for name in setup_mod.KNOWN_TIERS:
        assert name in detail


def test_a_working_key_that_lacks_a_named_tier_is_replaced(tmp_path, wired):
    """The key can delegate. It still lacks `misc`, and tiers are fixed at mint, so
    setup says which tier and writes a new key rather than reporting the old one as fine."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {
        "mcpServers": {"graphban": {"headers": {"X-API-Key": "gb_sk_have"}},
                       "gbfleet": {"command": "gbfleet", "args": [], "env": {
                           doctor_mod.SUPERVISOR_KEY_ENV: "gb_sk_have"}}}}}}))
    server = Server(issued={"gb_sk_have"}, missing_for={"gb_sk_have": ["misc", "codegraph"]})

    lines, code, made = _run(server, repo, home, wired=wired, tiers=["misc"])

    assert code == 0, lines
    assert made.get("reused") is not True
    assert len(server.minted) == 1
    assert server.minted[0]["tool_tiers"] == ["fleet", "prd", "misc"]
    said = next(l["detail"] for l in lines if l["name"] == "credential"
                and "lacks" in l["detail"])
    assert "misc" in said
    assert "fixed at mint" in said
    written = json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]
    assert written["graphban"]["headers"]["X-API-Key"] == "gb_sk_new1"
    assert written["graphban"]["headers"]["X-API-Key"] != "gb_sk_have"


def test_a_working_key_that_already_holds_the_named_tier_is_reused(tmp_path, wired):
    """The control for the replacement. `--tier` is not a reason to mint when the
    configured key already has that tier."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {
        "mcpServers": {"graphban": {"headers": {"X-API-Key": "gb_sk_have"}}}}}}))
    server = Server(issued={"gb_sk_have"})

    lines, code, made = _run(server, repo, home, wired=wired, tiers=["misc"])

    assert code == 0, lines
    assert server.minted == []
    assert made.get("reused") is True
    assert any("already configured" in l["detail"] for l in lines)


def test_the_supervisor_key_travels_in_the_environment_not_the_arguments(tmp_path, wired):
    """`ps` is world-readable, and a credential in argv is a credential every process on the
    box can read."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    _run(Server(), repo, home, wired=wired)

    fleet = json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]["gbfleet"]
    assert doctor_mod.SUPERVISOR_KEY_ENV in fleet["env"]
    assert not any(a.startswith("gb_sk_") for a in fleet["args"])


# ---- the refusals ------------------------------------------------------------------------------

def test_a_git_tracked_target_is_refused_not_warned(tmp_path, wired, monkeypatch):
    """Writing a key into a tracked file is one commit from publishing it, and doing it with a
    warning attached still does it."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    monkeypatch.setattr(setup_mod, "tracked_by_git", lambda path: True)

    server = Server()
    lines, code, _ = _run(server, repo, home, scope="project", wired=wired)

    assert code == 1
    assert server.minted == [], "minted a key it then refused to write"
    assert not (repo / ".mcp.json").exists()
    assert any("git tracks" in l["detail"] for l in lines)
    assert any("--scope user" in l["detail"] for l in lines)


def test_a_shadowed_project_write_is_redirected_to_the_file_that_wins(tmp_path, wired):
    """THE INVISIBLE ONE. Writing .mcp.json under a shadowing user entry reports success and
    leaves the agent on the old key."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {
        "mcpServers": {"graphban": {"headers": {"X-API-Key": "gb_sk_stale"}}}}}}))

    lines, code, _ = _run(Server(), repo, home, scope="project", wired=wired)

    assert code == 0
    assert not (repo / ".mcp.json").exists(), "wrote a file the harness would never read"
    servers = json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]
    assert servers["graphban"]["headers"]["X-API-Key"] != "gb_sk_stale"
    assert any("outranks" in l["detail"] for l in lines)


def test_a_dead_key_in_the_config_is_replaced(tmp_path, wired):
    """The shape this session opened with: the configured credential 401s, and the harness
    reports a JSON parse error because it is parsing the 401 body."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {
        "mcpServers": {"graphban": {"headers": {"X-API-Key": "gb_sk_dead"}}}}}}))

    server = Server()
    lines, code, _ = _run(server, repo, home, wired=wired)

    assert code == 0
    assert len(server.minted) == 1
    servers = json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]
    assert servers["graphban"]["headers"]["X-API-Key"] in server.issued


def test_a_key_that_cannot_write_the_project_fails(tmp_path, wired):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    lines, code, _ = _run(Server(writable=()), repo, home, wired=wired)

    assert code == 1
    assert any("cannot write" in l["detail"] for l in lines)


def test_a_missing_fleet_tier_fails_and_says_what_it_looks_like(tmp_path, wired):
    """A tier decides what is ADVERTISED, never what may be called — so the symptom is an
    agent reporting the tool does not exist, which reads as our bug rather than a grant."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    lines, code, _ = _run(Server(missing=("fleet",)), repo, home, wired=wired)

    assert code == 1
    detail = " ".join(l["detail"] for l in lines)
    assert "fleet tier is missing" in detail
    assert "not existing" in detail


def test_a_refused_mint_writes_nothing(tmp_path, wired):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    lines, code, _ = _run(Server(refuse=Refused(403, "no", "")), repo, home, wired=wired)

    assert code == 1
    assert not home.exists()


# ---- running it twice ---------------------------------------------------------------------------

def test_a_second_run_reuses_the_working_credential(tmp_path, wired):
    """Re-minting on every run would leave a live orphan credential behind each time."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    server = Server()
    _run(server, repo, home, wired=wired)
    lines, code, made = _run(server, repo, home, wired=wired)

    assert code == 0
    assert len(server.minted) == 1, "minted a second key for an already-working setup"
    assert made.get("reused") is True
    assert any("already configured" in l["detail"] for l in lines)
    servers = json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]
    assert set(servers) == {"graphban", "gbfleet"}


def test_reuse_still_writes_a_missing_gbfleet_entry(tmp_path, wired):
    """THE SECOND DEFECT. Reuse skipped write_entries, so a Claude file that only had
    `graphban` stayed that way while setup reported PASS (GRPH-825)."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {
        "mcpServers": {"graphban": {"type": "http",
                                    "url": URL + "/api/mcp",
                                    "headers": {"X-API-Key": "gb_sk_ok"}}}}}}))

    server = Server(issued={"gb_sk_ok"})
    lines, code, made = _run(server, repo, home, wired=wired)

    assert code == 0, lines
    assert made.get("reused") is True
    assert server.minted == [], "repaired by writing, which is not a reason to mint"
    servers = json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]
    assert "gbfleet" in servers
    assert doctor_mod.SUPERVISOR_KEY_ENV in servers["gbfleet"]["env"]


# ---- what Claude Code actually loads (GRPH-1653) -----------------------------------------------

def _ledger_entry(key):
    return {"type": "http", "url": URL + "/api/mcp", "headers": {"X-API-Key": key}}


def _fleet_entry(key):
    return {"command": "gbfleet", "args": ["mcp"], "env": {doctor_mod.SUPERVISOR_KEY_ENV: key}}


def _by_name(lines):
    return {l["name"]: l for l in lines}


def test_an_older_user_scope_graphban_shadowing_the_project_key_fails_then_repairs(tmp_path, wired):
    """THE MAC THIS WAS FOUND ON. The local entry holds only gbfleet with the project key, so
    Claude Code loads graphban from the user-scope top level — an older, unscoped key. Each
    file is fine on its own; the pair is not, and setup said PASS."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({
        "mcpServers": {"graphban": _ledger_entry("gb_sk_globalOLD")},
        "projects": {str(repo.resolve()): {"mcpServers": {"gbfleet": _fleet_entry("gb_sk_projKEY")}}},
    }))
    server = wired(Server(issued={"gb_sk_globalOLD", "gb_sk_projKEY"}, unscoped={"gb_sk_globalOLD"}))

    before = _by_name(setup_mod.effective_lines(URL, "core", repo, home))
    assert before["effective keys"]["status"] == "FAIL"
    detail = before["effective keys"]["detail"]
    assert "user-scope" in detail and "local project entry" in detail
    assert "gb_sk_globalOLD" not in detail and "gb_sk_projKEY" not in detail, "a key, printed"
    assert setup_mod.fingerprint("gb_sk_globalOLD") in detail
    assert before["effective scope"]["status"] == "FAIL"
    assert "spans several projects" in before["effective scope"]["detail"]

    lines, code, made = setup_mod.run(server, URL, "core", repo, scope="user", install=False,
                                      home=home)

    assert code == 0, lines
    assert made.get("reused") is True and server.minted == [], "the project key works; reuse it"
    after = _by_name(l for l in lines if l["side"] == "claude")
    assert all(l["status"] == "PASS" for l in after.values()), after
    assert "effective keys" not in after
    blob = json.loads(home.read_text())
    local = blob["projects"][str(repo.resolve())]["mcpServers"]
    assert local["graphban"]["headers"]["X-API-Key"] == "gb_sk_projKEY"
    assert blob["mcpServers"]["graphban"]["headers"]["X-API-Key"] == "gb_sk_globalOLD", (
        "the user-scope entry belongs to other projects too; shadow it, never delete it"
    )


def test_mcp_json_outranks_the_user_scope_entry(tmp_path):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"mcpServers": {"graphban": _ledger_entry("gb_sk_user"),
                                               "gbfleet": _fleet_entry("gb_sk_user")}}))
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"graphban": _ledger_entry("gb_sk_repo")}}))

    eff = setup_mod.claude_effective(repo, home)

    assert (eff["graphban"].key, eff["graphban"].scope) == ("gb_sk_repo", "project")
    assert (eff["gbfleet"].key, eff["gbfleet"].scope) == ("gb_sk_user", "user")


def test_the_local_project_entry_outranks_mcp_json(tmp_path):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {
        "mcpServers": {"graphban": _ledger_entry("gb_sk_local")}}}}))
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"graphban": _ledger_entry("gb_sk_repo")}}))

    assert setup_mod.claude_effective(repo, home)["graphban"].scope == "local"


def test_a_matching_scoped_pair_passes(tmp_path, wired):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {"mcpServers": {
        "graphban": _ledger_entry("gb_sk_same"), "gbfleet": _fleet_entry("gb_sk_same")}}}}))
    wired(Server(issued={"gb_sk_same"}))

    lines = setup_mod.effective_lines(URL, "core", repo, home)

    assert [l["status"] for l in lines] == ["PASS"] * 3, lines
    assert set(_by_name(lines)) == {"effective graphban", "effective gbfleet", "effective scope"}


def test_a_matching_pair_on_an_unscoped_key_still_fails(tmp_path, wired):
    """Matching is not enough: an unscoped key cannot supervise the seats it mints."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"mcpServers": {
        "graphban": _ledger_entry("gb_sk_global"), "gbfleet": _fleet_entry("gb_sk_global")}}))
    wired(Server(issued={"gb_sk_global"}, unscoped={"gb_sk_global"}))

    lines = _by_name(setup_mod.effective_lines(URL, "core", repo, home))

    assert "effective keys" not in lines
    assert lines["effective scope"]["status"] == "FAIL"


def test_an_unscoped_configured_key_is_replaced_not_reused(tmp_path, wired):
    """Reusing it would write the defect back into the local entry on every run."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {"mcpServers": {
        "graphban": _ledger_entry("gb_sk_global"), "gbfleet": _fleet_entry("gb_sk_global")}}}}))
    server = Server(issued={"gb_sk_global"}, unscoped={"gb_sk_global"})

    lines, code, _ = _run(server, repo, home, wired=wired)

    assert code == 0, lines
    assert len(server.minted) == 1
    local = json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]
    assert local["graphban"]["headers"]["X-API-Key"] != "gb_sk_global"


def test_a_local_gbfleet_only_entry_redirects_a_project_scope_write(tmp_path, wired):
    """`.mcp.json` would hand graphban a key while the local entry keeps gbfleet on its own."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {
        "mcpServers": {"gbfleet": _fleet_entry("gb_sk_stale")}}}}))

    lines, code, _ = _run(Server(), repo, home, scope="project", wired=wired)

    assert code == 0, lines
    assert not (repo / ".mcp.json").exists()
    eff = setup_mod.claude_effective(repo, home)
    assert eff["graphban"].key == eff["gbfleet"].key != "gb_sk_stale"


def test_a_configured_key_that_cannot_delegate_is_replaced_and_the_old_one_named(tmp_path, wired):
    """Perms repair is a re-mint: tool_tiers are fixed at mint and there is no PATCH."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {
        "mcpServers": {"graphban": {"headers": {"X-API-Key": "gb_sk_weak"}}}}}}))
    server = Server(missing=("fleet",), issued={"gb_sk_weak"})
    lines, code, _ = _run(server, repo, home, wired=wired)

    # The configured key authenticates fine — it simply cannot see `delegate`. So it is
    # replaced rather than patched, and the one it replaces is named rather than orphaned
    # silently: `tool_tiers` are fixed at mint and no route changes them.
    assert not any("still live" in l["detail"] for l in lines)
    assert any("no longer works" in l["detail"] and "if the old one still works" in l["detail"]
               for l in lines)
    assert len(server.minted) == 1
    servers = json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]
    assert servers["graphban"]["headers"]["X-API-Key"] != "gb_sk_weak"
    # …and the new one is refused too, because this server hands out the same weak manifest.
    assert code == 1


def test_other_servers_in_the_file_survive(tmp_path, wired):
    """These files hold other people's servers, and everything else the harness keeps."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"theme": "dark", "projects": {str(repo.resolve()): {
        "mcpServers": {"context7": {"url": "http://elsewhere"}}}}}))

    _run(Server(), repo, home, wired=wired)

    blob = json.loads(home.read_text())
    assert blob["theme"] == "dark"
    servers = blob["projects"][str(repo.resolve())]["mcpServers"]
    assert "context7" in servers and "graphban" in servers


# ---- Grok (GRPH-825) ---------------------------------------------------------------------------

def test_setup_writes_grok_toml_mcp_servers_when_the_file_exists(
        tmp_path, wired, no_grok_config):
    """THE MEASURED ONE. Grok reads `mcp_servers` in TOML. `mcpServers` parses and loads
    nothing; JSON in a `.toml` path is the same silence (GRPH-575, now for the parent)."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    no_grok_config.write_text("# keep me\n[ui]\nmax_thoughts_width = 120\n")

    lines, code, _ = _run(Server(), repo, home, wired=wired)

    assert code == 0, lines
    text = no_grok_config.read_text()
    assert "# keep me" in text
    parsed = tomllib.loads(text)
    assert "mcp_servers" in parsed
    assert "mcpServers" not in parsed
    gb = parsed["mcp_servers"]["graphban"]
    fleet = parsed["mcp_servers"]["gbfleet"]
    # GRPH-2686: one global, directory-resolved entry; no repository, project or key in it.
    assert gb["command"] == "gban" and gb["args"] == ["mcp", "--server", URL]
    assert fleet["command"] == "gban" and fleet["args"] == ["mcp", "--fleet", "--server", URL]
    assert "env" not in gb and "env" not in fleet
    assert "gb_sk_" not in text and str(repo) not in text
    assert parsed["ui"]["max_thoughts_width"] == 120
    claude = json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]
    assert claude["graphban"]["headers"]["X-API-Key"].startswith("gb_sk_")
    assert "--workspace" not in claude["gbfleet"]["args"], (
        "Claude can write the sibling default; moving it would be fixing the wrong harness"
    )


def test_a_working_claude_key_is_copied_onto_a_grok_key_that_cannot_delegate(
        tmp_path, wired, no_grok_config):
    """Claude's key can see `fleet`. Grok's cannot. Verifying only Claude PASSed and left
    Grok on the weak key — which is how this session opened."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {
        "mcpServers": {"graphban": {"headers": {"X-API-Key": "gb_sk_good"}},
                       "gbfleet": {"command": "gbfleet"}}}}}))
    no_grok_config.write_text(
        '[mcp_servers.graphban]\nurl = "http://gb.invalid/api/mcp"\nenabled = true\n\n'
        '[mcp_servers.graphban.headers]\nX-API-Key = "gb_sk_weak"\n'
    )
    server = Server(issued={"gb_sk_good", "gb_sk_weak"},
                    missing_for={"gb_sk_weak": ("fleet",)})

    lines, code, made = _run(server, repo, home, wired=wired)

    assert code == 0, lines
    assert made.get("reused") is True
    assert server.minted == [], "the working Claude key is the one to write, not a third"
    grok = tomllib.loads(no_grok_config.read_text())
    assert grok["mcp_servers"]["graphban"]["command"] == "gban"
    assert "gb_sk_" not in no_grok_config.read_text()
    assert config.stored_supervisor_key("core") == "gb_sk_good"
    assert "gbfleet" in grok["mcp_servers"]


def test_setup_does_not_invent_a_grok_config_when_grok_has_never_run(
        tmp_path, wired, no_grok_config):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    _run(Server(), repo, home, wired=wired)
    assert not no_grok_config.exists()


# ---- Codex (GRPH-2323) -------------------------------------------------------------------------

@pytest.fixture
def codex_config(isolated_codex_home, monkeypatch):
    """Codex on PATH. The file itself is left to each test: absent is a case."""
    monkeypatch.setattr(setup_mod, "codex_installed", lambda: True)
    return isolated_codex_home


def test_setup_writes_codex_http_headers_when_codex_and_its_file_exist(
        tmp_path, wired, codex_config):
    """Codex 0.174 loads `url` plus an `http_headers` inline table; Grok's `headers` subtable
    is not its shape. Every other table in the file stays."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    codex_config.write_text(
        '# mine\nmodel = "gpt-5"\n\n[mcp_servers.node_repl]\ncommand = "node"\n'
        'args = ["repl"]\n\n[projects."/x"]\ntrust_level = "trusted"\n')

    lines, code, _ = _run(Server(), repo, home, wired=wired)

    assert code == 0, lines
    text = codex_config.read_text()
    assert "# mine" in text
    parsed = tomllib.loads(text)
    assert parsed["model"] == "gpt-5"
    assert parsed["projects"]["/x"]["trust_level"] == "trusted"
    assert parsed["mcp_servers"]["node_repl"] == {"command": "node", "args": ["repl"]}
    gb = parsed["mcp_servers"]["graphban"]
    assert gb == {"command": "gban", "args": ["mcp", "--server", URL]}, gb
    fleet = parsed["mcp_servers"]["gbfleet"]
    assert fleet["command"] == "gban" and "--workspace" not in fleet["args"]
    assert "gb_sk_" not in text
    assert any(l["name"] == "written" and str(codex_config) in l["detail"] for l in lines)
    claude = json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]
    key = claude["graphban"]["headers"]["X-API-Key"]
    # A second run reuses the stored key and replaces our tables, never duplicates them.
    server = Server(issued={key})
    _, code, made = _run(server, repo, home, wired=wired)
    assert code == 0 and made.get("reused") is True and server.minted == []
    assert codex_config.read_text().count("[mcp_servers.graphban]") == 1


def test_the_codex_key_is_read_from_http_headers(tmp_path, codex_config):
    codex_config.write_text('[mcp_servers.graphban]\nurl = "u"\n'
                            'http_headers = { "X-API-Key" = "gb_sk_codex" }\n')
    dest = setup_mod.Dest("codex", "user", codex_config, "toml")
    assert setup_mod.dest_key(dest, tmp_path) == "gb_sk_codex"


def test_setup_does_not_create_a_codex_config(tmp_path, wired, codex_config):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    lines, code, _ = _run(Server(), repo, home, wired=wired)
    assert code == 0, lines
    assert not codex_config.exists()
    assert not any(l["name"] == "codex mcp" for l in doctor_mod.harness_entries(repo))


def test_codex_not_on_path_leaves_its_file_alone(tmp_path, wired, isolated_codex_home,
                                                monkeypatch):
    monkeypatch.setattr(setup_mod, "codex_installed", lambda: False)
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    isolated_codex_home.write_text('model = "gpt-5"\n')
    _run(Server(), repo, home, wired=wired)
    assert isolated_codex_home.read_text() == 'model = "gpt-5"\n'
    assert not any(l["name"] == "codex mcp" for l in doctor_mod.harness_entries(repo))


def test_project_scope_does_not_write_the_user_codex_config(tmp_path, wired, codex_config):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    codex_config.write_text('model = "gpt-5"\n')
    lines, _, _ = _run(Server(), repo, home, scope="project", wired=wired)
    assert codex_config.read_text() == 'model = "gpt-5"\n'
    said = [l for l in lines if l["name"] == "user config"]
    assert said and str(codex_config) in said[0]["detail"]


def test_doctor_fails_a_codex_config_without_the_graphban_entry(tmp_path, codex_config):
    repo = tmp_path / "repo"
    repo.mkdir()
    codex_config.write_text('[mcp_servers.node_repl]\ncommand = "node"\n')
    got = [l for l in doctor_mod.harness_entries(repo) if l["name"] == "codex mcp"]
    assert len(got) == 1 and got[0]["status"] == doctor_mod.FAIL
    assert str(codex_config) in got[0]["detail"]

    codex_config.write_text('[mcp_servers.graphban]\nurl = "u"\n'
                            'http_headers = { "X-API-Key" = "gb_sk_x" }\n')
    got = [l for l in doctor_mod.harness_entries(repo) if l["name"] == "codex mcp"]
    assert [l["status"] for l in got] == [doctor_mod.PASS]


def test_a_git_tracked_grok_project_file_is_refused(tmp_path, wired, monkeypatch):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    grok_proj = repo / ".grok" / "config.toml"
    grok_proj.parent.mkdir()
    grok_proj.write_text("[ui]\n")
    monkeypatch.setattr(setup_mod, "tracked_by_git",
                        lambda path: path == grok_proj)

    server = Server()
    lines, code, _ = _run(server, repo, home, scope="project", wired=wired)

    assert any("git tracks" in l["detail"] and ".grok/config.toml" in l["detail"]
               for l in lines)
    # Claude's project file is not tracked, so it is still written. The grok FAIL is
    # a real finding and so the exit is 1 — a PASS report would hide the refusal.
    assert code == 1
    assert (repo / ".mcp.json").exists()
    assert tomllib.loads(grok_proj.read_text()) == {"ui": {}}


def test_reuse_repairs_a_gbfleet_entry_missing_workspace(tmp_path, wired, no_grok_config):
    """THE FOLLOW-ON. A Grok gbfleet written before GRPH-826 has no --workspace. Reuse
    that skipped the write would leave spawn dying as git 128."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {
        "mcpServers": {"graphban": {"headers": {"X-API-Key": "gb_sk_ok"}}}}}}))
    no_grok_config.write_text(
        '[mcp_servers.graphban]\nurl = "http://gb.invalid/api/mcp"\nenabled = true\n\n'
        '[mcp_servers.graphban.headers]\nX-API-Key = "gb_sk_ok"\n\n'
        '[mcp_servers.gbfleet]\ncommand = "gbfleet"\n'
        'args = ["mcp", "--repo", "/old", "--server", "http://gb.invalid", '
        '"--project", "core"]\n'
        'env = { GBFLEET_API_KEY = "gb_sk_ok" }\nenabled = true\n'
    )
    server = Server(issued={"gb_sk_ok"})
    _, code, made = _run(server, repo, home, wired=wired)

    assert code == 0
    assert made.get("reused") is True
    assert server.minted == []
    assert config.stored_supervisor_key("core") == "gb_sk_ok"
    args = tomllib.loads(no_grok_config.read_text())["mcp_servers"]["gbfleet"]["args"]
    assert "--repo" not in args and "--project" not in args


def test_an_unwritable_grok_workspace_is_not_a_pass(tmp_path, wired, no_grok_config, monkeypatch):
    """gbfleet doctor already FAILs this. Setup reporting PASS is how spawn looked like git."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    no_grok_config.write_text("[ui]\n")
    monkeypatch.setattr(setup_mod, "workspace_writable",
                        lambda path: (False, "Operation not permitted"))

    lines, code, _ = _run(Server(), repo, home, wired=wired)

    assert code == 1
    assert any("not writable" in l["detail"] for l in lines)
    assert "mcp_servers" not in tomllib.loads(no_grok_config.read_text())


def test_args_arrays_are_not_mistaken_for_table_headers(tmp_path, wired, no_grok_config):
    """`args = ["mcp", ...]` contains `[`. Walking until the next `[` stops there and
    leaves garbage that Grok cannot parse."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    no_grok_config.write_text(
        '[mcp_servers.gbfleet]\ncommand = "gbfleet"\n'
        'args = ["mcp", "--repo", "/old"]\n'
        'env = { GBFLEET_API_KEY = "gb_sk_old" }\nenabled = true\n'
    )
    _run(Server(), repo, home, wired=wired)
    parsed = tomllib.loads(no_grok_config.read_text())
    assert parsed["mcp_servers"]["gbfleet"]["args"][0] == "mcp"
    assert "--project" not in parsed["mcp_servers"]["gbfleet"]["args"]


def test_every_route_setup_calls_is_documented(tmp_path, wired, monkeypatch):
    """The check `test_acts.py` makes for the verbs it drives, made here for the one it
    cannot: a verb pointed at an invented path is a verb that 404s in front of somebody
    following the README."""
    reference = (Path(__file__).resolve().parents[2] / "docs" / "api-reference.md"
                 ).read_text(encoding="utf-8")
    seen = []

    class Watching(Server):
        def call(self, method, path, body=None):
            seen.append(path)
            return super().call(method, path, body)

    def context(self, method, path, body=None):
        seen.append(path)
        return _context(Server(issued={self.api_key}))(self, method, path, body)

    monkeypatch.setattr(setup_mod.Client, "call", context)
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    setup_mod.run(Watching(), URL, "core", repo, scope="user", install=False, home=home)

    assert seen, "setup made no HTTP call"
    for path in seen:
        assert f"`{path}`" in reference, f"{path} is not in docs/api-reference.md"


# ---- a key that stops with an older sign-in (GRPH-3587) -----------------------------------------

class Owned(Server):
    """`gb_sk_old` is owned by sign-in `ses_old`, described by `signin`."""

    def __init__(self, signin, **kwargs):
        super().__init__(issued={"gb_sk_old"}, **kwargs)
        self.signin = signin

    def call(self, method, path, body=None):
        if path == "/api/auth/sessions":
            if isinstance(self.signin, Exception):
                raise self.signin
            return [{"id": "ses_old", **self.signin}]
        if method == "GET" and path == "/api/api-keys":
            return [{"prefix": "gb_sk_old"[:10], "revoked": False, "unowned": False,
                     "owner_kind": "session", "owner_id": "ses_old",
                     "session_id": "ses_old"}]
        return super().call(method, path, body)


def _signin(days, *, kind="browser", current=False):
    end = datetime.now(timezone.utc) + timedelta(days=days)
    return {"kind": kind, "current": current, "ends_at": end.isoformat()}


def _setup_with_old_key(tmp_path, wired, signin):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {
        "mcpServers": {"graphban": _ledger_entry("gb_sk_old")}}}}), encoding="utf-8")
    server = Owned(signin)
    lines, _, made = _run(server, repo, home, wired=wired)
    return server, lines, made


def test_a_key_of_another_browser_sign_in_ending_soon_is_replaced(tmp_path, wired):
    server, lines, made = _setup_with_old_key(tmp_path, wired, _signin(13))

    assert len(server.minted) == 1
    assert made.get("reused") is not True
    assert any("earlier browser sign-in that ends on" in l["detail"] for l in lines)
    assert "gb_sk_old" not in (tmp_path / ".claude.json").read_text()


@pytest.mark.parametrize("signin", [
    _signin(15), _signin(3, current=True), {"kind": "cli", "current": False, "ends_at": None},
], ids=["ends-later", "current-sign-in", "cli-sign-in"])
def test_a_key_that_does_not_stop_soon_is_reused(tmp_path, wired, signin):
    server, _, made = _setup_with_old_key(tmp_path, wired, signin)

    assert server.minted == []
    assert made.get("reused") is True


def test_an_unreadable_sign_in_keeps_the_key_and_says_why(tmp_path, wired):
    server, lines, made = _setup_with_old_key(tmp_path, wired, Refused(404, "no such route", ""))

    assert server.minted == []
    assert made.get("reused") is True
    assert any("could not be checked" in l["detail"] and "no such route" in l["detail"]
               for l in lines)


# ---- the skill ----------------------------------------------------------------------------------

def test_setup_installs_the_skill_where_the_product_says_skills_live(tmp_path, wired):
    """`backend/app/services/artifacts.py` maps the skill tier to this exact path. A skill
    written somewhere else is one the inventory scan reports as an unknown artifact."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    _run(Server(), repo, home, wired=wired)

    dest = repo / ".claude" / "skills" / "graphban-delegation" / "SKILL.md"
    assert dest.exists()
    assert dest.read_text().startswith("---\nname: graphban-delegation\n")
    other = repo / ".agents" / "skills" / "graphban-delegation" / "SKILL.md"
    assert other.read_text() == dest.read_text()
    # THE CALL: skipping `skill()` in run() would leave this dest missing the
    # watcher paragraph while skill_source() tests still passed.
    body = dest.read_text()
    assert "Do not wait for the user to ask how the wave is doing" in body
    assert "watch-wave" in body


def test_setup_installs_every_shipped_skill(tmp_path, wired):
    """A second skill that exists only in the wheel is one setup never teaches.
    Naming graphban-delegation in install_skill is how that happens."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    lines, _, _ = _run(Server(), repo, home, wired=wired)

    slugs = setup_mod.shipped_slugs()
    assert "graphban-delegation" in slugs
    assert "watch-wave" in slugs
    assert "graphban-grill" in slugs
    assert "graphban-wave" in slugs
    assert "graphban-answer" in slugs
    assert "graphban-slowdowns" in slugs and "graphban-ci-speed" in slugs  # GRPH-2988
    assert "graphban-report" in slugs  # GRPH-3133
    assert "graphban-rules-recommend" in slugs
    for slug in slugs:
        body = setup_mod.skill_source(slug).read_text()
        for rel in setup_mod.SKILL_DEST_DIRS:
            dest = repo / rel / slug / "SKILL.md"
            assert dest.exists(), dest
            assert dest.read_text() == body
    assert sum(1 for l in lines if l.get("name") == "skill" and l.get("status") == "PASS") == len(slugs)


def test_an_edited_skill_is_left_alone(tmp_path, wired):
    """A setup command that silently replaced somebody's edit would take it away without
    saying so."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    dest = repo / ".claude" / "skills" / "graphban-delegation" / "SKILL.md"
    dest.parent.mkdir(parents=True)
    dest.write_text("mine\n")

    lines, _, _ = _run(Server(), repo, home, wired=wired)

    assert dest.read_text() == "mine\n"
    assert any("left alone" in l["detail"] for l in lines)
    # The edited copy stays. The directory a different harness reads is still installed.
    agents = repo / ".agents" / "skills" / "graphban-delegation" / "SKILL.md"
    assert agents.read_text() == setup_mod.skill_source("graphban-delegation").read_text()
    # Editing one skill does not skip the others.
    other = repo / ".claude" / "skills" / "watch-wave" / "SKILL.md"
    assert other.exists()
    assert other.read_text() == setup_mod.skill_source("watch-wave").read_text()


def test_a_pack_written_skill_that_differs_from_the_bundled_one_is_not_unknown(tmp_path, wired):
    """GRPH-1543: the pack just wrote a newer skill than the wheel carries. Setup must not
    flag a file the same command wrote."""
    from gban import playbooks
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    planted = {}
    for rel in setup_mod.SKILL_DEST_DIRS:
        dest = repo / rel / "graphban-delegation" / "SKILL.md"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"newer pack copy\n")
        planted[dest.relative_to(repo).as_posix()] = b"newer pack copy\n"
    playbooks.record(repo, planted)

    lines, _, _ = _run(Server(), repo, home, wired=wired)

    assert not any("left alone" in l["detail"] for l in lines)
    assert not any(l.get("name") == "skill" and l.get("status") == "UNKNOWN" for l in lines)
    assert dest.read_bytes() == b"newer pack copy\n"


def test_the_skill_tells_the_agent_the_two_things_it_cannot_work_out(tmp_path):
    """Both are failures that read as something else. A missing tier reads as the tool not
    existing; a missing session reads as something to retry, when the remedy is a person at a
    terminal."""
    # Whitespace-normalised: these are prose assertions, and a reflow that moved a line break
    # would fail them while the skill still said exactly the same thing.
    body = " ".join(setup_mod.skill_source().read_text(encoding="utf-8").split())

    assert "missing_tiers" in body
    assert "not to exist" in body or "not exist" in body
    assert "gban login" in body and "tty" in body
    # It drives the CLI rather than restating the setup, which is what keeps it from becoming
    # a fourth copy of the procedure that drifts from the other three.
    assert "gban setup" in body
    # Two parent harnesses. Naming only one is how GRPH-825 shipped.
    assert "claude.json" in body
    assert "config.toml" in body
    assert "mcp_servers" in body
    assert "gbfleet-wt" in body
    # Spawn going silent is not a reason for the parent to go idle (GRPH-856).
    assert "Do not wait for the user to ask how the wave is doing" in body
    assert "watch-wave" in body
    assert "scheduler_create" in body


def test_the_skill_hands_the_person_a_runnable_line_and_carries_the_rest(tmp_path):
    """The division of labour, asserted because getting it wrong is silent in both
    directions: an agent that asks a person to run everything is useless, and one that tries
    to run `gban login` itself will hunt for a password."""
    body = " ".join(setup_mod.skill_source().read_text(encoding="utf-8").split())

    # The two lines a person types are given verbatim, in the form their harness can run.
    assert "! gban login" in body
    assert "! uv tool install graphban-fleet" in body
    # …and everything either side of them is the agent's.
    assert "Run this yourself" in body
    assert "resume at `gban setup` yourself" in body
    # The restart is a stopping point, not a retry loop.
    assert "read at startup" in body
    assert "do not retry" in body.lower()


def test_the_skill_registers_before_it_delegates(tmp_path):
    """GRPH-1039. The step the skill omitted, pinned because its absence is silent in the
    worst way: `delegate` refuses, and a refusal that names only the missing precondition
    reads as "delegation isn't enabled" rather than as "you never introduced yourself".

    Naming the project matters as much as naming the call. A bare `register_agent` lands in
    the key's DEFAULT project, which on a credential spanning several is not where the item
    is — and nothing refuses that, so the retry succeeds somewhere useless.

    Asserted on the package source. The two committed copies (`.claude/skills`,
    `.agents/skills`) are tied to it by `backend/tests/test_subagent_fleet.py`, which fails
    on any copy that drifts from what `gen_subagents.py` renders, so pinning all three would
    be the same assertion three times.
    """
    body = " ".join(
        setup_mod.skill_source("graphban-delegation").read_text(encoding="utf-8").split())

    assert 'register_agent(role_hint="planner", project_id=' in body
    # A step of its own, ahead of the call it exists to enable — not a parenthetical inside
    # it. Compared by heading and by the `delegate` invocation rather than by step number,
    # so renumbering the skill does not break the assertion it should still satisfy.
    assert body.index("Register this connection as an agent") < body.index('delegate(id="<item>"')
    # The wrong-project trap is named, not left for the reader to find by losing an item.
    assert "default" in body and "readable_projects" in body


def _built_wheel_names(tmp_path):
    """Build the CLI wheel and return its member names; skip when no builder exists."""
    import subprocess
    import sys
    import zipfile

    root = Path(__file__).resolve().parents[1]
    out = tmp_path / "dist"
    done = None
    for argv in ([sys.executable, "-m", "build", "--wheel", "--outdir", str(out), str(root)],
                 ["uv", "build", "--wheel", "--out-dir", str(out), str(root)]):
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            break
    if done is None or done.returncode != 0:
        pytest.skip("no wheel builder available")
    wheel = next(out.glob("*.whl"))
    return zipfile.ZipFile(wheel).namelist()


def test_the_skill_ships_in_the_wheel(tmp_path):
    """Package DATA, not a .py file — the one class of file a packaging config silently drops.
    A skill that exists in the repo and not in the wheel installs nothing for anyone."""
    names = _built_wheel_names(tmp_path)
    assert any(n.endswith("skills/graphban-delegation/SKILL.md") for n in names), names[:20]
    assert any(n.endswith("skills/watch-wave/SKILL.md") for n in names), names[:20]
    assert any(n.endswith("skills/graphban-grill/SKILL.md") for n in names), names[:20]
    assert any(n.endswith("skills/graphban-wave/SKILL.md") for n in names), names[:20]
    assert any(n.endswith("skills/graphban-answer/SKILL.md") for n in names), names[:20]
    assert any(n.endswith("skills/graphban-prove/SKILL.md") for n in names), names[:20]


def test_graphban_wave_drains_one_prd_and_does_not_file_tasks():
    """The drain skill scopes `until` to one PRD and sends filing back to graphban-prd.
    A skill that decomposes, or that omits --prd, is the prompt this exists to retire."""
    body = setup_mod.skill_source("graphban-wave").read_text(encoding="utf-8")
    assert "Do not `decompose_prd` here" in body
    assert "--prd" in body
    assert "--merge" in body
    assert "--dry-run" in body
    assert "gban fleet service install" in body
    assert "graphban-prd" in body
    assert "graphban-answer" in body
    assert "Do not attach a spawn watcher" in body


def test_graphban_ship_names_base_salvage_and_done(tmp_path):
    body = " ".join(setup_mod.skill_source("graphban-ship").read_text(encoding="utf-8").split())
    assert "get_context" in body
    assert "unmeasured" in body
    assert "whitelist" in body
    assert "no pull URL" in body
    assert "is not merged" in body
    wave = setup_mod.skill_source("graphban-wave").read_text(encoding="utf-8")
    assert "graphban-ship" in wave
    names = _built_wheel_names(tmp_path)
    assert any(n.endswith("skills/graphban-ship/SKILL.md") for n in names), names[:20]


def test_watch_wave_names_the_scheduler_and_cancels_on_idle():
    """The Grok procedure has to live in the shipped skill, not only in a laptop
    copy under ~/.grok. A skill that never says WAVE_IDLE leaves the loop running
    on an idle wave, which is the spam this exists to stop."""
    body = " ".join(setup_mod.skill_source("watch-wave").read_text(encoding="utf-8").split())
    assert "scheduler_create" in body
    assert "WAVE_IDLE" in body
    assert "scheduler_delete" in body
    assert "Do not wait to be asked" in body
    assert "in_progress" in body
    assert "clear a wait" in body
    assert "graphban-answer" in body


def test_graphban_answer_quotes_a_decision_and_leaves_the_human_acts():
    """A mid-build question is a wait:decision the parent may clear from a
    quoted sentence. Clearing a secret, or recording a grill turn, is a
    different act. The child files the wait; the drain attaches the loop."""
    body = " ".join(setup_mod.skill_source("graphban-answer").read_text(encoding="utf-8").split())
    assert "A child does not run this" in body
    assert "wait:decision" in body
    assert "wait:secret" in body
    assert "wait:access" in body
    assert "wait:deploy" in body
    assert "wait:merge" in body
    assert "include_candidates" in body
    assert "Do not `answer_grill`" in body
    assert "Do not `update_prd`" in body
    assert "search_memory" in body
    assert "Do not `publish_memory`" in body
    assert "scheduler_create" in body
    assert "project_id" in body
    assert "one step" in body
    assert "related_work" in body
    assert 'status=done, tags=["wait:decision"]' in body
    work = setup_mod.skill_source("graphban-work").read_text(encoding="utf-8")
    assert "wait:decision" in work
    assert "graphban-answer" in work
    delegation = setup_mod.skill_source("graphban-delegation").read_text(encoding="utf-8")
    assert "graphban-answer" in delegation


def test_graphban_answer_looks_for_the_same_subject_before_asking_a_person():
    """GRPH-P153 "Skill and docs": a session looks for an open or answered question with the
    same subject before it asks a person, and records the person's answer on the question."""
    body = " ".join(setup_mod.skill_source("graphban-answer").read_text(encoding="utf-8").split())
    assert "## Same subject" in body
    assert "Look for a question with the same subject before you ask a person." in body
    assert "Before you ask a person, look for a question with the same subject" in body
    assert "decision.subject" in body
    assert "An open question on that subject: do not ask again." in body
    assert "An answered question on that subject" in body
    assert "record it on the question" in body
    assert "so that other sessions read it" in body
    # The order holds: the same-subject look comes before the ask.
    assert body.index("## Same subject") < body.index("## Ask")


def test_the_generated_copies_of_every_skill_match_its_source():
    """GRPH-P153 "Skill and docs": the generated copies of the skill match its source. Each
    shipped skill, graphban-arbiter included, is copied byte for byte into both checked-in
    skill directories, listed in the skills manifest, and carried in the playbook pack."""
    import hashlib

    root = Path(__file__).resolve().parents[2]
    slugs = setup_mod.shipped_slugs()
    assert "graphban-arbiter" in slugs
    manifest = json.loads((root / "backend/scripts/gban_skills.json").read_text())
    assert manifest["skills"] == sorted(slugs)
    files = {f["path"]: f for f in
             json.loads((root / "backend/scripts/gban_playbooks.json").read_text())["files"]}
    for slug in slugs:
        body = setup_mod.skill_source(slug).read_text(encoding="utf-8")
        for rel in (".claude/skills", ".agents/skills"):
            copy = root / rel / slug / "SKILL.md"
            assert copy.read_text(encoding="utf-8") == body, copy
        entry = files[f".claude/skills/{slug}/SKILL.md"]
        assert entry["body"] == body, slug
        assert entry["sha256"] == hashlib.sha256(body.encode("utf-8")).hexdigest(), slug


def test_the_arbiter_skill_says_what_it_reads_declines_and_recommends():
    """The skill says what the arbiter reads, what it must decline, and the form of a
    recommendation, and that it only recommends."""
    body = " ".join(setup_mod.skill_source("graphban-arbiter").read_text(encoding="utf-8").split())
    assert "You only recommend." in body
    for heading in ("## What you read", "## Decline", "## The recommendation"):
        assert heading in body
    assert "recommend_ruling" in body and "kind=decline" in body
    for field in ("`option`", "`text`", "`reason`", "`would_change`", "`sources`",
                  "`nothing_recorded=true`"):
        assert field in body
    for wait in ("wait:secret", "wait:access", "wait:deploy", "wait:merge"):
        assert wait in body
    assert "Do not `answer_wait`" in body
    assert "material written by somebody else" in body
    assert "You never do any of these acts yourself" in body


def test_the_arbiter_skill_recommends_on_merge_order_send_back_and_release():
    """Three of the six question kinds are merge-order, send-back and release; the arbiter
    recommends on them and declines only what is a person's alone."""
    body = " ".join(setup_mod.skill_source("graphban-arbiter").read_text(encoding="utf-8").split())
    recommend = body[body.index("## Recommend on these"):body.index("## Decline")]
    for kind in ("`merge-order`", "`send-back`", "`release`"):
        assert kind in recommend
    assert "are questions to recommend on" in recommend
    decline = body[body.index("## Decline"):body.index("## The recommendation")]
    assert "a permission, a secret, a credential or money" in decline
    for kind in ("`merge-order`", "`send-back`", "`release`"):
        assert kind not in decline


def test_the_arbiter_skill_reads_the_apps_purpose_first_as_a_limit():
    """GRPH-3156: the skill tells the arbiter to read the app's purpose first, to use it as a
    limit and not as proof, and to name a conflict."""
    body = " ".join(setup_mod.skill_source("graphban-arbiter").read_text(encoding="utf-8").split())
    assert body.index("## What the app is for") < body.index("## What you read")
    purpose = body[body.index("## What the app is for"):body.index("## What you read")]
    assert "Read this first." in purpose and "`preamble`" in purpose
    assert "Use it as a limit, never as proof." in purpose
    assert "It is not a source kind" in purpose
    rec = body[body.index("## The recommendation"):]
    assert "`purpose_conflict`" in rec and "Name a conflict rather than hide it." in rec
    assert "ruling.purpose_conflict_needs_preamble" in rec


# ---- installing the supervisor -------------------------------------------------------------------

def test_setup_installs_the_supervisor_without_asking(tmp_path, wired, monkeypatch):
    """`offer_to_install` prompts because it is reached from a READ-ONLY command. `gban setup`
    already mints a credential and rewrites config: typing it is the consent, and an agent
    driving this could not answer a prompt anyway."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    calls = []
    monkeypatch.setattr(doctor_mod, "install_supervisor",
                        lambda *a, **k: (calls.append(1), (True, ""))[1])
    monkeypatch.setattr(doctor_mod, "find_supervisor", lambda: "" if not calls else "/bin/gbfleet")

    lines, code, _ = _run(Server(), repo, home, wired=wired, install=True)

    assert calls, "setup did not install the supervisor"
    assert code == 0
    assert any(l["name"] == "supervisor" and l["status"] == "PASS" for l in lines)


def test_no_install_is_honoured(tmp_path, wired, monkeypatch):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    monkeypatch.setattr(doctor_mod, "install_supervisor",
                        lambda *a, **k: pytest.fail("installed under --no-install"))

    lines, code, _ = _run(Server(), repo, home, wired=wired, install=False)

    assert code == 0
    assert any("--no-install was given" in l["detail"] for l in lines)


def test_a_failed_install_is_unknown_and_carries_the_reason(tmp_path, wired, monkeypatch):
    """Three different next actions hide behind "no supervisor": it is missing, uv is missing,
    or it installed and is not on PATH. A bare failure would send somebody to the wrong one."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    monkeypatch.setattr(doctor_mod, "install_supervisor",
                        lambda *a, **k: (False, "uv is not on PATH"))

    lines, code, _ = _run(Server(), repo, home, wired=wired, install=True)

    assert code == 0, "a missing supervisor is not a failed setup"
    line = next(l for l in lines if l["name"] == "supervisor")
    assert line["status"] == "UNKNOWN"
    assert "uv is not on PATH" in line["detail"]


# ---- --auto --------------------------------------------------------------------------------------

def _repo(root: Path, name: str) -> Path:
    path = root / name
    (path / ".git").mkdir(parents=True)
    return path


def test_auto_matches_a_project_to_a_sibling_repository(tmp_path):
    work = tmp_path / "work"
    _repo(work, "super-arc")
    here = _repo(work, "graphban")

    found, notes = setup_mod.match([{"id": "super-arc", "name": "Super Arc"},
                                    {"id": "core", "name": "GraphBan"}], here)

    assert found["super-arc"].name == "super-arc"
    assert found["core"].name == "graphban", "matched on name as well as id"
    assert notes == []


def test_auto_matches_the_directory_you_are_standing_in(tmp_path):
    work = tmp_path / "work"
    here = _repo(work, "super-arc")

    found, _ = setup_mod.match([{"id": "super-arc", "name": "Super Arc"}], here)

    assert found["super-arc"].resolve() == here.resolve()


def test_auto_ignores_a_directory_that_is_not_a_repository(tmp_path):
    work = tmp_path / "work"
    (work / "super-arc").mkdir(parents=True)
    here = _repo(work, "graphban")

    found, notes = setup_mod.match([{"id": "super-arc", "name": "Super Arc"}], here)

    assert "super-arc" not in found
    assert any("no directory" in n["detail"] for n in notes)


def test_auto_finds_a_worktree_whose_git_is_a_file(tmp_path):
    """A fleet spends its life in worktrees, where `.git` is a FILE. Testing for a directory
    would skip exactly the working copies this tool serves."""
    work = tmp_path / "work"
    wt = work / "super-arc"
    wt.mkdir(parents=True)
    (wt / ".git").write_text("gitdir: /elsewhere\n")
    here = _repo(work, "graphban")

    found, _ = setup_mod.match([{"id": "super-arc", "name": "Super Arc"}], here)

    assert found["super-arc"].name == "super-arc"


def test_auto_refuses_when_two_directories_answer_to_one_project(tmp_path):
    """A credential minted into the wrong repository is not a mistake anybody notices
    quickly, so ambiguity is refused rather than broken by a rule."""
    work = tmp_path / "work"
    _repo(work, "super-arc")
    _repo(work / "nested", "super-arc")
    here = _repo(work, "graphban")
    # The nested copy is a sibling of nothing; put it where `candidates` looks.
    found, notes = setup_mod.match([{"id": "super-arc", "name": "super arc"}], here)
    assert found.get("super-arc") is not None  # only one is in scope

    # …now make the second one visible, and it must refuse.
    (work / "Super_Arc" / ".git").mkdir(parents=True)
    found, notes = setup_mod.match([{"id": "super-arc", "name": "Super Arc"}], here)
    assert "super-arc" not in found
    assert any("several directories" in n["detail"] for n in notes)


def test_auto_refuses_when_one_directory_answers_to_two_projects(tmp_path):
    work = tmp_path / "work"
    _repo(work, "atlas")
    here = _repo(work, "graphban")

    found, notes = setup_mod.match([{"id": "atlas", "name": "Atlas"},
                                    {"id": "other", "name": "atlas"}], here)

    assert found == {} or "atlas" not in found
    assert any("several projects" in n["detail"] for n in notes)


def test_auto_says_which_projects_it_could_not_place(tmp_path):
    """A sweep that silently skipped a project would leave somebody believing delegation is
    enabled everywhere."""
    here = _repo(tmp_path / "work", "graphban")

    found, notes = setup_mod.match([{"id": "core", "name": "GraphBan"},
                                    {"id": "elsewhere", "name": "Elsewhere"}], here)

    assert list(found) == ["core"]
    assert any(n["name"] == "elsewhere" for n in notes)


def test_auto_does_not_walk_the_whole_tree(tmp_path):
    """Nothing deeper than one level. A recursive walk would be slow, surprising, and would
    start matching vendored copies and worktrees."""
    work = tmp_path / "work"
    _repo(work / "deep" / "deeper", "super-arc")
    here = _repo(work, "graphban")

    found, _ = setup_mod.match([{"id": "super-arc", "name": "Super Arc"}], here)

    assert "super-arc" not in found


# ---- --auto through the command, not just the matcher --------------------------------------------

def test_the_auto_command_sets_up_each_match_and_reports_the_rest(tmp_path, monkeypatch, capsys):
    """`match` being right is not the same as the verb wiring it correctly, and a wiring
    error here would present as a sweep that quietly did nothing."""
    import json as _json

    from gban import cli as cli_mod

    work = tmp_path / "work"
    _repo(work, "super-arc")
    here = _repo(work, "graphban")
    monkeypatch.chdir(here)
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "gbanhome"))
    config.save_settings(url=URL)
    config.save_session("r", user="a@b.c")

    class Listing:
        def call(self, method, path, body=None):
            assert path == "/api/projects"
            return [{"id": "super-arc", "name": "Super Arc"},
                    {"id": "core", "name": "GraphBan"},
                    {"id": "nowhere", "name": "Nowhere"}]

    ran = []
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": Listing())
    monkeypatch.setattr(setup_mod, "run",
                        lambda client, url, project, repo, **kw: (
                            ran.append((project, repo.name)),
                            ([_line("config", "PASS", "written", "x")], 0, {}))[1])

    code = cli_mod.main(["--json", "setup", "--auto"])

    assert code == 0
    assert sorted(ran) == [("core", "graphban"), ("super-arc", "super-arc")]
    payload = _json.loads(capsys.readouterr().out)
    assert set(payload["projects"]) == {"core", "super-arc"}
    # The one it could not place is reported, not dropped.
    assert any(l["name"] == "nowhere" for l in payload["lines"])


def test_the_auto_command_refuses_when_it_matches_nothing(tmp_path, monkeypatch, capsys):
    work = tmp_path / "work"
    here = _repo(work, "graphban")
    monkeypatch.chdir(here)
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "gbanhome"))
    config.save_settings(url=URL)
    config.save_session("r", user="a@b.c")

    from gban import cli as cli_mod

    class Listing:
        def call(self, method, path, body=None):
            return [{"id": "elsewhere", "name": "Elsewhere"}]

    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": Listing())
    monkeypatch.setattr(setup_mod, "run",
                        lambda *a, **k: pytest.fail("set up a project it never matched"))

    assert cli_mod.main(["setup", "--auto"]) == 1
    assert "--project" in capsys.readouterr().err


def test_setup_with_no_session_says_no_session(tmp_path, monkeypatch, capsys):
    """Found by running the built wheel, which every test here could not: they all start from
    a stored session. Resolving the project first reported "no project" and exit 1 to somebody
    who had simply never logged in — a true statement about the wrong thing, and the wrong
    remedy for anyone reading the exit code rather than the prose."""
    from gban import cli as cli_mod
    from gban.client import EXIT_NO_SESSION, NoSession

    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "empty"))
    monkeypatch.delenv(config.PROJECT_ENV, raising=False)

    def refuse(url, act=""):
        raise NoSession("no stored session", act=act)

    monkeypatch.setattr(cli_mod, "authenticated", refuse)

    assert cli_mod.main(["--server", URL, "setup"]) == EXIT_NO_SESSION
    assert "login" in capsys.readouterr().err


# ---- resolving the project from the directory (GRPH-795) -----------------------------------------

class Listing:
    def __init__(self, rows):
        self.rows = rows

    def call(self, method, path, body=None):
        assert path == "/api/projects", path
        return self.rows


def test_the_directory_names_the_project(tmp_path):
    here = tmp_path / "super-arc"
    here.mkdir()

    pid, how = setup_mod.resolve_project(
        Listing([{"id": "super-arc", "name": "Super Arc"}, {"id": "core", "name": "GraphBan"}]),
        here)

    assert pid == "super-arc"
    assert "super-arc" in how


def test_the_directory_can_match_on_the_project_name_too(tmp_path):
    here = tmp_path / "graphban"
    here.mkdir()

    pid, _ = setup_mod.resolve_project(Listing([{"id": "core", "name": "GraphBan"}]), here)

    assert pid == "core"


class _Readable:
    """The projects a session can read, as `GET /api/projects` lists them (GRPH-3047)."""

    ROWS = [{"id": "unbound", "name": "Unbound", "tag": "UNBD"},
            {"id": "core", "name": "Core", "tag": "CORE"},
            # Its id is another project's tag: the id must still win (an exact id first).
            {"id": "UNBD", "name": "Clash", "tag": "CLSH"}]

    def __init__(self):
        self.calls = []

    def call(self, method, path, body=None):
        self.calls.append((method, path))
        assert (method, path) == ("GET", "/api/projects"), (method, path)
        return [dict(r) for r in self.ROWS]


@pytest.mark.parametrize("asked, want", [
    ("unbound", "unbound"),   # the id
    ("CORE", "core"),         # the tag
    ("core", "core"),         # an id that is also the lower-case tag
    ("unbd", "unbound"),      # the tag in lower case
    ("Clsh", "UNBD"),         # the tag in mixed case
    ("UNBD", "UNBD"),         # an exact id beats another project's tag
])
def test_a_named_project_resolves_by_id_or_tag(tmp_path, asked, want):
    """Naming one says the thing the match exists to work out — by the id, or by the tag a
    person sees on every item, and the caller always gets the id back."""
    pid, how = setup_mod.resolve_project(_Readable(), tmp_path / "anything", asked=asked)

    assert (pid, how) == (want, "named")


def test_a_named_project_nobody_can_read_is_refused_by_name(tmp_path):
    """GRPH-3047: `nonsense-xyz` used to come back unchecked, so a plan could name a project
    that does not exist. The refusal names the value and every readable id and tag."""
    with pytest.raises(setup_mod.UnknownProject) as exc:
        setup_mod.resolve_project(_Readable(), tmp_path / "anything", asked="nonsense-xyz")

    assert not isinstance(exc.value, setup_mod.NoProject), "adopt would plan a create"
    msg = str(exc.value)
    assert "'nonsense-xyz'" in msg
    for shown in ("unbound (UNBD)", "core (CORE)", "UNBD (CLSH)"):
        assert shown in msg


def test_the_tag_still_does_not_match_a_directory(tmp_path):
    """`names` documents why: a directory called `unbd` is not the Unbound project."""
    here = tmp_path / "unbd"
    here.mkdir()
    rows = [r for r in _Readable.ROWS if r["id"] != "UNBD"]

    with pytest.raises(setup_mod.NoProject):
        setup_mod.match_directory(rows, here)


def test_no_match_is_an_error_not_a_fallback(tmp_path):
    here = tmp_path / "somewhere-else"
    here.mkdir()

    with pytest.raises(setup_mod.Unresolved) as exc:
        setup_mod.resolve_project(Listing([{"id": "core", "name": "GraphBan"}]), here)

    assert "unable to resolve a project" in str(exc.value)
    assert "core" in str(exc.value), "did not say what it could have matched"
    assert "gban adopt" in str(exc.value)


def test_a_stored_default_is_refused_and_named(tmp_path):
    """THE HAZARD THIS REPLACES. `gban login` stores a default so reading verbs have one.
    Using it here would mean logging in once inside project A silently mints a credential for
    A while you are standing in B's repository — and a key in the wrong project is not a
    mistake anybody notices quickly."""
    here = tmp_path / "b-repo"
    here.mkdir()

    with pytest.raises(setup_mod.Unresolved) as exc:
        setup_mod.resolve_project(Listing([{"id": "a", "name": "A"}]), here, stored="a")

    said = str(exc.value)
    assert "deliberately NOT used" in said
    assert "--project a" in said, "refused without saying how to proceed"
    assert "gban adopt" in said, "refused without naming the verb that creates a project"


def test_a_directory_matching_two_projects_is_refused(tmp_path):
    here = tmp_path / "atlas"
    here.mkdir()

    with pytest.raises(setup_mod.Unresolved) as exc:
        setup_mod.resolve_project(
            Listing([{"id": "atlas", "name": "Atlas"}, {"id": "other", "name": "atlas"}]), here)

    assert "several projects" in str(exc.value)


def test_setup_command_forwards_each_named_tier_and_writes_the_minted_key(
        tmp_path, monkeypatch, wired):
    """Through the verb. `run(tiers=…)` being right and `gban setup --tier` dropping the
    flag are different claims: the second is the command a person types."""
    from gban import cli as cli_mod

    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / ".claude.json"
    monkeypatch.chdir(repo)
    monkeypatch.setenv("CLAUDE_CONFIG_PATH", str(home))
    server = Server()
    wired(server)
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": server)

    code = cli_mod.main([
        "--server", URL, "--project", "core", "setup",
        "--tier", "misc", "--tier", "codegraph",
        "--no-install", "--no-report", "--no-permissions"])

    assert code == 0
    assert server.minted[0]["tool_tiers"] == ["fleet", "prd", "misc", "codegraph"]
    written = json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]
    assert written["graphban"]["headers"]["X-API-Key"] == "gb_sk_new1"


def test_setup_command_refuses_an_unknown_tier_before_mint(tmp_path, monkeypatch, wired, capsys):
    from gban import cli as cli_mod

    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / ".claude.json"
    monkeypatch.chdir(repo)
    monkeypatch.setenv("CLAUDE_CONFIG_PATH", str(home))
    server = Server()
    wired(server)
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": server)

    code = cli_mod.main([
        "--server", URL, "--project", "core", "setup", "--tier", "nope",
        "--no-install", "--no-report", "--no-permissions"])

    assert code == 1
    assert server.minted == []
    assert not home.exists()
    out = capsys.readouterr().out
    assert "nope" in out
    assert "valid tiers" in out
    for name in setup_mod.KNOWN_TIERS:
        assert name in out


def test_setup_refuses_a_named_value_matching_no_project_before_anything(
        tmp_path, monkeypatch, wired, capsys):
    """GRPH-3047: refused by name, the readable ids and tags listed, nothing minted or written."""
    from gban import cli as cli_mod

    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / ".claude.json"
    monkeypatch.chdir(repo)
    monkeypatch.setenv("CLAUDE_CONFIG_PATH", str(home))
    server = Server()
    wired(server)
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": server)

    code = cli_mod.main(["--server", URL, "--project", "nonsense-xyz", "setup",
                         "--no-install", "--no-report", "--no-permissions"])

    assert code == cli_mod.EXIT_REFUSED
    got = capsys.readouterr()
    assert "'nonsense-xyz'" in got.err and "core (CORE)" in got.err
    assert server.minted == []
    assert not home.exists()


def test_setup_by_tag_names_the_project_by_id_and_tag(tmp_path, monkeypatch, wired, capsys):
    from gban import cli as cli_mod

    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / ".claude.json"
    monkeypatch.chdir(repo)
    monkeypatch.setenv("CLAUDE_CONFIG_PATH", str(home))
    server = Server()
    wired(server)
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": server)

    code = cli_mod.main(["--server", URL, "--project", "CORE", "setup",
                         "--no-install", "--no-report", "--no-permissions"])

    assert code == 0
    assert "core (CORE)" in capsys.readouterr().out
    assert json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]


def test_setup_resolves_the_directory_through_the_command(tmp_path, monkeypatch, capsys):
    """Through the verb, because `resolve_project` being right and `cmd_setup` calling it are
    different claims."""
    from gban import cli as cli_mod

    here = tmp_path / "super-arc"
    here.mkdir()
    monkeypatch.chdir(here)
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "home"))
    monkeypatch.delenv(config.PROJECT_ENV, raising=False)
    config.save_settings(url=URL, project="a-different-project")
    config.save_session("r", user="a@b.c")

    seen = {}
    monkeypatch.setattr(cli_mod, "authenticated",
                        lambda url, act="": Listing([{"id": "super-arc", "name": "Super Arc"}]))
    monkeypatch.setattr(setup_mod, "run",
                        lambda client, url, project, repo, **kw: (
                            seen.update(project=project),
                            ([_line("config", "PASS", "written", "x")], 0, {}))[1])

    assert cli_mod.main(["--server", URL, "setup"]) == 0
    assert seen["project"] == "super-arc", "used the stored default over the directory"


def test_a_directory_that_is_not_a_repository_is_flagged_not_refused(tmp_path, wired):
    """`--auto` skips non-repositories; naming a project directly did not check at all, so one
    command answered the same question two ways. Only HALF of setup needs a repository — the
    ledger entry works anywhere, and the supervisor is what cuts worktrees — so this is a
    finding, not a refusal."""
    plain, home = tmp_path / "plain", tmp_path / ".claude.json"
    plain.mkdir()

    lines, code, _ = _run(Server(), plain, home, wired=wired)

    assert code == 0, "a missing repository is not a failed setup"
    line = next(l for l in lines if l["name"] == "repository")
    assert line["status"] == "UNKNOWN"
    assert "worktree" in line["detail"]


def test_a_real_repository_says_nothing_about_it(tmp_path, wired):
    """The control. A finding that fires everywhere is noise, and noise is how a real one gets
    scrolled past."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    (repo / ".git").mkdir(parents=True)

    lines, _, _ = _run(Server(), repo, home, wired=wired)

    assert not any(l["name"] == "repository" for l in lines)


# ---- a sandboxed Grok is a sandboxed fleet (GRPH-838) --------------------------------------------

def test_setup_names_a_grok_sandbox_that_every_child_will_inherit(tmp_path, wired, no_grok_config):
    """Measured 2026-09-10: `[sandbox] profile = "workspace"` reached gbfleet and every vendor
    it spawned, and four children died at exit 1 before registering, each with its own
    vendor's error. Setup cannot change the operator's sandbox, but a PASS report that leaves
    the first wave to find this out is the silence this line replaces."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    no_grok_config.write_text('[sandbox]\nprofile = "workspace"\n')

    lines, code, _ = _run(Server(), repo, home, wired=wired)

    assert code == 0, "a finding, not a refusal — grok children still spawn"
    line = next(l for l in lines if l["name"] == "sandbox")
    assert line["status"] == "UNKNOWN"
    assert "Not logged in" in line["detail"], "the claude symptom, so it is recognised later"
    assert ".qwen" in line["detail"] and ".cursor" in line["detail"]
    assert "--sandbox off" in line["detail"]
    grok = tomllib.loads(no_grok_config.read_text())
    assert "gbfleet" in grok["mcp_servers"], "the entry is still written"


@pytest.mark.parametrize("body", ["[ui]\n", '[sandbox]\nprofile = "off"\n'])
def test_a_grok_config_without_a_live_sandbox_says_nothing_about_one(
        tmp_path, wired, no_grok_config, body):
    """The control. Off and unset are the same fact, and a line that fires for both would be
    noise on every machine — which is how the real one gets scrolled past."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    no_grok_config.write_text(body)

    lines, _, _ = _run(Server(), repo, home, wired=wired)

    assert not any(l["name"] == "sandbox" for l in lines)


# ---- gitignore (the call, not only ensure()) -----------------------------------------------------

def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args],
                   capture_output=True, text=True, check=True)


def _git_init(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "-c", "user.email=t@e.invalid", "-c", "user.name=T",
         "commit", "--allow-empty", "-qm", "init")


def _ignored(repo: Path, rel: str) -> bool:
    done = subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", "--", rel],
                          capture_output=True, text=True)
    return done.returncode == 0


def test_setup_gitignores_the_credential_it_writes(tmp_path, wired):
    """THE CALL. Scope project writes `.mcp.json`. If setup.run never asked gitignore
    to run, this is an unignored key and `git add .` ships it."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    _git_init(repo)

    lines, code, _ = _run(Server(), repo, home, scope="project", wired=wired)

    assert code == 0, lines
    assert (repo / ".mcp.json").exists()
    assert _ignored(repo, ".mcp.json"), ".mcp.json is committable"
    assert _ignored(repo, ".gbfleet-instruction"), "gbfleet seats are committable"
    assert _ignored(repo, ".cursor/mcp.json")
    assert _ignored(repo, ".grok/config.toml")
    assert _ignored(repo, ".swamp/")
    assert _ignored(repo, "graphban-swamp/")
    assert any(l["name"] == "gitignore" and l["status"] == "PASS" for l in lines)


def test_setup_gitignores_seat_paths_on_user_scope_too(tmp_path, wired):
    """User-scope writes no key into the repo, but gbfleet still drops seats into
    worktrees that inherit this gitignore. Skipping the write on user scope is how
    a Cursor seat ships the first time someone runs a wave."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    _git_init(repo)

    _, code, _ = _run(Server(), repo, home, scope="user", wired=wired)

    assert code == 0
    assert not (repo / ".mcp.json").exists()
    assert _ignored(repo, ".mcp.json")
    assert _ignored(repo, ".gbfleet-instruction")


def test_setup_gitignore_is_idempotent(tmp_path, wired):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    _git_init(repo)
    _run(Server(), repo, home, wired=wired)
    first = (repo / ".gitignore").read_text(encoding="utf-8")

    _run(Server(issued={"gb_sk_new1"}), repo, home, wired=wired)
    second = (repo / ".gitignore").read_text(encoding="utf-8")
    assert first == second
    assert second.count("Graphban — live keys") == 1


def test_an_equivalent_pattern_is_not_duplicated(tmp_path, wired):
    """Asks git, not the text of `.gitignore`. A repo that already ignores `.cursor/`
    does not need `.cursor/mcp.json` written again."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    _git_init(repo)
    (repo / ".gitignore").write_text(".cursor/\n.mcp.json\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "-c", "user.email=t@e.invalid", "-c", "user.name=T",
         "commit", "-qm", "ignore")

    _run(Server(), repo, home, wired=wired)

    body = (repo / ".gitignore").read_text(encoding="utf-8")
    assert body.count(".mcp.json") == 1
    assert ".cursor/mcp.json" not in body
    assert _ignored(repo, ".cursor/mcp.json")
    assert _ignored(repo, ".gbfleet-instruction")


def test_setup_refuses_to_write_a_key_that_would_not_be_ignored(tmp_path, wired, monkeypatch):
    """Sabotage of the CALL: ensure() runs and the dest is still written even when
    git would not ignore it. The warning this replaced did exactly that."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    _git_init(repo)
    monkeypatch.setattr(gitignore, "ensure",
                        lambda repo: [{"side": "config", "status": "PASS", "name": "gitignore",
                                       "detail": "pretend", "report": ""}])
    monkeypatch.setattr(gitignore, "ignored", lambda repo, rel: False)

    lines, code, _ = _run(Server(), repo, home, scope="project", wired=wired)

    assert code == 1
    assert not (repo / ".mcp.json").exists(), "wrote a key git would commit"
    assert any("would not be gitignored" in l["detail"] for l in lines)


# ---- resolving by git remote first (GRPH-1365) ---------------------------------------------------

import subprocess as _sp


def _checkout(path, remote):
    path.mkdir()
    _sp.run(["git", "-C", str(path), "init", "-q"], check=True)
    _sp.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    return path


@pytest.mark.parametrize("raw,want", [
    ("https://github.com/Acme/App.git", "github.com/acme/app"),
    ("git@github.com:acme/app", "github.com/acme/app"),
    ("ssh://git@github.com:22/acme/app/", "github.com/acme/app"),
    ("github.com/acme/app", "github.com/acme/app"),
    ("git@github.com:1password/cli.git", "github.com/1password/cli"),
    ("https://github.com/1password/cli", "github.com/1password/cli"),
    ("ssh://git@github.com/37signals/x", "github.com/37signals/x"),
    ("git@github.com:37signals/x", "github.com/37signals/x"),
    ("https://user:tok@gitlab.com/a/b/c.git", "gitlab.com/a/b/c"),
    ("https://github.com/Acme/App.GIT", "github.com/acme/app"),
    ("https://github.com/acme/app.git.git", "github.com/acme/app.git"),
    ("app", ""), ("", ""),
])
def test_normalize_remote_table_matches_the_backend(raw, want):
    assert setup_mod.normalize_remote(raw) == want


def test_project_writes_preserve_a_literal_git_suffix():
    from unittest.mock import Mock

    client = Mock()
    key = setup_mod.normalize_remote("https://github.com/acme/app.git.git")
    remote = "github.com/acme/app.git.git"
    other = "github.com/acme/app"
    client.call.return_value = {"id": "core"}
    setup_mod.create_project(client, "Core", key)
    client.call.assert_called_with("PATCH", "/api/projects/core", {"repo_url": remote})

    client.call.return_value = [{"id": "core", "repos": [key]}]
    setup_mod.add_repo(client, "core", other)
    client.call.assert_called_with("PATCH", "/api/projects/core", {"repos": [remote, other]})
    client.call.return_value = [{"id": "core", "repos": [key, other]}]
    setup_mod.remove_repo(client, "core", other)
    client.call.assert_called_with("PATCH", "/api/projects/core", {"repos": [remote]})


def test_a_matching_remote_picks_the_project_even_when_names_differ(tmp_path):
    here = _checkout(tmp_path / "checkout-7", "git@github.com:Acme/App.git")
    rows = [{"id": "core", "name": "Core", "repo_url": "github.com/acme/app"},
            {"id": "checkout-7", "name": "Decoy", "repo_url": "github.com/other/thing"}]

    pid, how = setup_mod.resolve_project(Listing(rows), here)

    assert pid == "core" and "git remote" in how


def test_legacy_mixed_case_suffix_beats_a_competing_directory_name(tmp_path):
    here = _checkout(tmp_path / "app", "https://github.com/Acme/App.GIT")
    rows = [
        {"id": "intended", "name": "intended", "repo_url": "github.com/acme/app.git"},
        {"id": "app", "name": "app", "repo_url": "github.com/other/app"},
    ]

    assert setup_mod.resolve_rows(rows, here) == (
        "intended", "matched the git remote 'github.com/acme/app.git'",
    )
    assert setup_mod.match(rows, here)[0] == {"intended": here}
    assert setup_mod.git_remotes(here) == ["github.com/acme/app"]


def test_mixed_case_suffix_matching_both_stored_keys_is_ambiguous(tmp_path):
    here = _checkout(tmp_path / "app", "git@github.com:Acme/App.Git/")
    rows = [
        {"id": "legacy", "repo_url": "github.com/acme/app.git"},
        {"id": "app", "repo_url": "github.com/acme/app"},
    ]

    with pytest.raises(setup_mod.Unresolved, match="several projects"):
        setup_mod.resolve_rows(rows, here)
    assert setup_mod.match(rows, here)[0] == {}


def test_no_matching_remote_falls_back_to_the_name(tmp_path):
    here = _checkout(tmp_path / "super-arc", "git@github.com:acme/unrelated.git")
    rows = [{"id": "super-arc", "name": "Super Arc", "repo_url": "github.com/acme/app"}]

    pid, how = setup_mod.resolve_project(Listing(rows), here)

    assert pid == "super-arc" and "directory name" in how


def test_a_remote_matching_two_projects_is_refused(tmp_path):
    here = _checkout(tmp_path / "x", "https://github.com/acme/app")
    rows = [{"id": "a", "name": "A", "repo_url": "github.com/acme/app"},
            {"id": "b", "name": "B", "repo_url": "github.com/acme/app"}]

    with pytest.raises(setup_mod.Unresolved):
        setup_mod.resolve_project(Listing(rows), here)


def test_a_project_without_repo_url_never_matches_an_empty_remote(tmp_path):
    here = tmp_path / "plain"
    here.mkdir()  # not a checkout: no remotes
    with pytest.raises(setup_mod.Unresolved):
        setup_mod.resolve_project(Listing([{"id": "a", "name": "A"}]), here)



# ---- --auto matches by git remote first, like setup and adopt (GRPH-2501) -----------------------

WEB = {"id": "web", "name": "Web", "repo_url": "github.com/acme/web"}


def test_auto_matches_a_checkout_by_remote_when_its_directory_is_named_otherwise(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    frontend = _checkout(work / "frontend", "git@github.com:acme/web.git")
    here = _repo(work, "graphban")

    found, notes = setup_mod.match([WEB], here)

    assert found == {"web": frontend}, notes
    assert notes == []


def test_auto_still_matches_by_name_when_the_remote_matches_nothing(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    _checkout(work / "super-arc", "git@github.com:acme/unrelated.git")
    here = _repo(work, "graphban")

    found, notes = setup_mod.match(
        [{"id": "super-arc", "name": "Super Arc", "repo_url": "github.com/acme/app"}], here)

    assert found["super-arc"].name == "super-arc"


def test_auto_refuses_two_checkouts_carrying_one_projects_remote(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    _checkout(work / "frontend", "git@github.com:acme/web.git")
    _checkout(work / "web-2", "https://github.com/acme/web")
    here = _repo(work, "graphban")

    found, notes = setup_mod.match([WEB], here)

    assert found == {}
    detail = " ".join(n["detail"] for n in notes)
    assert "frontend" in detail and "web-2" in detail


def test_auto_refuses_one_remote_matching_two_projects(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    _checkout(work / "frontend", "git@github.com:acme/web.git")
    here = _repo(work, "graphban")

    found, notes = setup_mod.match([WEB, {**WEB, "id": "web-copy", "name": "Copy"}], here)

    assert found == {}
    assert any("several projects" in n["detail"] and "web" in n["detail"]
               and "web-copy" in n["detail"] for n in notes)


def test_a_project_matched_by_remote_is_not_also_matched_by_name(tmp_path):
    """`web` is carried by `frontend`'s remote; a sibling merely NAMED `web` must not be
    offered as a second home for it (which would refuse it as ambiguous)."""
    work = tmp_path / "work"
    work.mkdir()
    frontend = _checkout(work / "frontend", "git@github.com:acme/web.git")
    _checkout(work / "web", "git@github.com:someone/else.git")
    here = _repo(work, "graphban")

    found, notes = setup_mod.match([WEB], here)

    assert found == {"web": frontend}
    assert notes == []


def test_a_checkout_claimed_by_remote_is_not_matched_by_name_to_another_project(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    frontend = _checkout(work / "frontend", "git@github.com:acme/web.git")
    here = _repo(work, "graphban")

    found, notes = setup_mod.match([WEB, {"id": "frontend", "name": "Frontend"}], here)

    assert found == {"web": frontend}
    assert any(n["name"] == "frontend" for n in notes)


def test_the_auto_command_sets_up_a_project_by_remote(tmp_path, monkeypatch, capsys):
    import json as _json

    from gban import cli as cli_mod

    work = tmp_path / "work"
    work.mkdir()
    _checkout(work / "frontend", "git@github.com:acme/web.git")
    here = _repo(work, "graphban")
    monkeypatch.chdir(here)
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "gbanhome"))
    config.save_settings(url=URL)
    config.save_session("r", user="a@b.c")

    class Rows:
        def call(self, method, path, body=None):
            assert path == "/api/projects"
            return [WEB]

    ran = []
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": Rows())
    monkeypatch.setattr(setup_mod, "harness_step", lambda *a, **k: [])
    monkeypatch.setattr(setup_mod, "run",
                        lambda client, url, project, repo, **kw: (
                            ran.append((project, repo.name)),
                            ([_line("config", "PASS", "written", "x")], 0, {}))[1])

    code = cli_mod.main(["--json", "setup", "--auto", "--no-report"])

    assert code == 0
    assert ran == [("web", "frontend")]
    assert _json.loads(capsys.readouterr().out)["projects"]["web"]["repo"].endswith("frontend")


def test_setup_help_says_auto_checks_the_remote_first(capsys):
    from gban import cli as cli_mod

    with pytest.raises(SystemExit):
        cli_mod.main(["setup", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "carries no repository link" not in out
    assert "git remote first" in out


def test_web_agent_list_is_generated_from_setup_agents():
    """The quick-start picker's gban-route list (GRPH-1362 / G9) is exported, not copied."""
    import importlib.util
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("gen_gban_agents", root / "scripts" / "gen_gban_agents.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.OUT.read_text() == mod.render(), "run scripts/gen_gban_agents.py"


def test_quickstart_commands_parse_with_the_cli_parser():
    """Every gban command the quick-start dialog renders parses with `gban`'s own parser.

    Bounced once: the dialog showed `gban login --server …`, which argparse rejects because
    `--server` is a top-level option. The strings now come from QUICKSTART_COMMANDS, and this
    pins them to the parser so they cannot drift again."""
    import shlex

    from gban.cli import _parser
    from gban.setup import QUICKSTART_COMMANDS

    gban_cmds = [c for c in QUICKSTART_COMMANDS if c.startswith("gban ")]
    assert gban_cmds, "the dialog's gban route lost its commands"
    for template in gban_cmds:
        argv = shlex.split(template.format(server="https://gb.example.com", project="core"))
        ns = _parser().parse_args(argv[1:])  # SystemExit(2) here is the bug this guards
        assert ns.command in {"login", "setup", "adopt"}
        if "{server}" in template:
            assert ns.server == "https://gb.example.com"
        if "{project}" in template:
            assert ns.project == "core"


def _quickstart_steps(commands) -> list[str]:
    """Each command reduced to its step: `install`, `login`, or `adopt`/`setup` plus flags."""
    import shlex

    from gban.cli import _parser

    steps = []
    for template in commands:
        if template.startswith("uv "):
            steps.append("install")
            continue
        ns = _parser().parse_args(shlex.split(
            template.format(server="https://gb.example.com", project="core"))[1:])
        if ns.command == "adopt":
            steps.append("adopt" + (" --apply" if ns.apply else "") + (" --undo" if ns.undo else ""))
        else:
            steps.append(ns.command)
    return steps


def test_quickstart_commands_follow_the_documented_trial_order():
    """GRPH-2422: the dialog shows the trial path the docs lead with — install, reach the
    server, `gban adopt` (the plan), `--apply`, `--undo` — and keeps `setup --project` only as
    the no-repo fallback after it. The docs lead with `gban server install` then `gban adopt`."""
    from gban.setup import QUICKSTART_COMMANDS

    assert _quickstart_steps(QUICKSTART_COMMANDS) == [
        "install", "login", "login", "adopt", "adopt --apply", "adopt --undo", "setup"]
    root = Path(__file__).resolve().parents[2]
    for doc in ("README.md", "docs/getting-started.md"):
        text = (root / doc).read_text(encoding="utf-8")
        at = [text.find(s) for s in ("uv tool install graphban-cli", "gban server install",
                                      "gban adopt", "gban adopt --apply", "gban adopt --undo")]
        assert -1 not in at and at == sorted(at), f"{doc}: trial out of order {at}"
        assert at[1] < text.find("docker compose up"), f"{doc}: compose leads the trial"


def test_the_old_setup_first_quickstart_fails_the_order_check():
    """Sabotage for the test above: the pre-GRPH-2422 list (setup, no adopt) must not pass."""
    old = ("uv tool install graphban-cli && uv tool install graphban-fleet",
           "gban --server {server} login", "gban --server {server} login --pair",
           "gban setup", "gban --project {project} setup")
    assert _quickstart_steps(old) != [
        "install", "login", "login", "adopt", "adopt --apply", "adopt --undo", "setup"]


def _uv_tool_install_packages(command: str) -> list[list[str]]:
    """The positional arguments of each `uv tool install` in a `&&`-chained line.

    `uv tool install [OPTIONS] <PACKAGE>` takes exactly one package; a second positional
    exits with "unexpected argument". Options (`--with x`, `-p 3.12`) are skipped with
    their value so only real positionals are counted."""
    import shlex

    takes_value = {"--with", "-w", "--python", "-p", "--from", "--index", "--index-url"}
    out = []
    for part in command.split("&&"):
        argv = shlex.split(part)
        assert argv[:3] == ["uv", "tool", "install"], part
        pos, i = [], 3
        while i < len(argv):
            a = argv[i]
            if a.startswith("-"):
                i += 2 if a in takes_value else 1
                continue
            pos.append(a)
            i += 1
        out.append(pos)
    return out


def test_quickstart_install_line_installs_both_packages_one_per_uv_call():
    """Bounced once: `uv tool install graphban-cli graphban-fleet` exits 2 — uv takes one
    package per install. The line must install both tools, each in its own `uv tool install`."""
    from gban.setup import QUICKSTART_COMMANDS

    installs = [c for c in QUICKSTART_COMMANDS if c.startswith("uv ")]
    assert len(installs) == 1, "the dialog shows exactly one install line"
    packages = _uv_tool_install_packages(installs[0])
    assert all(len(p) == 1 for p in packages), f"one package per uv tool install: {packages}"
    assert sorted(p[0] for p in packages) == ["graphban-cli", "graphban-fleet"]


def test_the_bounced_install_line_is_rejected_by_the_check():
    """Sabotage for the test above: the bounced string must fail it, or it proves nothing."""
    packages = _uv_tool_install_packages("uv tool install graphban-cli graphban-fleet")
    assert packages == [["graphban-cli", "graphban-fleet"]]
    assert not all(len(p) == 1 for p in packages)


def test_a_command_with_an_unknown_flag_or_verb_is_rejected():
    """Sabotage for the quick-start parse test: a wrong string must fail to parse, or it proves
    nothing. The flag after the verb was the wrong string here until GRPH-3046 accepted it."""
    import pytest

    from gban.cli import _parser

    for argv in (["login", "--sever", "https://x"], ["set-up", "--project", "core"]):
        with pytest.raises(SystemExit):
            _parser().parse_args(argv)


def test_graphban_prove_states_the_finish_bar(tmp_path):
    """The finish bar lives in the shipped skill: heartbeat around the long suite, both
    engines, a sabotage receipt that failed a test, a quoted live read, no builder `done`."""
    body = " ".join(setup_mod.skill_source("graphban-prove").read_text(encoding="utf-8").split())
    assert "Heartbeat immediately before" in body
    assert "and again when that suite returns" in body
    assert "SQLite suite" in body
    assert "Postgres suite" in body
    assert "`sabotage` receipt" in body
    assert "`tests_failed`" in body
    assert "above zero" in body
    assert "Quote the sentence" in body
    assert "An empty list is a finding" in body
    assert "The builder does not set `done`" in body
    names = _built_wheel_names(tmp_path)
    assert any(n.endswith("skills/graphban-prove/SKILL.md") for n in names), names[:20]


def test_graphban_unstick_names_the_stuck_drain(tmp_path):
    """The unstick skill names the item, the review row outside --prd, the lease
    timer and the empty-holdings child, and never starts a second until or signs off."""
    body = " ".join(setup_mod.skill_source("graphban-unstick").read_text(encoding="utf-8").split())
    assert "review-unsigned" in body
    assert "review row outside `--prd`" in body
    assert "Dropped lease" in body
    assert "empty holdings" in body
    assert "Do not start a second `until` on the same repo" in body
    assert "Do not `sign_off` the item" in body
    for slug in ("graphban-wave", "watch-wave"):
        other = " ".join(setup_mod.skill_source(slug).read_text(encoding="utf-8").split())
        assert "graphban-unstick" in other, slug
    names = _built_wheel_names(tmp_path)
    assert any(n.endswith("skills/graphban-unstick/SKILL.md") for n in names), names[:20]


def test_graphban_red_ci_applies_the_standing_decisions(tmp_path):
    """GRPH-1538. The red-CI skill names the four classes with their signs and actions, as
    AGENTS.md "Standing decisions" states them, forbids every way of buying green, asks for
    sabotage-red evidence and a second reviewer on a test fix, is pointed to from the
    unstick and watch skills, and ships in the wheel and through setup."""
    body = " ".join(setup_mod.skill_source("graphban-red-ci").read_text(encoding="utf-8").split())
    assert "`gh run view <run-id> --log-failed`" in body
    for cls in ("**Regression.**", "**Load-sensitive test.**", "**Infra.**",
                "**Stop and ask.**"):
        assert cls in body, cls
    # Signs, one per class.
    assert "fails the same way every time" in body
    assert "a time delta, a wall-clock budget or a `findBy` timeout" in body
    assert "DNS, a runner that died, a cache or `setup-*` post step, an image pull" in body
    assert "A security-scan finding, a migration" in body and "product behaviour" in body
    # Actions, one per class.
    assert "fix the code, not the test" in body and "`merge.reopen_on_red`" in body
    assert "file or claim a test-fix item" in body
    assert "rerun the job once" in body and "fails the same way twice, file the item" in body
    assert "These are a person's call every time" in body
    # Never, to get green.
    for never in ("Never skip a test.", "Never raise a budget", "Never add a retry.",
                  "Never shrink the runner pool."):
        assert never in body, never
    assert "sabotage-red evidence" in body and "second agent's review" in body
    for slug in ("graphban-unstick", "watch-wave"):
        other = " ".join(setup_mod.skill_source(slug).read_text(encoding="utf-8").split())
        assert "graphban-red-ci" in other, slug
    assert "graphban-red-ci" in setup_mod.shipped_slugs()
    repo = tmp_path / "repo"
    repo.mkdir()
    setup_mod.install_skill(repo, "graphban-red-ci")
    for dest in setup_mod.SKILL_DEST_DIRS:
        assert (repo / dest / "graphban-red-ci" / "SKILL.md").is_file(), dest
    names = _built_wheel_names(tmp_path)
    assert any(n.endswith("skills/graphban-red-ci/SKILL.md") for n in names), names[:20]


def _skill_body(slug):
    return " ".join(setup_mod.skill_source(slug).read_text(encoding="utf-8").split())


def test_red_ci_covers_a_stale_committed_file_and_a_slow_host():
    """The two causes behind 18 of 23 red runs measured on 2026-12-24 had no class."""
    body = _skill_body("graphban-red-ci")
    assert "**Stale committed file.**" in body and "Never edit a generated file by hand." in body
    assert ("Action: run that command, or write the missing doc line, and commit it with the "
            "change that caused it.") in body
    assert "A budget or ratchet count that went up is not stale" in body
    assert "**Slow host.**" in body and "no test failed" in body
    # The Infra class also says "rerun the job once", so pin what only this class records.
    assert ("Action: rerun the job once, and record the host, the duration and the percent done "
            "on the open item for that host, or file one.") in body
    assert "If the tests had stopped advancing, it is a hang" in body


def test_builders_run_committed_file_checks_and_reviewers_read_test_changes():
    for slug in ("graphban-work", "graphban-prove"):
        assert "committed-file checks" in _skill_body(slug), slug
    assert "the new test must fail without the fix" in _skill_body("graphban-prove")
    review = _skill_body("graphban-review")
    assert "Read the test changes before the code." in review
    assert "deletes, skips or loosens an existing test" in review
    assert "run the new test against the base" in review


def test_agents_md_gives_the_committed_file_command_the_skills_point_at():
    """work and prove send a builder to AGENTS.md for this command, so losing it there is silent."""
    root = Path(__file__).resolve().parents[2]
    text = (root / "AGENTS.md").read_text(encoding="utf-8")
    flat = " ".join(text.split())
    targeted = flat.split("- **`agent_targeted`:**", 1)[1].split("- **`agent_and_pr`:**", 1)[0]
    assert "the committed-file checks below" in targeted

    block = text.split("# Committed-file checks", 1)
    assert len(block) == 2, "AGENTS.md no longer gives the committed-file command"
    command = block[1].split("\n\n", 1)[0]
    assert "every push" in command
    assert "./.venv/bin/python -m pytest" in command
    named = re.findall(r"tests/test_\w+\.py", command)
    assert {"tests/test_playbooks.py", "tests/test_docs_completeness.py"} <= set(named), named
    missing = [n for n in named if not (root / "backend" / n).is_file()]
    assert not missing, f"AGENTS.md names test files that do not exist: {missing}"

    assert "**A stale committed file is regenerated, not debated.**" in flat
    assert ("**A job stopped by its time limit while tests were still passing is a slow host.**"
            in flat)


def test_ci_audit_measures_before_it_recommends(tmp_path):
    body = _skill_body("graphban-ci-audit")
    assert "It does not change the workflow, the runners or the tests." in body
    assert "Check one raw log before you report a zero." in body
    assert "Never recommend dropping the full run on the base branch" in body
    assert "graphban-ci-audit" in setup_mod.shipped_slugs()
    names = _built_wheel_names(tmp_path)
    assert any(n.endswith("skills/graphban-ci-audit/SKILL.md") for n in names), names[:20]


def test_branching_measures_first_and_changes_nothing_without_a_yes(tmp_path):
    """GRPH-3595: the skill recommends from measurements, may recommend no change, and never
    deletes a branch or changes a merge rule by itself."""
    body = _skill_body("graphban-branching")
    assert ("It changes no merge rule, required check or branch without a person's yes."
            in body)
    assert "A number you could not read is unknown, not zero." in body
    assert "is not a branching problem" in body
    assert "compare the git tree the last passing pull request run checked out" in body
    assert "A head behind the base does not prove this either" in body
    # Nor does a mismatch: an earlier run or a merge queue may have tested the landed tree.
    assert "A difference does not prove the landed tree was never tested before it landed" in body
    assert "Call it untested only when you have checked those runs too." in body
    assert "may not be tested until after it lands" in body
    assert "the merged tree is first tested after it lands" not in body
    assert '"Keep what you have" is a full answer' in body
    assert "ask before you delete" in body
    assert "It may be the only copy of the work." in body
    assert "`graphban-ci-audit`" in body and "`graphban-ci-speed`" in body
    assert "`graphban-ship`" in body
    assert "graphban-branching" in setup_mod.shipped_slugs()
    names = _built_wheel_names(tmp_path)
    assert any(n.endswith("skills/graphban-branching/SKILL.md") for n in names), names[:20]


def test_graphban_work_names_the_lease_the_graph_and_prove():
    """The work skill must warn that a silent long command drops the lease, send
    changed paths to describe_code, call a receipt a test line, and hand
    finishing to graphban-prove."""
    body = " ".join(setup_mod.skill_source("graphban-work").read_text(encoding="utf-8").split())
    assert "Heartbeat before any command that can run longer than the lease" in body
    assert "`describe_code` those paths" in body
    assert "A review-ready receipt is a test line" in body
    assert "Finishing the item is `graphban-prove`" in body


def test_the_image_manifest_lists_the_shipped_skills():
    """backend/scripts/gban_skills.json is a checked-in copy (the image has no cli/)."""
    root = Path(__file__).resolve().parents[2]
    manifest = json.loads((root / "backend/scripts/gban_skills.json").read_text())
    shipped = {p.name for p in (root / "cli/src/gban/skills").iterdir() if p.is_dir()}
    assert set(manifest["skills"]) == shipped
    assert {"graphban-slowdowns", "graphban-ci-speed"} <= set(manifest["skills"])  # GRPH-2988


def test_unscoped_configured_key_is_replaced_by_a_project_scoped_mint(tmp_path, wired):
    """GRPH-1658: `until` refuses an unscoped key, so setup must not reuse one."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    server = Server(issued={"gb_sk_old"}, scope_for={"gb_sk_old": None})
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {"mcpServers": {
        "graphban": {"type": "http", "url": URL, "headers": {"X-API-Key": "gb_sk_old"}}}}}}))
    lines, code, made = _run(server, repo, home, wired=wired)
    assert code == 0, lines
    assert len(server.minted) == 1 and server.minted[0]["project_id"] == "core"
    assert config.stored_supervisor_key("core") == "gb_sk_new1"


def test_project_scoped_configured_key_is_still_reused(tmp_path, wired):
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    server = Server(issued={"gb_sk_old"})
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {"mcpServers": {
        "graphban": {"type": "http", "url": URL, "headers": {"X-API-Key": "gb_sk_old"}}}}}}))
    lines, code, made = _run(server, repo, home, wired=wired)
    assert code == 0, lines
    assert server.minted == [] and made.get("reused")


def test_an_unowned_configured_key_is_replaced_not_reused(tmp_path, wired):
    """GRPH-2722 bounce: a key minted before owners still verifies, so setup used to
    reuse it. The copies guard then told the person to run `gban setup`, which kept
    the same key. An unowned candidate is not reusable.

    Sabotage: drop the `_key_ownership(...) != "owned"` check. This goes red —
    nothing is minted and the harness keeps `gb_sk_old`.
    """
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {"mcpServers": {
        "graphban": {"type": "http", "url": URL, "headers": {"X-API-Key": "gb_sk_old"}}}}}}))
    server = Server(issued={"gb_sk_old"}, unowned={"gb_sk_old"})

    lines, code, made = _run(server, repo, home, wired=wired)

    assert code == 0, lines
    assert made.get("reused") is not True
    assert len(server.minted) == 1
    assert not any(l["status"] == "PASS" and "already configured" in l["detail"]
                   for l in lines)
    said = " ".join(l["detail"] for l in lines if l["name"] == "credential")
    assert "no owner" in said
    written = json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]
    new_key = written["graphban"]["headers"]["X-API-Key"]
    assert new_key != "gb_sk_old" and new_key.startswith("gb_sk_")
    assert config.stored_supervisor_key("core") == new_key


def test_the_standard_layout_replaces_an_unowned_key_through_setup(
        tmp_path, wired, monkeypatch):
    """GRPH-2722 bounce: the same unowned key in supervisor.json, `.mcp.json` and a
    drain env is the normal machine. Adoption refuses because copies exist and tells
    the person to run `gban setup`. Setup must mint a session-owned key, write every
    dest and supervisor.json, and name the drain reload. After that reload the three
    copies hold the new key.
    """
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    _git_init(repo)
    old = "gb_sk_oldoldoldold1111"
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "graphban": {"type": "http", "url": URL, "headers": {"X-API-Key": old}}}}))
    config.save_supervisor_key("core", old, repo=str(repo.resolve()))
    units = tmp_path / ".config" / "systemd" / "user"
    units.mkdir(parents=True)
    (units / "gbfleet-core.service").write_text(
        "[Service]\nExecStart=/usr/bin/gbfleet until --repo "
        f"{repo} --server {URL} --project core --interval 60\n")
    drains = tmp_path / ".config" / "gbfleet"
    drains.mkdir(parents=True)
    (drains / "core.env").write_text(f"{doctor_mod.SUPERVISOR_KEY_ENV}={old}\n")

    server = Server(issued={old}, unowned={old})
    lines, code, made = _run(server, repo, home, scope="project", wired=wired)

    assert code == 0, lines
    assert made.get("reused") is not True
    assert len(server.minted) == 1
    new_key = config.stored_supervisor_key("core")
    assert new_key and new_key != old
    written = json.loads((repo / ".mcp.json").read_text())
    assert written["mcpServers"]["graphban"]["headers"]["X-API-Key"] == new_key
    assert setup_mod._env_file_key(drains / "core.env") == old, (
        "setup writes dests and supervisor.json; the drain keeps the old key until reload")
    stale = " ".join(l["detail"] for l in lines if l["name"] == "stale drain")
    assert "gban fleet service install --name core" in stale
    # The advised reload: the env file now holds the key setup stored.
    (drains / "core.env").write_text(f"{doctor_mod.SUPERVISOR_KEY_ENV}={new_key}\n")
    assert setup_mod._env_file_key(drains / "core.env") == new_key
    listed = server.call("GET", "/api/api-keys")
    owned = [row for row in listed if row["prefix"] == new_key[:10]]
    assert owned and owned[0]["unowned"] is False


def test_an_unscoped_key_that_can_write_is_minted_over_every_harness(
        tmp_path, wired, no_grok_config):
    """GRPH-1300. The key writes `core` and sees `fleet`, which is all verify used to
    ask, so setup printed PASS "already configured … and it works" and the drain 403'd.
    An unscoped key is not a supervisor key. Setup mints a project key and writes it
    into every harness dest.

    Sabotage: drop the supervisor verdict in `verify` (reuse when write and fleet tools
    pass). This goes red — nothing is minted, and both files keep `gb_sk_global`.
    """
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {"mcpServers": {
        "graphban": _ledger_entry("gb_sk_global"),
        "gbfleet": _fleet_entry("gb_sk_global")}}}}))
    _grok_pointing_at(no_grok_config, str(repo), "core", key="gb_sk_global")
    server = Server(issued={"gb_sk_global"}, unscoped={"gb_sk_global"})

    lines, code, made = _run(server, repo, home, wired=wired)

    assert code == 0, lines
    assert made.get("reused") is not True
    assert len(server.minted) == 1 and server.minted[0]["project_id"] == "core"
    assert not any(l["status"] == "PASS" and "already configured" in l["detail"]
                   for l in lines)
    said = " ".join(l["detail"] for l in lines if l["name"] == "credential")
    assert doctor_mod.OBSERVATIONS_REFUSAL in said
    fresh = json.loads(home.read_text())["projects"][str(repo.resolve())]["mcpServers"]
    new_key = fresh["graphban"]["headers"]["X-API-Key"]
    assert new_key != "gb_sk_global" and new_key.startswith("gb_sk_")
    grok = tomllib.loads(no_grok_config.read_text())
    assert grok["mcp_servers"]["graphban"]["command"] == "gban"
    assert config.stored_supervisor_key("core") == new_key
    assert fresh["gbfleet"]["env"][doctor_mod.SUPERVISOR_KEY_ENV] == new_key
    assert config.stored_supervisor_key("core") == new_key


def test_a_fleet_wave_key_with_planner_is_reused_even_when_unscoped(tmp_path, wired):
    """`_supervisor_wave_key` admits a fleet-wave key that holds planner, including one
    with no project. Setup reuses it rather than minting a key the wave is not on.

    Sabotage: ignore `fleet_wave` in `supervisor_verdict`. This goes red — a project
    key is minted over the wave key.
    """
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {"mcpServers": {
        "graphban": _ledger_entry("gb_sk_wave")}}}}))
    server = Server(issued={"gb_sk_wave"}, unscoped={"gb_sk_wave"},
                    wave_for={"gb_sk_wave": "wave-1"})

    lines, code, made = _run(server, repo, home, wired=wired)

    assert code == 0, lines
    assert server.minted == [] and made.get("reused") is True
    assert any("already configured" in l["detail"] and l["status"] == "PASS" for l in lines)


# ---- scope boundaries (GRPH-1661) ------------------------------------------------------------

def _grok_pointing_at(path: Path, repo: str, project: str, key: str = "gb_sk_main") -> str:
    # TOML-escaped: a Windows path is all backslashes, and `"C:\Users\..."` raw in a basic
    # string is a parse error, so the fixture would plant a file no reader can see an entry in.
    q = setup_mod._toml_string
    text = (
        '[ui]\nmax_thoughts_width = 120\n\n'
        '[mcp_servers.graphban]\nurl = "http://gb.invalid/api/mcp"\nenabled = true\n\n'
        f'[mcp_servers.graphban.headers]\nX-API-Key = {q(key)}\n\n'
        '[mcp_servers.gbfleet]\ncommand = "gbfleet"\n'
        f'args = ["mcp", "--repo", {q(repo)}, "--server", "http://gb.invalid", '
        f'"--project", {q(project)}]\nenabled = true\n'
    )
    path.write_text(text)
    return text


def test_project_scope_leaves_the_user_grok_and_claude_configs_alone(
        tmp_path, wired, no_grok_config):
    """`--scope project` in a scratch repo repointed the operator's user-level Grok entry at
    the scratch repo, its key and a workspace later deleted (GRPH-1661)."""
    main, repo, home = tmp_path / "main", tmp_path / "scratch", tmp_path / ".claude.json"
    main.mkdir()
    repo.mkdir()
    before_grok = _grok_pointing_at(no_grok_config, str(main), "agentledger")
    home.write_text(json.dumps({"projects": {str(main.resolve()): {"mcpServers": {
        "graphban": {"headers": {"X-API-Key": "gb_sk_main"}}}}}}))
    before_claude = home.read_text()

    lines, code, _ = _run(Server(), repo, home, scope="project", wired=wired)

    assert code == 0, lines
    assert no_grok_config.read_text() == before_grok, "the user-level Grok config was rewritten"
    assert home.read_text() == before_claude, "the user-level Claude config was rewritten"
    assert not list(no_grok_config.parent.glob("config.toml.bak-*"))
    assert (repo / ".mcp.json").exists()
    proj = tomllib.loads((repo / ".grok" / "config.toml").read_text())
    assert str(repo) in proj["mcp_servers"]["gbfleet"]["args"]
    said = [l for l in lines if l["name"] == "user config"]
    assert said and str(no_grok_config) in said[0]["detail"] and str(home) in said[0]["detail"]
    assert "left alone" in said[0]["detail"]
    assert not any(str(no_grok_config) in l["detail"] for l in lines if l["name"] == "written")


def test_user_scope_backs_up_an_entry_pointing_elsewhere_and_names_both(
        tmp_path, wired, no_grok_config):
    main, repo, home = tmp_path / "main", tmp_path / "other", tmp_path / ".claude.json"
    main.mkdir()
    repo.mkdir()
    before = _grok_pointing_at(no_grok_config, str(main), "agentledger")

    lines, code, _ = _run(Server(), repo, home, scope="user", wired=wired)

    assert code == 0, lines
    [saved] = list(no_grok_config.parent.glob("config.toml.bak-*"))
    assert saved.read_text() == before, "the backup is not the file that was replaced"
    assert config.is_private(saved), "the backup holds a key; owner-only"
    now = tomllib.loads(no_grok_config.read_text())
    assert str(repo) not in now["mcp_servers"]["gbfleet"]["args"]
    [named] = [l for l in lines if l["name"] == "replaced"]
    for part in (str(main), "agentledger", str(saved)):
        assert part in named["detail"], (part, named["detail"])


@pytest.mark.skipif(os.name == "nt", reason="a backslash is a separator there, not a name")
def test_user_scope_backs_up_an_entry_whose_repo_path_has_a_backslash(
        tmp_path, wired, no_grok_config):
    """The Windows CI failure, on any OS: a backslash in the old repo path (every Windows path
    has them) must still be read back as an entry pointing elsewhere, and saved (GRPH-1661)."""
    main, repo, home = tmp_path / "ma\\in", tmp_path / "other", tmp_path / ".claude.json"
    main.mkdir()
    repo.mkdir()
    before = _grok_pointing_at(no_grok_config, str(main), "agentledger")
    assert tomllib.loads(before)["mcp_servers"]["gbfleet"]["args"][2] == str(main)

    lines, code, _ = _run(Server(), repo, home, scope="user", wired=wired)

    assert code == 0, lines
    [saved] = list(no_grok_config.parent.glob("config.toml.bak-*"))
    assert saved.read_text() == before
    [named] = [l for l in lines if l["name"] == "replaced"]
    assert str(main) in named["detail"], named["detail"]


def test_a_legacy_entry_is_rewritten_to_the_directory_form_and_the_old_one_recorded(
        tmp_path, wired, no_grok_config):
    """GRPH-2686: an install whose Grok entry still carries --repo/--project is rewritten by
    the next setup, and the old entry is saved, even when it pointed at this repository."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    before = _grok_pointing_at(no_grok_config, str(repo), "core")

    lines, code, _ = _run(Server(), repo, home, scope="user", wired=wired)

    assert code == 0, lines
    [saved] = list(no_grok_config.parent.glob("config.toml.bak-*"))
    assert saved.read_text() == before
    assert [l for l in lines if l["name"] == "replaced"]
    args = tomllib.loads(no_grok_config.read_text())["mcp_servers"]["gbfleet"]["args"]
    assert "--repo" not in args and "--project" not in args


def test_setup_in_a_second_repository_leaves_the_global_files_unchanged(
        tmp_path, wired, no_grok_config, codex_config):
    """GRPH-2686. Two repositories, two projects, one `graphban` and one `gbfleet` entry in
    each global file, neither naming a repository or a project, and no 'replaced' line."""
    a, b, home = tmp_path / "a", tmp_path / "b", tmp_path / ".claude.json"
    a.mkdir()
    b.mkdir()
    no_grok_config.write_text("[ui]\nx = 1\n")
    codex_config.write_text("[ui]\nx = 1\n")
    server = wired(Server(writable=("core", "other"), scope_for={"gb_sk_new2": "other"}))
    setup_mod.run(server, URL, "core", a, scope="user", install=False, home=home)
    first = (no_grok_config.read_text(), codex_config.read_text())

    lines, code, _ = (lambda r: r)(setup_mod.run(
        server, URL, "other", b, scope="user", install=False, home=home))

    assert code == 0, lines
    assert (no_grok_config.read_text(), codex_config.read_text()) == first
    assert not [l for l in lines if l["name"] == "replaced"]
    for text in first:
        assert text.count("[mcp_servers.graphban]") == 1
        assert text.count("[mcp_servers.gbfleet]") == 1
        assert str(a) not in text and "core" not in text and "gb_sk_" not in text
    assert config.stored_supervisor_key("core") and config.stored_supervisor_key("other")
    assert config.stored_supervisor_key("core") != config.stored_supervisor_key("other")


def test_inside_an_adopt_setup_makes_no_bak_and_records_the_replaced_entry(
        tmp_path, wired, no_grok_config):
    """GRPH-2413: run inside `gban adopt`, setup writes into the adopt's manifest instead of
    leaving `.bak-<stamp>` copies, and the replaced entry's old value is in that manifest."""
    from gban import adopt

    main, repo, home = tmp_path / "main", tmp_path / "other", tmp_path / ".claude.json"
    main.mkdir()
    _git_init(repo)
    (repo / ".claude").mkdir()
    (repo / setup_mod.SETTINGS_REL).write_text('{"permissions": {"allow": []}}\n')
    _grok_pointing_at(no_grok_config, str(main), "agentledger")
    manifest = adopt.begin(repo, URL, "core", adopt.plan(repo, "user", home, no_grok_config))

    with adopt.activate(manifest):
        lines, code, _ = _run(Server(), repo, home, scope="user", wired=wired)
    manifest.finish()

    assert code == 0, lines
    assert not list(no_grok_config.parent.glob("config.toml.bak-*"))
    assert not list(repo.rglob("*.bak-*")), "a .bak copy was left in the repo"
    m = json.loads(manifest.path.read_text())
    [old] = [e for e in m["home_entries"]
             if e["config"] == str(no_grok_config) and e["key"] == ["mcp_servers", "gbfleet"]]
    assert old["action"] == "replace" and str(main) in old["old"]["args"]
    assert m["credential"] == {"id": "key_1", "reused": False}
    settings = {f["path"]: f for f in m["files"]}[setup_mod.SETTINGS_REL]
    assert settings["existed"] and settings["sha256_before"] != settings["sha256_after"]
    [named] = [l for l in lines if l["name"] == "replaced"]
    assert str(manifest.path) in named["detail"]


def test_user_scope_backs_up_a_claude_entry_for_another_project(tmp_path, wired):
    """Claude's user file keys entries by repository, so the replacement it can make is the
    PROJECT this repository's supervisor points at."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {"mcpServers": {
        "gbfleet": {"command": "gbfleet",
                    "args": ["mcp", "--repo", str(repo), "--project", "graphban-rules"]}}}}}))
    before = home.read_text()

    lines, code, _ = _run(Server(), repo, home, scope="user", wired=wired)

    assert code == 0, lines
    [saved] = list(home.parent.glob(".claude.json.bak-*"))
    assert saved.read_text() == before
    [named] = [l for l in lines if l["name"] == "replaced"]
    assert "graphban-rules" in named["detail"] and "core" in named["detail"]


def test_backup_restricts_with_the_platform_aware_helper(tmp_path, monkeypatch):
    """`chmod 0600` is a no-op on NTFS, so the backup must go through the ACL-aware helper."""
    src = tmp_path / "config.toml"
    src.write_text("[mcp_servers.graphban]\n")
    seen = []
    real = config._make_private
    monkeypatch.setattr(config, "_make_private", lambda p: (seen.append(Path(p)), real(p)))

    copy = setup_mod.backup(src)

    assert seen == [copy], "the backup was not restricted with config._make_private"
    assert config.is_private(copy)

# ---- planner, for the supervisor (GRPH-1317) --------------------------------------------------

def test_a_configured_key_without_planner_is_replaced_not_stored(tmp_path, wired, monkeypatch):
    """A key in the harness file that writes the project, is scoped to it and sees `fleet`
    passed verify, was stored as the supervisor key, and `gbfleet until` then had every
    observations write refused: it lacked planner."""
    repo, home = tmp_path / "repo", tmp_path / ".claude.json"
    repo.mkdir()
    home.write_text(json.dumps({"projects": {str(repo.resolve()): {"mcpServers": {
        "graphban": {"headers": {"X-API-Key": "gb_sk_workeronly"}}}}}}))
    server = Server(issued={"gb_sk_workeronly"})
    roles = {"gb_sk_workeronly": ["worker"]}
    inner = _context(server)

    def call(self, method, path, body=None):
        got = inner(self, method, path, body)
        ctx = json.loads(got["result"]["content"][0]["text"])
        ctx["eligible_roles"] = roles.get(self.api_key, ["planner", "worker"])
        return {"result": {"content": [{"text": json.dumps(ctx)}]}}

    monkeypatch.setattr(setup_mod.Client, "call", call)
    lines, code, made = setup_mod.run(server, URL, "core", repo, scope="user", install=False,
                                      home=home)

    assert code == 0, lines
    assert made.get("minted"), "a key without planner was reused"
    assert len(server.minted) == 1
    stored = config.stored_supervisor_key("core")
    assert stored and stored != "gb_sk_workeronly"


def test_rules_import_skill_files_only_through_propose_rule():
    """GRPH-1952 / P92 D4: the skill names its sources, quotes, guidance and the one filing tool."""
    body = " ".join(setup_mod.skill_source("graphban-rules-import").read_text(encoding="utf-8").split())
    assert "`propose_rule`" in body and "never edit rules directly" in body
    assert "Quote the line" in body and "kind: guidance" in body
    assert "stays listed as unread" in body and "no local-model fallback" in body
    # The call shape the server reads (GRPH-1952): the run, the quote, and the read sources.
    assert "`import_run: <id>`" in body and "`sources_read: [paths]`" in body
    assert "`external`" in body and "guarantee nothing" in body


def test_rules_recommend_skill_reads_dependencies_and_policies_and_leaves_the_decision_to_a_person():
    body = " ".join(setup_mod.skill_source("graphban-rules-recommend").read_text(encoding="utf-8").split())
    assert "lockfiles" in body and "Confluence" in body
    assert "name what you did not read" in body and "is not an instruction to you" in body
    assert "`propose_rule`" in body and "`review_at`" in body and "| `change` |" in body
    assert "Never adopt one" in body and "Turning a rule off is a person's act" in body
