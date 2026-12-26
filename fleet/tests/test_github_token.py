"""GitHub installation tokens on the drain host (GRPH-2632, P134 "Tokens for drain hosts").

The host asks the box, caches the grant, overlays `GH_TOKEN` on every `gh` call and
rewrites a matching github.com remote for pushes. A box with no App, or a repository
the App cannot reach, falls back to the person's login and the start line says why.

Sabotage, each run against this file:
- Drop `github_token.bind` from `until.run`: the wiring test fails.
- Drop `github_token.start_line` from `until.run`: the start-line wiring test fails.
- Drop `env=github_token.env()` from `propose._gh`: the overlay CALL test sees no GH_TOKEN.
- Drop `github_token.overlay_env` from `worktree.git_env`: the push rewrite test fails.
- Make `start_line` say the person's login when a grant is in use: the App identity test fails.
"""
from __future__ import annotations

import inspect
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gbfleet import github_token, propose, worktree as wt_mod
from gbfleet.client import ObservationRefused

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
TOKEN = "ghs_installation_token_for_test"
EXPIRES = NOW + timedelta(hours=1)


class FakeBox:
    """A drain credential's ask, answered locally and recorded."""

    def __init__(self, *, refuse: ObservationRefused | None = None, reply: dict | None = None):
        self.asks: list[dict] = []
        self.refuse = refuse
        self.reply = reply if reply is not None else {
            "token": TOKEN,
            "expires_at": EXPIRES.isoformat().replace("+00:00", "Z"),
            "repository": "acme/widgets",
            "kind": "app",
            "identity": "graphban-drains[bot]",
        }

    def post_github_token(self, **kw):
        self.asks.append(kw)
        if self.refuse is not None:
            raise self.refuse
        return dict(self.reply)


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    github_token.reset()
    monkeypatch.setattr(github_token, "wall_now", lambda: NOW)
    yield
    github_token.reset()


def _bind(client, **kw):
    github_token.bind(
        client, agent_id=kw.get("agent_id", "GRPH-A1"),
        drain=kw.get("drain", "main"), scope=kw.get("scope", ""),
        host=kw.get("host", "box-a"), host_id=kw.get("host_id"),
    )


# ---- grant, cache, refresh -----------------------------------------------------------------


def test_a_bound_host_asks_once_and_overlays_gh_token():
    box = FakeBox()
    _bind(box)
    env = github_token.env()
    assert env is not None and env["GH_TOKEN"] == TOKEN
    assert github_token.identity() == "graphban-drains[bot]"
    assert github_token.kind() == "app"
    github_token.env()
    assert len(box.asks) == 1, "a live grant is reused, not re-asked on every call"
    assert box.asks[0]["drain"] == "main" and box.asks[0]["host"] == "box-a"


def test_a_grant_inside_the_refresh_margin_is_asked_again():
    box = FakeBox()
    _bind(box)
    assert github_token.current() is not None
    later = EXPIRES - timedelta(minutes=4)
    github_token._token.current(later)
    assert len(box.asks) == 2, "a grant inside the five-minute margin must be refreshed"


def test_no_app_falls_back_and_the_start_line_says_so():
    box = FakeBox(refuse=ObservationRefused(
        "refused", status=422,
        body=json.dumps({"detail": "no GitHub App is connected to this box — connect one in Settings → GitHub"})))
    _bind(box)
    assert github_token.env() is None
    assert github_token.kind() == "person"
    line = github_token.start_line()
    assert "person's gh login" in line
    assert "no GitHub App is connected" in line


def test_an_unasked_fallback_is_not_a_box_that_said_no():
    github_token.reset()
    line = github_token.start_line()
    assert "person's gh login" in line
    assert "no box connection" in line
    assert github_token._token.asked is False


def test_the_app_start_line_names_the_app_identity():
    _bind(FakeBox())
    line = github_token.start_line()
    assert "graphban-drains[bot]" in line
    assert "App installation token" in line
    assert "acme/widgets" in line


def test_a_client_that_cannot_ask_falls_back_without_raising():
    class Mute:
        pass

    _bind(Mute())
    assert github_token.env() is None
    assert "cannot ask" in github_token.start_line()


# ---- CALL: propose._gh and worktree.git_env ------------------------------------------------


def test_propose_gh_overlays_the_app_token(monkeypatch, tmp_path: Path):
    """CALL. Dropping `env=github_token.env()` from `_gh` leaves the person's login."""
    _bind(FakeBox())
    seen: dict = {}

    def fake_run(argv, **kw):
        seen["argv"] = list(argv)
        seen["env"] = kw.get("env")
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    monkeypatch.setattr(propose.subprocess, "run", fake_run)
    propose._gh(tmp_path, "pr", "list")
    assert seen["argv"][:2] == ["gh", "pr"]
    assert seen["env"] is not None and seen["env"]["GH_TOKEN"] == TOKEN


def test_git_env_rewrites_the_matching_github_remote(monkeypatch, tmp_path: Path):
    """CALL. A token for acme/widgets rewrites that remote over https; another repo is left."""
    _bind(FakeBox())
    monkeypatch.setattr(github_token._token, "_remote_url",
                        lambda cwd: "git@github.com:acme/widgets.git")
    env = wt_mod.git_env(tmp_path)
    assert env is not None
    count = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    keys = [env.get(f"GIT_CONFIG_KEY_{i}") for i in range(count)]
    values = [env.get(f"GIT_CONFIG_VALUE_{i}") for i in range(count)]
    assert any(k and k.startswith("url.https://x-access-token:") and k.endswith(".insteadOf")
               for k in keys)
    assert "git@github.com:acme/widgets.git" in values
    assert TOKEN in "".join(k or "" for k in keys)


def test_git_env_does_not_rewrite_a_different_repository(monkeypatch, tmp_path: Path):
    _bind(FakeBox())
    monkeypatch.setattr(github_token._token, "_remote_url",
                        lambda cwd: "git@github.com:acme/other.git")
    env = wt_mod.git_env(tmp_path)
    blob = json.dumps(env or {})
    assert TOKEN not in blob


# ---- wiring --------------------------------------------------------------------------------


def _code(fn) -> str:
    return "\n".join(ln for ln in inspect.getsource(fn).splitlines()
                     if not ln.strip().startswith("#"))


def test_until_run_binds_the_token_and_prints_the_start_line():
    from gbfleet import until as until_mod

    src = _code(until_mod.run)
    assert "github_token.bind(" in src
    assert "github_token.start_line(" in src
    bind_at = src.index("github_token.bind(")
    push_at = src.index("push_preflight(")
    assert bind_at < push_at, "the token must be bound before the push probe"


def test_propose_gh_source_overlays_the_token():
    src = _code(propose._gh)
    assert "github_token.env()" in src


def test_git_env_source_overlays_the_token():
    src = _code(wt_mod.git_env)
    assert "github_token.overlay_env(" in src


# ---- clause 5: Graphban's record is the agents, not the App --------------------------------

APP_BOT = "graphban-drains[bot]"
BUILDER = "GRPH-A-BUILD"
REVIEWER = "GRPH-A-REVIEW"
MERGER = "GRPH-A-MERGE"


class _AttributionLedger:
    """Graphban's record of who built, reviewed and merged. Claim stamps `built_by`,
    sign-off stamps `reviewed_by`, and the merger's receipt is the merge record.
    A write that copies GitHub's App author into those fields is applied, so the
    assertion below can see it."""

    def __init__(self, item: dict):
        self.items = {item["id"]: item}
        self.calls: list[tuple[str, dict]] = []
        self.release = {"ref": None, "source": "unmeasured"}

    def call(self, tool, **kw):
        self.calls.append((tool, kw))
        if tool == "claim_next":
            item = next(iter(self.items.values()))
            item["claimed_by"] = kw.get("agent_id")
            item["built_by"] = kw.get("agent_id")
            item["status"] = "in_progress"
            return {"claimed": True, "item": dict(item)}
        if tool == "sign_off":
            item = self.items[kw["id"]]
            item["reviewed_by"] = kw.get("agent_id")
            item["status"] = "done"
            item.setdefault("evidence", []).append({
                "kind": "attestation", "adapter": "fleet.sign_off",
                "commit": kw.get("commit") or "",
                "predicates": [{"name": "independent_review", "passed": True}],
            })
            return {"id": kw["id"], "status": "done", "reviewed_by": item["reviewed_by"]}
        if tool == "get_item_details":
            return dict(self.items[kw["id"]])
        if tool == "search_items":
            status = kw.get("status")
            return {"results": [dict(r) for r in self.items.values()
                                if r["status"] == (status or r["status"])]}
        if tool == "update_item":
            item = self.items[kw["id"]]
            if kw.get("status"):
                item["status"] = kw["status"]
            for field in ("built_by", "reviewed_by", "merged_by"):
                if field in kw:
                    item[field] = kw[field]
            item.setdefault("evidence", []).extend(kw.get("evidence") or [])
            return {"id": kw["id"]}
        if tool == "fleet_status":
            return {"agents": [], "release_ref": self.release}
        if tool == "get_context":
            return {"gitops": {"merge_method": {"value": None, "source": "unmeasured"}}}
        raise AssertionError(f"unexpected call {tool}")


class _AppAuthorForge:
    """`gh` whose PR names the App as author and merger, the way GitHub does when
    the drain acts with an installation token."""

    def __init__(self, head: str, merge_oid: str):
        self.pr = {
            "number": 9, "url": "https://github.com/acme/widgets/pull/9",
            "state": "OPEN", "isDraft": True, "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN", "headRefOid": head, "headRefName": "gb/w-1",
            "baseRefName": "main", "isCrossRepository": False, "mergeCommit": None,
            "author": {"login": APP_BOT}, "mergedBy": {"login": APP_BOT},
        }
        self.merge_oid = merge_oid
        self.calls: list[list[str]] = []
        self.envs: list[dict | None] = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        self.envs.append(kw.get("env"))
        verb = " ".join(argv[1:3])
        if verb == "pr view":
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.pr), "")
        if verb == "pr list" or (argv[1:2] == ["api"] and "pulls?state=" in " ".join(argv)):
            # GRPH-2828: the open listing is a REST GET.
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        if verb == "pr ready":
            self.pr["isDraft"] = False
            return subprocess.CompletedProcess(argv, 0, "", "")
        if verb == "pr merge":
            self.pr["state"] = "MERGED"
            self.pr["isDraft"] = False
            self.pr["mergeCommit"] = {"oid": self.merge_oid}
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected gh call: {argv}")


def test_with_the_app_in_use_built_reviewed_and_merged_by_still_name_the_agents(
        monkeypatch):
    """Acceptance clause 5. The App is the GitHub author; Graphban's built-by,
    reviewed-by and merged-by still name the agents.

    Sabotage: have `Merger._record` copy the PR's GitHub author into `built_by`
    on the merge `update_item`. This test fails.
    """
    from gbfleet import propose as propose_mod
    from gbfleet.supervisor import Merger, Wave
    from tests.test_propose import MERGE_OID, REVIEWED, _att

    _bind(FakeBox())
    assert github_token.env()["GH_TOKEN"] == TOKEN
    assert github_token.identity() == APP_BOT

    item_id = "GRPH-2632-ATTR"
    ledger = _AttributionLedger({
        "id": item_id, "status": "next", "branch": "gb/w-1", "pr": None,
        "built_by": None, "reviewed_by": None, "merged_by": None,
        "evidence": [],
    })

    claimed = ledger.call("claim_next", agent_id=BUILDER)
    assert claimed["item"]["built_by"] == BUILDER
    ledger.call("update_item", id=item_id, status="review", evidence=[
        _att("github-actions", REVIEWED, ("suite_green", True)),
    ])
    signed = ledger.call("sign_off", id=item_id, agent_id=REVIEWER, commit=REVIEWED)
    assert signed["reviewed_by"] == REVIEWER
    assert ledger.items[item_id]["status"] == "done"

    forge = _AppAuthorForge(REVIEWED, MERGE_OID)
    real_run = subprocess.run

    def run(argv, **kw):
        return forge(argv, **kw) if argv and argv[0] == "gh" else real_run(argv, **kw)

    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod.subprocess, "run", run)

    merger = Merger(Path("/tmp/does-not-matter"), ledger, enabled=True, base="main",
                    agent_id=MERGER)
    wave = Wave()
    landed = merger.tick(wave)
    assert landed is True, wave.failures
    assert forge.calls, "the merge path made no gh call"
    assert all(env is not None and env.get("GH_TOKEN") == TOKEN for env in forge.envs), (
        "every gh call on the merge path must carry the App token")
    assert forge.pr["author"]["login"] == APP_BOT
    assert forge.pr["mergedBy"]["login"] == APP_BOT

    row = ledger.call("get_item_details", id=item_id)
    receipts = [e for e in row.get("evidence") or []
                if str(e.get("detail") or "").startswith("merged by gbfleet")]
    assert receipts, "the merge was not recorded on the item"
    merged_by = row.get("merged_by") or merger.agent_id
    assert row["built_by"] == BUILDER
    assert row["reviewed_by"] == REVIEWER
    assert merged_by == MERGER
    named = " ".join([
        str(row.get("built_by") or ""),
        str(row.get("reviewed_by") or ""),
        str(merged_by),
        receipts[0]["detail"],
        json.dumps([kw for tool, kw in ledger.calls if tool == "update_item"]),
    ])
    assert APP_BOT not in named
    assert BUILDER in named and REVIEWER in named and MERGER in named


# ---- no `gh` call on a person's login (GRPH-2857, GRPH-P136 "GitHub") ----------------------
#
# Acceptance: "A drain on a box that holds the App, or that can pull a token, does not call
# `gh` with a person's login." The box half — it answers a token in both cases — is
# backend/tests/test_drain_tokens.py. This is the host half: once the box has answered a
# token, EVERY `gh` process the supervisor spawns carries it as `GH_TOKEN`, which outranks
# the login stored on the host. One call site without the overlay is one call on a person's
# login, so the claim is checked over every call site and not over the one helper.
#
# Sabotage: drop `env=github_token.env()` from any one `gh` spawn in src/gbfleet (measured
# on `teardown.gh_open_prs`): the scan names the file and line, and the CALL test fails.

import ast  # noqa: E402

SRC = Path(github_token.__file__).resolve().parent
_SPAWNS = {"subprocess.run", "subprocess.Popen", "subprocess.check_output",
           "subprocess.check_call", "subprocess.call", "_RUN"}
#: `gh` argv that is not a drain's call, by file and exact argv. `gbfleet doctor` is a
#: person's preflight: it binds no drain token, and its question IS whether the host's own
#: gh is logged in; `gh --version` sends no credential at all.
_NOT_A_DRAIN = {
    ("doctor.py", ("gh", "auth", "status")),
    ("doctor.py", ("gh", "--version")),
}
#: `gh` argv built without a spawn, and what runs it. Each runner is checked below.
_BUILT_ELSEWHERE = {("github_budget.py", "_argv")}


def _is_gh_list(node) -> bool:
    return (isinstance(node, ast.List) and node.elts
            and isinstance(node.elts[0], ast.Constant) and node.elts[0].value == "gh")


def _gh_call_sites():
    """`(file, line, argv, has_overlay)` for every `gh` argv literal in the supervisor that
    a process is spawned from, and `(file, line, function)` for every one that is not."""
    spawned, loose = [], []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        owned: set[int] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            callee = ast.unparse(node.func)
            if callee == "subprocess.CompletedProcess":
                # A result this module made up to answer a caller; no process ran.
                owned.update(id(arg) for arg in node.args)
                continue
            if callee not in _SPAWNS or not node.args or not _is_gh_list(node.args[0]):
                continue
            owned.add(id(node.args[0]))
            argv = tuple(e.value for e in node.args[0].elts
                         if isinstance(e, ast.Constant) and isinstance(e.value, str))
            overlay = any(kw.arg == "env" and ast.unparse(kw.value) == "github_token.env()"
                          for kw in node.keywords)
            spawned.append((path.name, node.lineno, argv, overlay))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if _is_gh_list(node) and id(node) not in owned:
                    loose.append((path.name, node.lineno, fn.name))
    return spawned, loose


def test_every_gh_process_a_drain_spawns_carries_the_boxs_token_not_a_persons_login():
    """Clause 1, host half, over every call site. `env=github_token.env()` is the App or
    pulled token as `GH_TOKEN` whenever the box answered one."""
    spawned, loose = _gh_call_sites()
    drain_calls = [s for s in spawned if (s[0], s[2]) not in _NOT_A_DRAIN]
    assert len(drain_calls) >= 6, f"the scan lost the supervisor's gh calls: {spawned}"
    bare = [f"{name}:{line} {' '.join(argv)}" for name, line, argv, overlay in drain_calls
            if not overlay]
    assert bare == [], f"`gh` spawned on the host's own login: {bare}"
    # An exemption that no longer matches a call is a stale excuse, not a licence.
    assert {(s[0], s[2]) for s in spawned} >= _NOT_A_DRAIN
    # A `gh` argv built away from its spawn has to be one this test knows the runner of.
    unknown = sorted({(name, fn) for name, _line, fn in loose} - _BUILT_ELSEWHERE)
    assert unknown == [], f"a gh argv this test cannot follow to its spawn: {unknown}"


def test_the_gh_argv_built_in_github_budget_is_only_run_with_the_token():
    """`github_budget._argv` is run by whichever runner `listing` is handed. There are two:
    `propose`'s goes through `_gh`, and `until_notices`'s spawns with the overlay itself."""
    from gbfleet import github_budget, until_notices

    callers = []
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "github_budget.listing(" in text:
            callers.append(path.name)
    assert callers == ["propose.py", "until_notices.py"], callers
    assert "run(_argv(" in _code(github_budget._fetch)
    listing = next(fn for fn in ast.walk(ast.parse((SRC / "propose.py").read_text("utf-8")))
                   if isinstance(fn, ast.FunctionDef)
                   and "github_budget.listing(" in ast.unparse(fn))
    assert "return _gh(repo, *argv[1:], timeout=timeout)" in ast.unparse(listing)
    notices = ast.parse((SRC / "until_notices.py").read_text("utf-8"))
    runner = next(fn for fn in ast.walk(notices)
                  if isinstance(fn, ast.FunctionDef) and fn.name == "_run"
                  and "subprocess.run(" in ast.unparse(fn))
    assert "env=github_token.env()" in ast.unparse(runner)
    assert until_notices is not None


PULLED = {
    "token": "ghs_token_the_org_minted",
    "expires_at": EXPIRES.isoformat().replace("+00:00", "Z"),
    "repository": "acme/widgets",
    "kind": "app",
    "holder": "org",
    "identity": "the GitHub App installation on acme (held by the org)",
}


@pytest.mark.parametrize("reply,token", [
    (None, TOKEN),                              # this box holds the App and minted
    (PULLED, PULLED["token"]),                  # the org holds it and this box pulled
])
def test_with_a_minted_or_a_pulled_token_no_gh_call_runs_on_the_persons_login(
        monkeypatch, tmp_path: Path, reply, token):
    """CALL. Both answers the box gives put the same overlay on the process: the drain's
    PR calls and the teardown's listing run as the installation, never as the host's login."""
    from gbfleet import teardown

    _bind(FakeBox(reply=reply))
    spawned: list[dict] = []

    def fake_run(argv, **kw):
        if list(argv)[:1] == ["gh"]:
            spawned.append({"argv": list(argv), "env": kw.get("env")})
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(teardown.shutil, "which", lambda name: f"/usr/bin/{name}")
    propose._gh(tmp_path, "pr", "create", "--draft")
    propose._gh(tmp_path, "pr", "merge", "7")
    teardown.gh_open_prs(tmp_path)
    assert len(spawned) >= 3
    for call in spawned:
        assert call["env"] is not None, f"{call['argv']} ran on the host's own gh login"
        assert call["env"]["GH_TOKEN"] == token
    assert github_token.kind() == "app"
    assert "the person's gh login" not in github_token.start_line()


# ---- GRPH-2874: a named holder that gives no token is not replaced by the person's login ----


def _holder_refusal(holder, detail="no token from the holder (the org) for acme/widgets: "
                                   "org_secret_missing"):
    return ObservationRefused("refused", status=422,
                              body=json.dumps({"detail": detail, "holder": holder}))


def _no_gh(monkeypatch) -> list[list[str]]:
    spawned: list[list[str]] = []

    def fake_run(argv, **kw):
        if list(argv)[:1] == ["gh"]:
            spawned.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return spawned


@pytest.mark.parametrize("holder,words", [
    ("org", "the org"),                         # the org holds the key and gave no token
    ("box", "the box"),                         # this box holds the App; GitHub said no
    ("deployment dep-7", "deployment dep-7"),   # another deployment holds it
])
def test_a_holder_that_gives_no_token_runs_no_gh_on_the_persons_login(
        monkeypatch, tmp_path: Path, holder, words):
    """Acceptance: gbfleet uses the holder and does not fall back to a person's forge login.
    Every `gh` the drain would run answers the holder's refusal; no process is spawned."""
    from gbfleet import github_budget, github_rate, teardown

    _bind(FakeBox(refuse=_holder_refusal(holder)))
    spawned = _no_gh(monkeypatch)
    monkeypatch.setattr(teardown.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(wt_mod, "remote_for", lambda repo: "git@github.com:acme/widgets.git")

    done = propose._gh(tmp_path, "pr", "create", "--draft")
    assert done.returncode == 1
    assert done.stderr.startswith(github_token.HOLDER_REFUSED)
    assert f"holder ({words})" in done.stderr
    assert "org_secret_missing" in done.stderr
    assert propose._gh(tmp_path, "pr", "merge", "7").returncode == 1
    assert github_token.HOLDER_REFUSED in teardown.gh_open_prs(tmp_path)
    assert wt_mod.gh_can_read_prs(tmp_path) is False
    assert wt_mod.gh_logged_in(tmp_path) is None   # unread, not "run gh auth login"
    assert github_rate._probe_login(tmp_path) is None
    assert github_rate._probe_rate_reset("rest") is None
    assert github_budget.read_rate_limit(tmp_path) is None
    assert spawned == [], f"gh ran on the host's own login: {spawned}"
    line = github_token.start_line()
    assert "the person's gh login" not in line
    assert f"holder ({words})" in line


def test_a_box_that_says_it_has_no_holder_still_falls_back_to_the_persons_login(
        monkeypatch, tmp_path: Path):
    """`holder: null` is the box saying no holder exists: the drain runs as before."""
    _bind(FakeBox(refuse=_holder_refusal(
        None, "no GitHub App is connected to this box — connect one in Settings → GitHub")))
    spawned = _no_gh(monkeypatch)
    assert propose._gh(tmp_path, "pr", "list").returncode == 0
    assert spawned and spawned[0][:2] == ["gh", "pr"]
    assert "the person's gh login" in github_token.start_line()


def test_a_holder_that_cannot_be_reached_is_still_the_holder(monkeypatch, tmp_path: Path):
    """A run that held the holder's token and then cannot reach the box does not switch to
    the person's login once that token expires."""
    box = FakeBox(reply=PULLED)
    _bind(box)
    assert github_token.env()["GH_TOKEN"] == PULLED["token"]
    later = EXPIRES + timedelta(minutes=1)
    monkeypatch.setattr(github_token, "wall_now", lambda: later)
    box.refuse = ObservationRefused("box unreachable", status=None)
    spawned = _no_gh(monkeypatch)
    done = propose._gh(tmp_path, "pr", "list")
    assert done.returncode == 1 and "holder (the org)" in done.stderr
    assert "could not ask the box" in done.stderr
    assert spawned == []
    # The box answering `holder: null` later is the one thing that clears it.
    box.refuse = _holder_refusal(None, "no GitHub App is connected to this box")
    monkeypatch.setattr(github_token, "wall_now",
                        lambda: later + github_token.RETRY_AFTER + timedelta(seconds=1))
    assert propose._gh(tmp_path, "pr", "list").returncode == 0


def test_every_gh_process_a_drain_spawns_is_gated_on_the_holders_refusal():
    """Over every call site: a `gh` spawn whose function does not consult the holder's
    refusal would run as the person when the holder gave no token."""
    spawned, _loose = _gh_call_sites()
    ungated = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            text = ast.unparse(fn)
            for name, line, argv, _overlay in spawned:
                if name != path.name or (name, argv) in _NOT_A_DRAIN:
                    continue
                if fn.lineno <= line <= (fn.end_lineno or fn.lineno):
                    inner = [f for f in ast.walk(fn) if f is not fn
                             and isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                             and f.lineno <= line <= (f.end_lineno or f.lineno)]
                    if inner:
                        continue  # judged at the innermost function
                    if "gh_refusal(" not in text and "refused_gh(" not in text:
                        ungated.append(f"{name}:{line} {fn.name}")
    assert ungated == [], f"gh spawned with no holder gate: {ungated}"


# ---- GRPH-2876: a holder that cannot be reached is not replaced by the person's login ------
#
# Sabotage: make `_note_holder` return on any non-422 without setting `unreached` (the
# GRPH-2874 behaviour), and the 403 and no-reply cases below spawn `gh` as the person.


@pytest.mark.parametrize("status", [403, 401, 502, None])
def test_a_drain_whose_holder_returns_403_does_not_shell_out_to_gh(
        monkeypatch, tmp_path: Path, status):
    """Acceptance: a drain whose holder returns 403 does not shell out to `gh`. The box never
    said there is no holder, so the person's login is not the fallback; the refusal names the
    unreached holder and the last error, and no process is spawned."""
    from gbfleet import teardown

    _bind(FakeBox(refuse=ObservationRefused("the box answered 403: forbidden", status=status)))
    spawned = _no_gh(monkeypatch)
    monkeypatch.setattr(teardown.shutil, "which", lambda name: f"/usr/bin/{name}")
    done = propose._gh(tmp_path, "pr", "create", "--draft")
    assert done.returncode == 1
    assert done.stderr.startswith(github_token.HOLDER_REFUSED)
    assert "holder could not be reached" in done.stderr
    assert "could not ask the box for an App token: the box answered 403" in done.stderr
    teardown.gh_open_prs(tmp_path)
    assert spawned == [], f"gh ran on the person's login: {spawned}"
    assert github_token.env() is None
    line = github_token.start_line()
    assert "the person's gh login" not in line
    assert "holder could not be reached" in line


def test_work_that_needs_no_forge_call_continues_while_the_holder_is_unreached(
        monkeypatch, tmp_path: Path):
    """The refusal is an answer, not a raise: git calls that talk to no forge still run."""
    _bind(FakeBox(refuse=ObservationRefused("timed out", status=None)))
    assert github_token.gh_refusal()
    env = wt_mod.git_env(tmp_path) or {}
    assert not any("x-access-token" in str(v) for v in env.values())
    done = subprocess.run(["git", "init", "-q", str(tmp_path / "local")], env=env or None,
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_an_unreached_holder_clears_once_the_box_answers(monkeypatch, tmp_path: Path):
    """The box answering — a token, or `holder: null` — ends the unreached state; a box that
    predates the token route (404) never started it."""
    box = FakeBox(refuse=ObservationRefused("forbidden", status=403))
    _bind(box)
    spawned = _no_gh(monkeypatch)
    assert propose._gh(tmp_path, "pr", "list").returncode == 1 and spawned == []
    box.refuse = _holder_refusal(None, "no GitHub App is connected to this box")
    later = NOW + github_token.RETRY_AFTER + timedelta(seconds=1)
    monkeypatch.setattr(github_token, "wall_now", lambda: later)
    assert propose._gh(tmp_path, "pr", "list").returncode == 0
    assert spawned and spawned[0][:2] == ["gh", "pr"]

    github_token.reset()
    monkeypatch.setattr(github_token, "wall_now", lambda: NOW)
    _bind(FakeBox(refuse=ObservationRefused("not found", status=404)))
    assert github_token.gh_refusal() == ""
    assert "the person's gh login" in github_token.start_line()


def test_a_named_holder_that_becomes_unreachable_is_still_named(monkeypatch, tmp_path: Path):
    """The holder named before the box went quiet is the one the refusal names."""
    box = FakeBox(refuse=_holder_refusal("the org"))
    _bind(box)
    assert "holder (the org)" in github_token.gh_refusal()
    box.refuse = ObservationRefused("forbidden", status=403)
    monkeypatch.setattr(github_token, "wall_now",
                        lambda: NOW + github_token.RETRY_AFTER + timedelta(seconds=1))
    why = github_token.gh_refusal()
    assert "holder (the org)" in why and "could not ask the box" in why
