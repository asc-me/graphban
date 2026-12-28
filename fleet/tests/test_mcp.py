"""The local stdio surface. PRD-22 S3 and D-a.

Two servers, and only one of them has authority. `gbfleet` runs on the developer's
machine and the Graphban server never learns its calls happened. The tests that matter
here are about the SHAPE of that surface — there are no HTTP routes on it, no HTTP
status codes in it, and a tool that fails is a successful exchange carrying `isError`
rather than a transport failure, because the planner has to be able to tell "your
adapter is broken" from "the supervisor is gone".
"""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from gbfleet import mcp
from gbfleet.lock import Holder
from gbfleet.mcp import METHOD_NOT_FOUND, PARSE_ERROR, TOOLS, Fleet, handle, serve
from gbfleet.spawn import Reason
from gbfleet.supervisor import Limits, WaveBase
from gbfleet.worktree import create, orphans, reap, salvage_message

from tests.test_supervisor import _cloned_repo, _factory, _g, _seats, _server


@pytest.fixture
def fleet(git_repo: Path, tmp_path: Path, scripts, state: Path) -> Fleet:
    workspace = tmp_path / "ws"
    return Fleet(
        repo=git_repo,
        workspace=workspace,
        client=_server(workspace),
        launch_for=lambda name, model="", tuning=None: _factory(scripts, "works_until_released", adapter=name),
    )


def _call(fleet: Fleet, tool: str, **args) -> dict:
    reply = handle(fleet, {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": args},
    })
    return reply["result"]


def _value(result: dict) -> dict:
    return result["structuredContent"]


# --- the shape of the surface --------------------------------------------------------


def test_there_are_no_http_routes_or_status_codes_anywhere_in_it():
    """The grill misread this three times, asking for the endpoint URLs by which the
    supervisor would invoke `spawn` on the Graphban server. There are none, and the
    module has to keep being able to say so."""
    source = Path(mcp.__file__).read_text(encoding="utf-8")
    for banned in ("fastapi", "flask", "uvicorn", "@app.", "@router.", "status_code"):
        assert banned not in source, f"the local surface reached for {banned}"


def test_it_offers_exactly_the_four_tools_the_prd_names():
    assert [t["name"] for t in TOOLS] == ["spawn", "stop", "ps", "orphans"]


def test_spawn_takes_no_count(fleet: Fleet):
    """The decision, pinned.

    The planner holds BOTH servers, so it can read `collision_clusters` and
    `get_backlog` itself, decide how many to run, mint that many seats and call this
    once each. A `count` here would put that decision in the component that cannot see
    the work — and `propose_allocation` returns zero before any child exists, so the
    supervisor could not answer it honestly even if asked.
    """
    spawn = next(t for t in TOOLS if t["name"] == "spawn")
    properties = spawn["inputSchema"]["properties"]
    for counting in ("count", "n", "workers", "how_many"):
        assert counting not in properties
    # PRD-36 D6: `tier` may stand in for `adapter`; the seat is the only thing always required.
    assert set(spawn["inputSchema"]["required"]) == {"enrolment_code"}
    assert "tier" in properties and "item" in properties


def test_initialize_answers_without_a_credential(fleet: Fleet):
    """Authentication is process ownership — the planner speaks over a pipe to a child
    it launched. There is nothing on this surface for a credential to protect."""
    reply = handle(fleet, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert reply["result"]["serverInfo"]["name"] == "gbfleet"
    assert "capabilities" in reply["result"]


def test_a_notification_gets_no_reply(fleet: Fleet):
    assert handle(fleet, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


# --- errors are tool results, not transport failures ---------------------------------


def test_a_failing_tool_is_a_successful_exchange_carrying_isError(
    fleet: Fleet, tmp_path: Path
):
    """D-a. A transport failure says "the supervisor is gone" when it means "your
    adapter is broken", and the planner acts very differently on those two."""
    fleet.launch_for = lambda name, model="", tuning=None: (_ for _ in ()).throw(
        __import__("gbfleet.adapters", fromlist=["AdapterError"]).AdapterError(
            "adapter 'codex' is not implemented"
        )
    )
    result = _call(fleet, "spawn", adapter="codex", enrolment_code="WORKER-1")

    assert result["isError"] is True
    assert "codex" in result["content"][0]["text"]
    assert "error" not in result, "a tool failure must not surface as a JSON-RPC error"


def test_a_missing_argument_is_a_tool_error_not_a_crash(fleet: Fleet):
    result = _call(fleet, "spawn", adapter="claude")
    assert result["isError"] is True
    assert "enrolment_code" in result["content"][0]["text"]


def test_spawn_names_workspace_when_the_pool_cannot_be_created(
    git_repo: Path, tmp_path: Path, scripts
):
    """GRPH-826. A sibling workspace Grok cannot write arrived as `git worktree add` 128.
    The planner retried git. The flag is `--workspace`."""
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("x", encoding="utf-8")
    fleet = Fleet(
        repo=git_repo,
        workspace=blocked,
        client=_server(tmp_path / "ws"),
        launch_for=lambda name, model="", tuning=None: _factory(
            scripts, "works_then_waits", adapter=name
        ),
    )
    result = _call(fleet, "spawn", adapter="claude", enrolment_code="WORKER-1")

    assert result["isError"] is True
    msg = result["content"][0]["text"]
    assert "--workspace" in msg
    assert str(blocked) in msg
    assert "git worktree add" not in msg


def test_an_unknown_tool_is_a_protocol_error(fleet: Fleet):
    """The other side of the same line: the tool does not exist, so no tool failed."""
    reply = handle(fleet, {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "sign_off", "arguments": {}},
    })
    assert reply["error"]["code"] == METHOD_NOT_FOUND
    assert "sign_off" in reply["error"]["message"]


def test_an_unknown_method_is_a_protocol_error(fleet: Fleet):
    reply = handle(fleet, {"jsonrpc": "2.0", "id": 1, "method": "resources/list"})
    assert reply["error"]["code"] == METHOD_NOT_FOUND


def test_unparseable_input_does_not_take_the_server_down(fleet: Fleet):
    """A planner that writes a broken line should get an answer and keep going. A
    supervisor that exits on one bad message takes its whole fleet's supervision with
    it."""
    out = io.StringIO()
    serve(fleet, stdin=io.StringIO('not json\n{"jsonrpc":"2.0","id":7,"method":"tools/list"}\n'), stdout=out)

    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert replies[0]["error"]["code"] == PARSE_ERROR
    assert replies[1]["id"] == 7, "the server stopped reading after one bad line"


# --- the tools ------------------------------------------------------------------------


def test_spawn_starts_one_child_and_returns_its_identity(fleet: Fleet):
    value = _value(_call(fleet, "spawn", adapter="claude", enrolment_code="WORKER-1"))
    try:
        assert value["agent_id"]
        assert value["running"] is True, [
            (c.process.returncode, c.tail()) for c in fleet.children]
        assert value["branch"].startswith("gb/")
        assert value["registration_latency"] is not None
        assert len(fleet.children) == 1
    finally:
        _call(fleet, "stop", agent_id=value["agent_id"])


def test_two_spawns_get_two_worktrees(fleet: Fleet):
    """One worker, one worktree, one branch — and the slot counter has to advance, or
    the second child collides with the first and `create` refuses."""
    first = _value(_call(fleet, "spawn", adapter="claude", enrolment_code="WORKER-1"))
    second = _value(_call(fleet, "spawn", adapter="claude", enrolment_code="WORKER-2"))
    try:
        assert first["branch"] != second["branch"]
        assert first["worktree"] != second["worktree"]
    finally:
        for child in (first, second):
            _call(fleet, "stop", agent_id=child["agent_id"])


def test_ps_lists_children_including_ones_that_have_stopped(fleet: Fleet):
    """A child that exited is still something the planner needs to see. Dropping it
    would make "we started four" and "four are running" the same answer."""
    value = _value(_call(fleet, "spawn", adapter="claude", enrolment_code="WORKER-1"))
    _call(fleet, "stop", agent_id=value["agent_id"])

    listing = _value(_call(fleet, "ps"))
    assert len(listing["children"]) == 1
    assert listing["running"] == 0
    assert listing["children"][0]["stopped_because"] == Reason.ASKED.value


def test_stopping_something_unknown_is_not_an_error(fleet: Fleet):
    """`stop` is idempotent because D-d gives revocation two paths to it — the planner
    noticing, and the supervisor's backstop poll. Two paths to one transition is fine
    only if the second is harmless."""
    value = _value(_call(fleet, "stop", agent_id="GRPH-A999"))
    assert value["stopped"] is False
    assert "no such child" in value["reason"]


def test_stopping_twice_is_not_an_error(fleet: Fleet):
    value = _value(_call(fleet, "spawn", adapter="claude", enrolment_code="WORKER-1"))
    assert _value(_call(fleet, "stop", agent_id=value["agent_id"]))["stopped"] is True
    assert _value(_call(fleet, "stop", agent_id=value["agent_id"]))["stopped"] is True


def test_stop_cleans_up_nothing(fleet: Fleet):
    """Every path into `stop` is one where something already went wrong, and tidying at
    that moment is how uncommitted work disappears. Salvage happens at reap."""
    value = _value(_call(fleet, "spawn", adapter="claude", enrolment_code="WORKER-1"))
    worktree = Path(value["worktree"])
    seat = fleet.children[0].seat_path
    instruction = worktree / ".gbfleet-instruction"
    assert seat.exists() and instruction.exists()

    _call(fleet, "stop", agent_id=value["agent_id"])

    # Asserted on what the SUPERVISOR wrote, not on the child's own output — that is
    # racy, and it is also not what `stop` would be tempted to tidy. These three are.
    assert worktree.exists(), "stop removed the worktree"
    assert seat.exists(), "stop removed the seat file"
    assert instruction.exists(), "stop removed the instruction file"


def test_orphans_lists_salvaged_branches_and_says_which_are_salvaged(
    fleet: Fleet, tmp_path: Path
):
    """Mechanical and complete. What is deliberately absent is any judgement about
    whether a half-finished diff is worth resuming — resuming an item another agent has
    already rebuilt is how two divergent solutions appear."""
    tree = create(fleet.repo, tmp_path / "dead", "wave-9", "9")
    (tree.path / "left-behind.py").write_text("x\n", encoding="utf-8")
    reap(tree)

    listing = _value(_call(fleet, "orphans"))
    row = next(o for o in listing["orphans"] if o["branch"] == tree.branch)
    assert row["salvaged"] is True
    assert row["commit"]


def test_the_supervisor_does_not_decide_whether_to_resume(fleet: Fleet, tmp_path: Path):
    """`orphans` reports; it offers no resume, no delete, no ranking. The planner
    decides, and there is nothing here for it to defer to."""
    assert [t["name"] for t in TOOLS] == ["spawn", "stop", "ps", "orphans"]
    listing = next(t for t in TOOLS if t["name"] == "orphans")
    assert listing["inputSchema"]["properties"] == {}


def test_spawn_resumes_a_salvage_orphan_without_injected_items(
    git_repo: Path, tmp_path: Path, scripts
):
    """P30 D9 bounce. MCP spawn never called choose_resume, so a planner that
    minted the next seat still cut from HEAD."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    dead = create(git_repo, workspace / "dead", "wave", "1")
    (dead.path / "wip.py").write_text("keep-me\n", encoding="utf-8")
    reap(dead, message=salvage_message("fake", ["GRPH-1"]))
    assert any(o.item_keys == ("GRPH-1",) for o in orphans(git_repo))

    fleet = Fleet(
        repo=git_repo,
        workspace=workspace,
        client=_server(
            workspace,
            items=[{"id": "GRPH-1", "status": "next", "claimed_by": ""}],
        ),
        launch_for=lambda name, model="", tuning=None: _factory(
            scripts, "works_then_waits", adapter=name
        ),
    )
    value = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="WORKER-1"))
    try:
        assert value["branch"] == dead.branch, value
        assert (Path(value["worktree"]) / "wip.py").read_text(encoding="utf-8") == "keep-me\n"
        # Not a divert: the slot stays the branch's own last segment (GRPH-2736).
        assert Path(value["worktree"]).name == "wave-1-resume", value["worktree"]
    finally:
        _call(fleet, "stop", agent_id=value["agent_id"])


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


def _commit(path: Path, name: str, body: str, message: str) -> str:
    (path / name).write_text(body, encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", message)
    return _git(path, "rev-parse", "HEAD")


def _orphan_late(
    repo: Path, workspace: Path, slot: str, item: str, *,
    sha: bool = False, sha_len: int = 8, nested: bool = False,
) -> str:
    """A `<cut>--<item>--late` salvage orphan, or `--late-<sha>` when `sha` is set.

    `nested` names a divert of that divert: `<cut>--<item>--late--<item>--late`.
    The branch it was cut from stays, and its tip is not a salvage, so `choose_resume`
    offers the divert.
    """
    tree = create(repo, workspace / f"cut-{slot}", "w", slot)
    _commit(tree.path, "work.py", f"{item} work\n", f"{item}: work")
    late = f"{tree.branch}--{item}--late"
    _git(repo, "branch", late, tree.branch)
    side = workspace / f"side-{slot}"
    _git(repo, "worktree", "add", "-q", str(side), late)
    if nested:
        _commit(side, "mid.py", f"mid-{item}\n", f"{item}: divert")
        _git(repo, "worktree", "remove", str(side))
        nested_name = f"{late}--{item}--late"
        _git(repo, "branch", nested_name, late)
        late = nested_name
        side = workspace / f"side-{slot}-nested"
        _git(repo, "worktree", "add", "-q", str(side), late)
    tip = _commit(side, "wip.py", f"keep-{item}\n", salvage_message("fake", [item]))
    if sha:
        named = f"{late}-{tip[:sha_len]}"
        _git(repo, "branch", "-m", late, named)
        late = named
    _git(repo, "worktree", "remove", str(side))
    _git(repo, "worktree", "remove", str(tree.path))
    return late


def _fleet_for(repo: Path, workspace: Path, scripts, items: list[dict]) -> Fleet:
    return Fleet(
        repo=repo,
        workspace=workspace,
        client=_server(workspace, items=items),
        launch_for=lambda name, model="", tuning=None: _factory(
            scripts, "works_then_waits", adapter=name
        ),
    )


def test_two_mcp_spawns_resume_different_late_diverts_onto_distinct_paths(
    git_repo: Path, tmp_path: Path, scripts,
):
    """GRPH-2736. `<branch>--<item>--late` ends in `late`, so both spawns used to
    check out `<wave>-late-resume` and the second found that path already there.

    Sabotage: `slot = orphan.branch.rsplit("-", 1)[-1]` in `call_tool('spawn')`
    makes the second spawn miss its divert because `wave-late-resume` already exists.
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    late1 = _orphan_late(git_repo, workspace, "4", "GRPH-1")
    late2 = _orphan_late(git_repo, workspace, "5", "GRPH-2")
    fleet = _fleet_for(git_repo, workspace, scripts, [
        {"id": "GRPH-1", "status": "next", "claimed_by": ""},
        {"id": "GRPH-2", "status": "next", "claimed_by": ""},
    ])
    started: list[str] = []
    try:
        first = _value(_call(
            fleet, "spawn", adapter="fake", enrolment_code="WORKER-1", item="GRPH-1",
        ))
        started.append(first["agent_id"])
        second = _value(_call(
            fleet, "spawn", adapter="fake", enrolment_code="WORKER-2", item="GRPH-2",
        ))
        started.append(second["agent_id"])
        assert first["branch"] == late1, first
        shared = workspace / "wave-late-resume"
        assert second["branch"] == late2, (
            f"{late2}: {shared} already exists; not resuming "
            f"(second spawn took {second['branch']} at {second['worktree']})"
            if shared.exists() else
            f"second spawn took {second['branch']} at {second['worktree']}"
        )
        assert Path(first["worktree"]).name == "wave-4-resume", first["worktree"]
        assert Path(second["worktree"]).name == "wave-5-resume", second["worktree"]
        assert Path(first["worktree"]) != Path(second["worktree"])
        assert (Path(first["worktree"]) / "wip.py").read_text(encoding="utf-8") == "keep-GRPH-1\n"
        assert (Path(second["worktree"]) / "wip.py").read_text(encoding="utf-8") == "keep-GRPH-2\n"
        assert fleet.wave.resumed == [late1, late2]
    finally:
        for agent_id in started:
            _call(fleet, "stop", agent_id=agent_id)


def test_a_late_sha_divert_uses_the_slot_of_the_branch_it_was_cut_from(
    git_repo: Path, tmp_path: Path, scripts,
):
    """GRPH-2736. `<cut>--<item>--late-<sha>` is the same divert. The sha is not a slot."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    late = _orphan_late(git_repo, workspace, "6", "GRPH-3", sha=True, sha_len=12)
    assert late.rsplit("-", 1)[-1] != "6"
    assert len(late.rsplit("-", 1)[-1]) == 12
    fleet = _fleet_for(git_repo, workspace, scripts, [
        {"id": "GRPH-3", "status": "next", "claimed_by": ""},
    ])
    value = _value(_call(
        fleet, "spawn", adapter="fake", enrolment_code="WORKER-1", item="GRPH-3",
    ))
    try:
        assert value["branch"] == late, value
        assert Path(value["worktree"]).name == "wave-6-resume", value["worktree"]
        assert (Path(value["worktree"]) / "wip.py").read_text(encoding="utf-8") == "keep-GRPH-3\n"
    finally:
        _call(fleet, "stop", agent_id=value["agent_id"])


def test_two_mcp_spawns_resume_diverts_of_diverts_onto_distinct_paths(
    git_repo: Path, tmp_path: Path, scripts,
):
    """GRPH-2736. A divert of a divert still ends in `late`. Stripping one tail
    leaves slot `late`, so two such spawns share `<wave>-late-resume`.
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    late1 = _orphan_late(git_repo, workspace, "7", "GRPH-4", nested=True)
    late2 = _orphan_late(git_repo, workspace, "8", "GRPH-5", nested=True)
    assert late1.endswith("--GRPH-4--late--GRPH-4--late"), late1
    assert late2.endswith("--GRPH-5--late--GRPH-5--late"), late2
    fleet = _fleet_for(git_repo, workspace, scripts, [
        {"id": "GRPH-4", "status": "next", "claimed_by": ""},
        {"id": "GRPH-5", "status": "next", "claimed_by": ""},
    ])
    started: list[str] = []
    try:
        first = _value(_call(
            fleet, "spawn", adapter="fake", enrolment_code="WORKER-1", item="GRPH-4",
        ))
        started.append(first["agent_id"])
        second = _value(_call(
            fleet, "spawn", adapter="fake", enrolment_code="WORKER-2", item="GRPH-5",
        ))
        started.append(second["agent_id"])
        assert first["branch"] == late1, first
        shared = workspace / "wave-late-resume"
        assert second["branch"] == late2, (
            f"{late2}: {shared} already exists; not resuming "
            f"(second spawn took {second['branch']} at {second['worktree']})"
            if shared.exists() else
            f"second spawn took {second['branch']} at {second['worktree']}"
        )
        assert Path(first["worktree"]).name == "wave-7-resume", first["worktree"]
        assert Path(second["worktree"]).name == "wave-8-resume", second["worktree"]
        assert Path(first["worktree"]) != Path(second["worktree"])
        assert (Path(first["worktree"]) / "wip.py").read_text(encoding="utf-8") == "keep-GRPH-4\n"
        assert (Path(second["worktree"]) / "wip.py").read_text(encoding="utf-8") == "keep-GRPH-5\n"
        assert fleet.wave.resumed == [late1, late2]
    finally:
        for agent_id in started:
            _call(fleet, "stop", agent_id=agent_id)


# --- GRPH-1012: the ref is fetched per spawn, the rule is not -------------------------


def _clone_fleet(repo: Path, workspace: Path, scripts, **kw) -> Fleet:
    return Fleet(
        repo=repo,
        workspace=workspace,
        client=_server(workspace),
        launch_for=lambda name, model="", tuning=None: _factory(
            scripts, "works_then_waits", adapter=name
        ),
        **kw,
    )


def test_a_later_spawn_refetches_the_base_an_earlier_spawn_resolved(
    tmp_path: Path, scripts,
):
    """THE BOUNCE. `fleet.base` caches which RULE named the ref, not how fresh the ref is.

    A `gbfleet mcp` process lives for hours — the item measured seven of them on one
    repository — so a base resolved and fetched once at startup cut every later child from
    the trunk as it stood then. That is the "only as fresh as this clone's last fetch"
    failure the item exists to remove, wearing a process lifetime instead of a checkout.

    The trunk moves between the two spawns from the OTHER clone, so this is a real fetch
    against a real remote and not a monkeypatched one.

    Sabotage: drop the per-spawn `refresh_ref` from `call_tool('spawn')` → the second child
    is cut from the first sha and this fails.
    """
    repo = _cloned_repo(tmp_path)
    seed = tmp_path / "seed"
    workspace = tmp_path / "ws"
    fleet = _clone_fleet(repo, workspace, scripts, limits=Limits(max_workers=2))

    first = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="WORKER-1"))
    startup_sha = _g(repo, "rev-parse", "origin/main")
    try:
        assert first["base"]["commit"] == startup_sha, first["base"]
        assert first["base"]["source"] == "remote_default"
        assert first["base"]["ref"] == "origin/main"

        (seed / "landed-later.txt").write_text("merged after startup\n", encoding="utf-8")
        _g(seed, "add", "-A")
        _g(seed, "commit", "-qm", "landed while the supervisor lived")
        _g(seed, "push", "-q", "origin", "main")
        moved_sha = _g(seed, "rev-parse", "main")
        assert moved_sha != startup_sha, "the fixture has to move the trunk"
        assert _g(repo, "rev-parse", "origin/main") == startup_sha, (
            "this clone has not fetched since, so the second spawn has to be the thing "
            "that finds out"
        )

        second = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="WORKER-2"))
        assert second["base"]["commit"] == moved_sha, (
            f"the second child was cut from {second['base']['commit'][:12]}; the trunk moved "
            f"to {moved_sha[:12]} while this process lived and startup fetched "
            f"{startup_sha[:12]}"
        )
        # The RULE is still the cached one — nothing re-read `--base` or re-asked the ledger.
        assert second["base"]["source"] == "remote_default"
        assert second["base"]["ref"] == "origin/main"
        assert fleet.base is not None and fleet.base.ref == "origin/main"
        assert "FETCH FAILED" not in second["base"]["note"]
    finally:
        for child in list(fleet.children):
            _call(fleet, "stop", agent_id=child.agent_id)


def test_a_spawn_whose_fetch_failed_says_the_ref_is_stale(
    tmp_path: Path, scripts, monkeypatch,
):
    """A fetch that could not complete is a fact about THIS child, not about the resolve.

    The cached note said "fetched" hours ago and was telling the truth then; it cannot
    retract itself, so the reply carries the warning. Without it a child cut from a ref this
    process could not reach reports exactly what a child cut from a current one does —
    absence reading as clean, on the one field that says what the work is built on.
    """
    repo = _cloned_repo(tmp_path)
    workspace = tmp_path / "ws"
    fleet = _clone_fleet(
        repo, workspace, scripts, limits=Limits(max_workers=1),
        base=WaveBase(
            ref="origin/main", source="remote_default",
            note="gitops.base_branch unmeasured (source unmeasured), so this cuts from "
                 "origin's default ref origin/main, fetched",
        ),
    )
    fetched: list[str] = []

    def _cannot_fetch(_repo, _remote, ref):
        fetched.append(ref)
        return False

    monkeypatch.setattr(mcp.wt_mod, "refresh_ref", _cannot_fetch)

    value = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="WORKER-1"))
    try:
        assert fetched == ["origin/main"], "the ref has to be fetched for this spawn"
        assert "FETCH FAILED" in value["base"]["note"], value["base"]
        assert "as of the last successful fetch" in value["base"]["note"]
        assert value["base"]["ref"] == "origin/main"
        assert value["base"]["source"] == "remote_default"
        # The process-wide note is not rewritten: the next spawn's fetch may well succeed,
        # and a cached warning would then be the stale claim.
        assert fleet.base is not None
        assert "FETCH FAILED" not in fleet.base.note
    finally:
        _call(fleet, "stop", agent_id=value["agent_id"])


def test_a_repository_with_no_remote_spawns_without_fetching(
    git_repo: Path, tmp_path: Path, scripts, monkeypatch,
):
    """The quiet half: `WaveBase(ref="")` is a repo with nothing to fetch, not a failure.

    A fetch attempted there could only fail, and reporting FETCH FAILED for a repository
    that has no remote would train an operator to skip the warning that matters.
    """
    workspace = tmp_path / "ws"
    fleet = _clone_fleet(git_repo, workspace, scripts)

    def _no_fetch_here(*_a):
        raise AssertionError("there is no remote, so there is nothing to fetch")

    monkeypatch.setattr(mcp.wt_mod, "refresh_ref", _no_fetch_here)

    value = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="WORKER-1"))
    try:
        assert fleet.base is not None and fleet.base.ref == ""
        assert fleet.base.source == "head"
        assert value["base"]["source"] == "head"
        assert value["base"]["ref"] == "the checkout HEAD"
        assert "FETCH FAILED" not in value["base"]["note"]
    finally:
        _call(fleet, "stop", agent_id=value["agent_id"])


def test_a_resumed_child_does_not_report_the_base_this_process_resolved(
    git_repo: Path, tmp_path: Path, scripts,
):
    """`resume` is a source of its own, and a process that HOLDS a base still has to say it.

    `cli._serve_stdio` resolves at startup, so `fleet.base` is set in production. A child
    that inherited an orphaned branch was not cut from it: reporting the cached rule there
    pairs `ref: origin/main` with a commit from somewhere else, and reads as a normal cut of
    a child that was never cut at all.
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    dead = create(git_repo, workspace / "dead", "wave", "1")
    (dead.path / "wip.py").write_text("keep-me\n", encoding="utf-8")
    reap(dead, message=salvage_message("fake", ["GRPH-1"]))

    fleet = Fleet(
        repo=git_repo,
        workspace=workspace,
        client=_server(
            workspace,
            items=[{"id": "GRPH-1", "status": "next", "claimed_by": ""}],
        ),
        launch_for=lambda name, model="", tuning=None: _factory(
            scripts, "works_then_waits", adapter=name
        ),
        base=WaveBase(ref="origin/main", source="remote_default",
                      note="resolved at startup, before this child was resumed"),
    )
    value = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="WORKER-1"))
    try:
        assert value["branch"] == dead.branch, value
        assert value["base"]["source"] == "resume", value["base"]
        assert value["base"]["ref"] == "resumed branch"
        assert dead.branch in value["base"]["note"]
        assert "resolved at startup" not in value["base"]["note"]
    finally:
        _call(fleet, "stop", agent_id=value["agent_id"])


# --- GRPH-586: the surface can answer "is it stuck?" ---------------------------------
#
# `start_one` exists so the wave loop and this tool cannot drift, and GRPH-579 drifted
# them: output sampling, quiet reporting and --debug were wired into `up` and not here.
# That was the wrong half — a long unattended build is planner-driven, because the
# supervisor may not mint seats and so cannot run waves back to back on its own.


def _fleet_with(git_repo: Path, tmp_path: Path, scripts, which: str, **kw) -> Fleet:
    workspace = tmp_path / "ws"
    return Fleet(
        repo=git_repo,
        workspace=workspace,
        client=_server(workspace),
        launch_for=lambda name, model="", tuning=None: _factory(scripts, which, adapter=name),
        **kw,
    )


def test_ps_reports_what_a_child_has_written(git_repo: Path, tmp_path: Path, scripts):
    """`running: true` is what a thinking child and a wedged one both say."""
    fleet = _fleet_with(git_repo, tmp_path, scripts, "chatty_then_exits")
    _call(fleet, "spawn", adapter="fake", enrolment_code="enrol-1")

    child = _value(_call(fleet, "ps"))["children"][0]
    assert "output" in child, "ps says nothing about whether the child is producing anything"
    assert set(child["output"]) >= {"total_bytes", "silent_for", "age"}


def test_ps_names_the_children_that_have_gone_quiet(git_repo: Path, tmp_path: Path, scripts):
    """Counted by the supervisor, not left to the planner.

    A planner that must compare `silent_for` against a threshold per child in order to
    notice a stuck worker is a planner that will not — and `quiet_after` is the
    supervisor's number, not one the planner should be guessing at.
    """
    from gbfleet.supervisor import Limits

    fleet = _fleet_with(git_repo, tmp_path, scripts, "silent_until_released",
                        limits=Limits(quiet_after=0.0))
    spawned = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="enrol-1"))
    try:
        listed = _value(_call(fleet, "ps"))
    finally:
        _call(fleet, "stop", agent_id=spawned["agent_id"])
    assert listed["quiet"], "a child that has written nothing is not named as quiet"
    assert listed["quiet_after"] == 0.0


def test_a_child_that_is_writing_is_not_named_quiet(git_repo: Path, tmp_path: Path, scripts):
    """The control. A `quiet` list that names every child is one an operator ignores."""
    from gbfleet.supervisor import Limits

    fleet = _fleet_with(git_repo, tmp_path, scripts, "chatty_then_exits",
                        limits=Limits(quiet_after=60.0))
    _call(fleet, "spawn", adapter="fake", enrolment_code="enrol-1")

    listed = _value(_call(fleet, "ps"))
    assert not listed["quiet"], f"a child writing every 50ms was named quiet: {listed['quiet']}"


def test_a_child_that_never_wrote_counts_as_quiet_once_it_is_old_enough(tmp_path: Path):
    """`NEVER_WROTE` is not a duration and must not be compared as one — but it is the
    worse case, not an exempt one. A child that has made no sound since it started is
    one that may never have started properly."""
    from gbfleet.mcp import _is_quiet
    from gbfleet.progress import NEVER_WROTE

    young = {"output": {"silent_for": NEVER_WROTE, "age": 1.0}}
    old = {"output": {"silent_for": NEVER_WROTE, "age": 600.0}}
    assert _is_quiet(young, 300.0) is False
    assert _is_quiet(old, 300.0) is True, (
        "a child that has written nothing for ten minutes was treated as fine because "
        "its silence is a word rather than a number"
    )


def test_a_child_with_no_watcher_is_not_reported_quiet(tmp_path: Path):
    """A `Child` built by hand has no `output`. Absent evidence is not evidence of
    silence, and reporting it as quiet would accuse something nothing observed."""
    from gbfleet.mcp import _is_quiet

    assert _is_quiet({"agent_id": "x"}, 0.0) is False


def test_spawn_can_ask_for_vendor_debug_and_says_when_it_cannot(
    git_repo: Path, tmp_path: Path, scripts
):
    """The gap is announced here for the same reason the wave summary announces it."""
    fleet = _fleet_with(git_repo, tmp_path, scripts, "works_then_waits")
    described = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="e", debug=True))

    # The stand-in factory is a literal argv template with no vendor behind it, which is
    # the same answer cursor-agent and gbagent give.
    assert described["debug_unavailable"], (
        "debug was asked for, the adapter cannot do it, and the reply said nothing"
    )
    assert "fake" in described["debug_unavailable"]


def test_spawn_without_debug_claims_nothing_about_it(git_repo: Path, tmp_path: Path, scripts):
    fleet = _fleet_with(git_repo, tmp_path, scripts, "works_then_waits")
    described = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="e"))
    assert "debug_unavailable" not in described
    assert described["debug_log"] is None


def test_the_spawn_tool_advertises_debug(): 
    """A planner reads `inputSchema` to know what it may ask for. An argument the code
    honours and the schema omits is one no planner will ever send."""
    spawn_tool = next(t for t in TOOLS if t["name"] == "spawn")
    assert "debug" in spawn_tool["inputSchema"]["properties"]


def test_spawn_actually_hands_the_debug_path_down(git_repo: Path, tmp_path: Path, scripts, monkeypatch):
    """Asserted on the wiring, because the stand-in adapter cannot show it.

    The fake factory is an argv template with no vendor behind it, so it reports
    `debug_path: None` whether or not a path was passed — which means every test above
    stays green if `spawn` drops the argument entirely. Sabotage found exactly that. So
    this one watches what reaches `start_one`.
    """
    captured: dict = {}
    real = mcp.start_one

    def recording(*args, **kwargs):
        captured["debug_file"] = kwargs.get("debug_file")
        return real(*args, **kwargs)

    monkeypatch.setattr(mcp, "start_one", recording)
    fleet = _fleet_with(git_repo, tmp_path, scripts, "works_then_waits")

    _call(fleet, "spawn", adapter="fake", enrolment_code="e", debug=True)
    asked = captured["debug_file"]
    assert asked is not None, "debug was requested and no path reached start_one"
    assert asked.name == "debug.log"
    # Outside the worktree: a vendor writing megabytes of debug output must not dirty
    # the tree, trip salvage, or end up in a WIP commit.
    assert fleet.workspace in asked.parents

    _call(fleet, "spawn", adapter="fake", enrolment_code="e2")
    assert captured["debug_file"] is None, "a path was passed without debug being asked for"


# --- P30 D6: spawn is watched, and the cap binds here not only on `up` --------------------


def test_spawn_refuses_past_max_workers(fleet: Fleet):
    """THE LOAD-BEARING HALF. `max_workers` used to live only in `up`'s seat slice.
    `gbfleet mcp` stored the number and never consulted it on spawn, so a planner
    that called spawn in a loop ran past the cap.
    """
    fleet.limits = Limits(max_workers=1)
    first = _value(_call(fleet, "spawn", adapter="claude", enrolment_code="WORKER-1"))
    try:
        result = _call(fleet, "spawn", adapter="claude", enrolment_code="WORKER-2")
        assert result.get("isError") is True, (result, [
            (c.process.returncode, c.tail()) for c in fleet.children])
        assert "max_workers" in result["content"][0]["text"]
        assert len([c for c in fleet.children if c.running]) == 1
    finally:
        _call(fleet, "stop", agent_id=first["agent_id"])


def test_an_mcp_child_is_stopped_when_it_overruns(git_repo: Path, tmp_path: Path, scripts):
    """THE OTHER HALF. spawn returned and `_wait_out` never ran, so wall-clock,
    disowned-after and the lease ceiling were `up`-only. A hung child on this
    surface ran until a human called stop.

    Sabotage: leave watch_tick only inside `_wait_out`; this must fail.
    """
    workspace = tmp_path / "ws"
    fleet = Fleet(
        repo=git_repo,
        workspace=workspace,
        client=_server(workspace),
        launch_for=lambda name, model="", tuning=None: _factory(scripts, "sleeper", adapter=name),
        limits=Limits(child_wall_clock=0.0),
    )
    described = _value(_call(fleet, "spawn", adapter="claude", enrolment_code="WORKER-1"))
    try:
        fleet.tick()
        child = fleet.children[0]
        assert child.stopped_because is Reason.WALL_CLOCK, (
            f"mcp spawn was not watched (stopped_because={child.stopped_because})"
        )
        assert any("stopped" in f for f in fleet.wave.failures)
    finally:
        _call(fleet, "stop", pid=described["pid"])


def test_serve_starts_the_watch_loop(fleet: Fleet, monkeypatch):
    """P30 D6 bounce. THE CALL. A source match on `fleet.tick(` still passed if
    `watcher.start()` was skipped: the overrun test invokes `fleet.tick()` itself.

    `serve` must actually start the watcher. Stdin stays open until tick runs,
    so a race with `halt.set()` cannot hide a thread that never started.
    """
    import os
    import threading

    ticked = threading.Event()
    original = fleet.tick

    def mark(*, debug: bool = False):
        ticked.set()
        return original(debug=debug)

    monkeypatch.setattr(fleet, "tick", mark)

    read_fd, write_fd = os.pipe()
    stdin = os.fdopen(read_fd)
    stdout = io.StringIO()
    writer = os.fdopen(write_fd, "w")
    worker = threading.Thread(
        target=serve, kwargs={"fleet": fleet, "stdin": stdin, "stdout": stdout, "poll": 0.05},
        daemon=True,
    )
    worker.start()
    try:
        assert ticked.wait(timeout=2.0), (
            "serve() never called tick — skipping watcher.start() used to pass"
        )
    finally:
        writer.close()
        worker.join(timeout=2.0)
        stdin.close()


def test_serve_reaps_once_more_on_the_way_out(fleet: Fleet, monkeypatch):
    """A child that exits between the last tick and shutdown must not keep its work.

    Measured on the deployed instance: the supervisor closed about twenty seconds after its
    child was stopped, so the reap never ran — the worktree stayed, nothing was committed,
    nothing was pushed, and the item sat in review naming a branch that did not exist. `up`
    has always ended with `_reap_all`; this surface ended by simply stopping.

    Sabotage: drop the final `fleet.tick()` from serve's `finally` and this fails.
    """
    import io as _io

    ticks = []
    original = fleet.tick

    def count(*, debug: bool = False):
        ticks.append(len(ticks))
        return original(debug=debug)

    monkeypatch.setattr(fleet, "tick", count)
    # Closed stdin: serve does its startup tick and returns immediately, so anything after the
    # loop is the ONLY place a second tick can come from.
    serve(fleet, stdin=_io.StringIO(""), stdout=_io.StringIO(), poll=60.0)
    assert len(ticks) >= 2, (
        f"serve ticked {len(ticks)} time(s): nothing reaped what exited before shutdown"
    )


def test_a_failed_shutdown_reap_is_reported_and_does_not_raise(fleet: Fleet, monkeypatch):
    """Shutdown must not fail on the way out — but it must not go quiet either, because a
    worktree left behind is work a reviewer will never see."""
    import io as _io

    calls = {"n": 0}

    def boom(*, debug: bool = False):
        calls["n"] += 1
        raise RuntimeError("reap exploded")

    monkeypatch.setattr(fleet, "tick", boom)
    serve(fleet, stdin=_io.StringIO(""), stdout=_io.StringIO(), poll=60.0)
    assert any("final reap on shutdown failed" in f for f in fleet.wave.failures), \
        fleet.wave.failures


# --- GRPH-881: attach mode when the lock is held by another supervisor ---------------


def _fleet_attached_to(git_repo: Path, tmp_path: Path, holder: Holder | None) -> Fleet:
    """A Fleet in attach mode, built the way `cli._serve_attached` builds it: no lock,
    `attached` STATED, and `attached_holder` set to whatever the lock file yielded —
    None when the file was empty, which is not the same as unheld (GRPH-1011)."""
    return Fleet(
        repo=git_repo,
        workspace=tmp_path / "ws",
        client=_server(tmp_path / "ws"),
        launch_for=lambda name, model="", tuning=None: (_ for _ in ()).throw(
            RuntimeError("spawn must not be reached in attach mode")
        ),
        attached_holder=holder,
        attached=True,
    )


def _attached_fleet(git_repo: Path, tmp_path: Path) -> Fleet:
    """A Fleet in attach mode: no lock, with a holder record (the GRPH-881 case)."""
    return _fleet_attached_to(git_repo, tmp_path, Holder(
        pid=99999, repo=str(git_repo),
        acquired_at="2026-09-13T00:00:00+00:00", version="0.0.0",
    ))


def test_initialize_succeeds_when_the_lock_is_held_by_another_supervisor(
    git_repo: Path, tmp_path: Path
):
    """The handshake MUST complete. Grok auto-starts `gbfleet mcp` at session start;
    if initialize exits 3 before writing a JSON-RPC result, the MCP client marks the
    server unavailable and the planner can never share the clone with a CLI wave."""
    fleet = _attached_fleet(git_repo, tmp_path)
    reply = handle(fleet, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert reply is not None
    assert reply["result"]["protocolVersion"] == mcp.PROTOCOL_VERSION
    assert reply["result"]["serverInfo"]["name"] == "gbfleet"


def test_tools_list_still_lists_all_four_tools_in_attach_mode(
    git_repo: Path, tmp_path: Path
):
    """The planner needs spawn (to see it refuse), ps, stop, and orphans."""
    fleet = _attached_fleet(git_repo, tmp_path)
    reply = handle(fleet, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [t["name"] for t in reply["result"]["tools"]]
    assert names == ["spawn", "stop", "ps", "orphans"]


def test_spawn_refuses_as_a_tool_error_naming_the_holder(
    git_repo: Path, tmp_path: Path
):
    """NOT a process exit. A tool result carrying isError, so the planner can read it
    and the process stays up for ps/stop/orphans.

    The pid in the message is whoever holds the lock now, not the 99999 this
    fleet attached against (GRPH-2728). Sabotage: build the refusal from
    `attached_holder` again and 99999 is back while this process's pid is not.
    """
    import os

    from gbfleet.lock import hold

    fleet = _attached_fleet(git_repo, tmp_path)
    with hold(git_repo):
        result = _call(fleet, "spawn", enrolment_code="WORKER-1")
    assert result["isError"] is True
    msg = result["content"][0]["text"]
    assert "read-only" in msg
    assert str(os.getpid()) in msg
    assert "99999" not in msg, msg
    assert f"pid {os.getpid()} is alive" in msg
    assert "PRD-22 D-h" in msg
    assert fleet.attached is True, "a held lock must not be taken out from under its holder"


def test_ps_returns_an_empty_roster_when_no_children_are_attached(
    git_repo: Path, tmp_path: Path
):
    """An attach with no live children is an empty fleet, not a crash."""
    fleet = _attached_fleet(git_repo, tmp_path)
    listing = _value(_call(fleet, "ps"))
    assert listing["children"] == []
    assert listing["running"] == 0


def test_tick_is_a_noop_in_attach_mode(git_repo: Path, tmp_path: Path):
    """We do not own these children. The watch tick must neither poll the server on
    their behalf nor overwrite the holder's children.json."""
    fleet = _attached_fleet(git_repo, tmp_path)
    # Should not raise, should not write anything.
    fleet.tick()
    assert fleet.wave.failures == []


# --- GRPH-1011: attach mode when the lock file names nobody --------------------------


def test_spawn_refuses_when_the_lock_file_names_nobody(git_repo: Path, tmp_path: Path):
    """`lock.sweep_hold` holds the flock for the length of a gc pass and deliberately
    writes no record, so the `RepoLocked` reaching `_serve_attached` carries holder=None.
    An EMPTY lock file is a held one. Refusing is what stops an `mcp` started mid-sweep
    from spawning past --max-workers beside a holder it could not see.

    The flock has to actually be held. A fleet marked attached with no lock at all
    is the GRPH-2728 case — the holder has gone — and spawn takes the lock.
    """
    from gbfleet.lock import sweep_hold
    from gbfleet.state import lock_path

    fleet = _fleet_attached_to(git_repo, tmp_path, None)
    with sweep_hold(lock_path(git_repo)) as answer:
        assert answer.state == "free"
        result = _call(fleet, "spawn", enrolment_code="WORKER-1")
    assert result["isError"] is True
    msg = result["content"][0]["text"]
    assert "read-only" in msg
    assert "has not written its record" in msg
    assert "gc sweep" in msg
    assert "PRD-22 D-h" in msg
    assert fleet.attached is True


def test_tick_writes_no_roster_when_the_lock_file_names_nobody(git_repo: Path, tmp_path: Path):
    """The other half of the same hole: `tick` persists children.json, and a process the
    lock never admitted overwriting the real holder's roster is damage that outlives the
    sweep that caused it."""
    from gbfleet import adopt

    fleet = _fleet_attached_to(git_repo, tmp_path, None)
    fleet.tick()
    roster = adopt.children_path(git_repo)
    assert not roster.exists(), f"an attached process wrote {roster}"
    assert fleet.wave.failures == []


def _run_mcp(git_repo: Path, workspace: Path, monkeypatch) -> Fleet:
    """Run the real `gbfleet mcp`, capturing the Fleet instead of blocking on stdin."""
    from gbfleet import cli
    from tests.test_supervisor import KEY

    served: list = []
    monkeypatch.setattr(cli, "serve", lambda fleet: served.append(fleet))
    monkeypatch.setenv("GBFLEET_API_KEY", KEY)
    monkeypatch.chdir(git_repo)
    code = cli.main(["mcp", "--repo", str(git_repo),
                     "--server", "http://gb.invalid", "--project", "test",
                     "--workspace", str(workspace)])
    assert code == 0, "gbfleet mcp exited nonzero"
    assert len(served) == 1, f"gbfleet mcp reached serve() {len(served)} time(s)"
    return served[0]


def test_mcp_refused_by_a_sweep_serves_read_only(git_repo: Path, tmp_path: Path,
                                                 monkeypatch, capsys):
    """THE CALL. `_serve_attached` is the only place attach mode is stated, and a Fleet
    built with `attached=True` inside a test proves nothing about the process that builds
    one in production. This holds the lock the way a gc sweep does — flock taken, file
    left empty — and runs the real command end to end, then drives both gates off the
    Fleet that command built.

    Sabotage: drop `attached=True` from `cli._serve_attached`, or gate `tick`/`spawn` on
    `attached_holder is not None` again. Each fails here and nowhere else."""
    from gbfleet import adopt
    from gbfleet.lock import sweep_hold
    from gbfleet.state import lock_path

    from gbfleet.lock import release

    workspace = tmp_path / "ws"
    workspace.mkdir()
    with sweep_hold(lock_path(git_repo)) as answer:
        assert answer.free, "something else already held this repository's lock"
        fleet = _run_mcp(git_repo, workspace, monkeypatch)
        # While the sweep holds the flock, spawn is still a read-only refusal.
        # The REFUSAL, and not merely an error: with the spawn gate bypassed, `spawn`
        # falls through to adapter resolution and fails there too, so `isError` on
        # its own is satisfied by exactly the hole this test exists to catch.
        refused = _call(fleet, "spawn", enrolment_code="WORKER-1")
        assert refused["isError"] is True
        assert "attached read-only" in refused["content"][0]["text"]
        fleet.tick()
        roster = adopt.children_path(git_repo)
        assert not roster.exists(), f"an attached process wrote {roster}"

    err = capsys.readouterr().err
    assert "attached read-only" in err, err
    assert "unknown holder" in err, err

    assert fleet.attached is True
    assert fleet.attached_holder is None
    assert fleet.lock is None
    # The sweep has released. The next write re-tries and takes the lock
    # (GRPH-2728) instead of repeating the attach-time refusal. No adapter is
    # named, so the call fails at argument checking — past that gate.
    try:
        again = _call(fleet, "spawn", enrolment_code="WORKER-1")
        assert again["isError"] is True
        assert "attached read-only" not in again["content"][0]["text"], again
        assert "adapter" in again["content"][0]["text"]
        assert fleet.attached is False
        assert fleet.lock is not None
    finally:
        if fleet.releases_lock and fleet.lock is not None:
            release(fleet.lock)


def test_mcp_that_got_the_lock_is_not_attached(git_repo: Path, tmp_path: Path, monkeypatch):
    """The other side of the flag, so `attached=True` cannot be pasted into both entry
    points and pass: a supervisor the lock ADMITTED holds it, writes its own roster, and
    is not refused spawn."""
    from gbfleet import adopt

    workspace = tmp_path / "ws"
    workspace.mkdir()
    fleet = _run_mcp(git_repo, workspace, monkeypatch)

    assert fleet.attached is False
    assert fleet.lock is not None, "a supervisor that was admitted holds no lock"
    fleet.tick()
    assert adopt.children_path(git_repo).exists(), "the holder wrote no roster"


def test_spawn_sets_per_child_wall_clock_cap(git_repo: Path, tmp_path: Path, scripts):
    """GRPH-849. Passing child_wall_clock through spawn sets it on the child;
    omitting it leaves the field None (process default). Sabotage: remove the
    handler assignment in call_tool; this fails.
    """
    workspace = tmp_path / "ws"
    fleet = Fleet(
        repo=git_repo,
        workspace=workspace,
        client=_server(workspace),
        launch_for=lambda name, model="", tuning=None: _factory(scripts, "sleeper", adapter=name),
        limits=Limits(child_wall_clock=3600.0),
    )
    try:
        described = _value(_call(fleet, "spawn", adapter="claude", enrolment_code="WORKER-1",
                                  child_wall_clock=14400))
        child = fleet.children[0]
        assert child.wall_clock_cap == 14400.0, (
            f"spawn did not set wall_clock_cap: {child.wall_clock_cap}"
        )
        assert described["wall_clock_cap"] == 14400.0
    finally:
        _call(fleet, "stop", pid=described["pid"])

    fleet2 = Fleet(
        repo=git_repo,
        workspace=workspace,
        client=_server(workspace),
        launch_for=lambda name, model="", tuning=None: _factory(scripts, "sleeper", adapter=name),
        limits=Limits(child_wall_clock=3600.0),
    )
    try:
        described2 = _value(_call(fleet2, "spawn", adapter="claude", enrolment_code="WORKER-2"))
        child2 = fleet2.children[0]
        assert child2.wall_clock_cap is None, (
            f"spawn without child_wall_clock should leave cap None: {child2.wall_clock_cap}"
        )
    finally:
        _call(fleet2, "stop", pid=described2["pid"])


def test_spawn_child_wall_clock_cap_kills_the_child(git_repo: Path, tmp_path: Path, scripts):
    """GRPH-849 sabotage: a spawn with child_wall_clock=1 must die of wall_clock.
    A test that only checks the field is set is the hole that shipped this.
    """
    workspace = tmp_path / "ws"
    fleet = Fleet(
        repo=git_repo,
        workspace=workspace,
        client=_server(workspace),
        launch_for=lambda name, model="", tuning=None: _factory(scripts, "sleeper", adapter=name),
        limits=Limits(child_wall_clock=3600.0),
    )
    described = _value(_call(fleet, "spawn", adapter="claude", enrolment_code="WORKER-1",
                              child_wall_clock=0.0))
    try:
        fleet.tick()
        child = fleet.children[0]
        assert child.stopped_because is Reason.WALL_CLOCK, (
            f"child with cap=0 was not killed by wall_clock: {child.stopped_because}"
        )
    finally:
        _call(fleet, "stop", pid=described["pid"])



# --- GRPH-2905: a bounced item resumes its own branch ---------------------------------


def _bounced_fleet(git_repo: Path, tmp_path: Path, scripts, reason: str, *,
                   conflict: bool = False):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    dead = create(git_repo, workspace / "dead", "wave", "1")
    _commit(dead.path, "kept.py" if not conflict else "clash.py", "round-1\n", "round 1")
    reap(dead)
    _commit(git_repo, "later.py" if not conflict else "clash.py", "from-main\n", "main moved")
    fleet = Fleet(
        repo=git_repo, workspace=workspace,
        client=_server(workspace, items=[{
            "id": "GRPH-1", "status": "next", "claimed_by": "",
            "branch": dead.branch, "bounce_reason": reason,
        }]),
        launch_for=lambda name, model="", tuning=None: _factory(
            scripts, "works_until_released", adapter=name),
    )
    return fleet, dead


def test_mcp_spawn_resumes_two_bounced_branches_that_share_a_slot(
    git_repo: Path, tmp_path: Path, scripts,
):
    """GRPH-3283. `spawn` used `<wave>-<slot>-bounce` from the branch's last
    segment. Two bounced branches ending in `-1` shared that folder and the
    second spawn refused it. Stopping the first child removes its folder and
    leaves the second's.

    Sabotage: call `resume_bounced` on
    `workspace / f"{wave}-{bounce_slot}-bounce"` in `call_tool('spawn')`.
    The second spawn errors because the path exists.
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    branch_a = "gb/watch-747bcaaa747bcaaa-1"
    branch_b = "gb/watch-1544f9d91544f9d9-1"
    for branch, name, body in (
        (branch_a, "a.py", "from-a\n"),
        (branch_b, "b.py", "from-b\n"),
    ):
        _git(git_repo, "checkout", "-q", "-b", branch, "main")
        (git_repo / name).write_text(body, encoding="utf-8")
        _git(git_repo, "add", name)
        _git(git_repo, "commit", "-qm", f"{name}: work")
        _git(git_repo, "checkout", "-q", "main")
    fleet = Fleet(
        repo=git_repo, workspace=workspace,
        client=_server(workspace, items=[
            {"id": "GRPH-3237", "status": "next", "claimed_by": "",
             "branch": branch_a, "bounce_reason": "tests failed"},
            {"id": "GRPH-3257", "status": "next", "claimed_by": "",
             "branch": branch_b, "bounce_reason": "tests failed"},
        ]),
        launch_for=lambda name, model="", tuning=None: _factory(
            scripts, "works_until_released", adapter=name),
        limits=Limits(max_workers=2),
    )
    started: list[dict] = []
    try:
        first = _value(_call(
            fleet, "spawn", adapter="fake", enrolment_code="WORKER-1",
            item="GRPH-3237", wave="watch",
        ))
        started.append(first)
        tree_a = Path(first["worktree"])
        assert first["branch"] == branch_a, first
        assert tree_a.name == "watch-1-bounce", first["worktree"]
        (tree_a / "notes.txt").write_text("uncommitted\n", encoding="utf-8")

        second = _value(_call(
            fleet, "spawn", adapter="fake", enrolment_code="WORKER-2",
            item="GRPH-3257", wave="watch",
        ))
        assert second.get("branch") == branch_b, second
        started.append(second)
        tree_b = Path(second["worktree"])
        assert second["branch"] == branch_b, second
        assert tree_b.name == "watch-1-bounce-2", second["worktree"]
        assert tree_a != tree_b
        assert (tree_a / "notes.txt").read_text(encoding="utf-8") == "uncommitted\n"
        assert (tree_a / "a.py").read_text(encoding="utf-8") == "from-a\n"
        assert (tree_b / "b.py").read_text(encoding="utf-8") == "from-b\n"

        _call(fleet, "stop", agent_id=first["agent_id"])
        fleet.tick()
        assert not tree_a.exists(), fleet.wave.failures
        assert tree_b.is_dir()
        assert (tree_b / "b.py").read_text(encoding="utf-8") == "from-b\n"
        assert not (tree_b / "notes.txt").exists()
    finally:
        for value in started:
            agent_id = value.get("agent_id") if isinstance(value, dict) else None
            if agent_id:
                _call(fleet, "stop", agent_id=agent_id)


def test_mcp_spawn_resumes_a_bounced_item_merged_with_the_base(
    git_repo: Path, tmp_path: Path, scripts
):
    """Sabotage: drop the bounced branch in `spawn` — the child is on a fresh gb/ cut."""
    fleet, dead = _bounced_fleet(git_repo, tmp_path, scripts, "tests failed")
    value = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="WORKER-1",
                         item="GRPH-1"))
    try:
        assert value["branch"] == dead.branch, value
        tree = Path(value["worktree"])
        assert (tree / "kept.py").read_text(encoding="utf-8") == "round-1\n"
        assert (tree / "later.py").read_text(encoding="utf-8") == "from-main\n"
    finally:
        _call(fleet, "stop", agent_id=value["agent_id"])


def test_mcp_spawn_leaves_a_conflicting_bounce_at_its_head_and_names_the_files(
    git_repo: Path, tmp_path: Path, scripts
):
    fleet, dead = _bounced_fleet(git_repo, tmp_path, scripts, "tests failed", conflict=True)
    value = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="WORKER-1",
                         item="GRPH-1"))
    try:
        assert value["branch"] == dead.branch, value
        tree = Path(value["worktree"])
        assert (tree / "clash.py").read_text(encoding="utf-8") == "round-1\n"
        assert "clash.py" in (tree / ".gbfleet-instruction").read_text(encoding="utf-8")
    finally:
        _call(fleet, "stop", agent_id=value["agent_id"])


def test_mcp_spawn_cuts_fresh_when_the_bounce_says_start_over(
    git_repo: Path, tmp_path: Path, scripts
):
    fleet, dead = _bounced_fleet(git_repo, tmp_path, scripts, "wrong approach; start over")
    value = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="WORKER-1",
                         item="GRPH-1"))
    try:
        assert value["branch"] != dead.branch, value
        assert not (Path(value["worktree"]) / "kept.py").exists()
    finally:
        _call(fleet, "stop", agent_id=value["agent_id"])


def _move_trunk(tmp_path: Path, repo: Path, name: str) -> str:
    """Land `name` on origin's trunk from the other clone. `repo` has not fetched it."""
    seed = tmp_path / "seed"
    before = _g(repo, "rev-parse", "origin/main")
    moved = _commit(seed, name, "landed\n", f"land {name}")
    _g(seed, "push", "-q", "origin", "main")
    assert _g(repo, "rev-parse", "origin/main") == before != moved
    return moved


def _bounced_clone_fleet(tmp_path: Path, scripts) -> tuple[Fleet, dict[str, str]]:
    """A clone of a real origin, holding one bounced branch each for GRPH-1 and GRPH-2."""
    repo = _cloned_repo(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    branches = {}
    for slot in ("1", "2"):
        dead = create(repo, workspace / f"dead-{slot}", "wave", slot, base="origin/main")
        _commit(dead.path, f"kept-{slot}.py", "round-1\n", f"GRPH-{slot}: round 1")
        reap(dead)
        branches[f"GRPH-{slot}"] = dead.branch
    fleet = _clone_fleet(repo, workspace, scripts, limits=Limits(max_workers=2))
    fleet.client = _server(workspace, items=[
        {"id": item, "status": "next", "claimed_by": "", "branch": branch,
         "bounce_reason": "tests failed"}
        for item, branch in branches.items()])
    return fleet, branches


def test_mcp_spawn_merges_the_fetched_base_into_each_bounced_branch(
    tmp_path: Path, scripts, state: Path
):
    """The trunk moves on origin before each spawn, and only a fetch can show it.

    `fleet.base` is resolved (and fetched) once per process, so the second spawn is current
    only through its own fetch. Sabotage: drop `refresh_ref` from the bounced block in
    `spawn` — the second child's tree has no `landed-2.txt`.
    """
    fleet, branches = _bounced_clone_fleet(tmp_path, scripts)
    try:
        for slot in ("1", "2"):
            item = f"GRPH-{slot}"
            moved = _move_trunk(tmp_path, fleet.repo, f"landed-{slot}.txt")
            value = _value(_call(fleet, "spawn", adapter="fake",
                                 enrolment_code=f"WORKER-{slot}", item=item))
            assert value["branch"] == branches[item], value
            tree = Path(value["worktree"])
            assert (tree / f"kept-{slot}.py").exists()
            assert (tree / f"landed-{slot}.txt").exists(), "merged with a stale origin/main"
            assert value["base"]["commit"] == moved
            assert "origin/main merged in" in value["base"]["note"]
            assert "FETCH FAILED" not in value["base"]["note"]
    finally:
        for child in list(fleet.children):
            _call(fleet, "stop", pid=child.pid)


def test_mcp_spawn_fetches_for_a_bounced_item_when_the_base_was_resolved_at_startup(
    tmp_path: Path, scripts, state: Path
):
    """`gbfleet mcp` resolves the base at startup, so even the FIRST spawn can be stale."""
    fleet, _ = _bounced_clone_fleet(tmp_path, scripts)
    fleet.base = WaveBase(ref="origin/main", source="remote_default", note="at startup")
    _move_trunk(tmp_path, fleet.repo, "landed.txt")
    value = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="WORKER-1",
                         item="GRPH-1"))
    try:
        assert (Path(value["worktree"]) / "landed.txt").exists(), "merged with a stale origin/main"
    finally:
        _call(fleet, "stop", pid=value["pid"])


def test_mcp_spawn_says_when_a_bounced_items_base_could_not_be_fetched(
    tmp_path: Path, scripts, state: Path
):
    fleet, branches = _bounced_clone_fleet(tmp_path, scripts)
    fleet.base = WaveBase(ref="origin/main", source="remote_default", note="at startup")
    (tmp_path / "remote.git").rename(tmp_path / "gone.git")
    value = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="WORKER-1",
                         item="GRPH-1"))
    try:
        assert value["branch"] == branches["GRPH-1"], value
        assert "FETCH FAILED" in value["base"]["note"], value["base"]
    finally:
        _call(fleet, "stop", pid=value["pid"])


def test_mcp_spawn_does_not_resume_the_salvage_of_an_attempt_told_to_start_over(
    git_repo: Path, tmp_path: Path, scripts, state: Path
):
    """Sabotage: drop `not restart` from the salvage pick — the child holds the old work."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    dead = create(git_repo, workspace / "dead", "wave", "1")
    (dead.path / "kept.py").write_text("round-1\n", encoding="utf-8")
    reap(dead, message=salvage_message("fake", ["GRPH-1"]))
    assert [o.branch for o in orphans(git_repo) if o.salvaged] == [dead.branch]
    fleet = _clone_fleet(git_repo, workspace, scripts)
    fleet.client = _server(workspace, items=[{
        "id": "GRPH-1", "status": "next", "claimed_by": "", "branch": dead.branch,
        "bounce_reason": "wrong approach; start over"}])
    value = _value(_call(fleet, "spawn", adapter="fake", enrolment_code="WORKER-1",
                         item="GRPH-1"))
    try:
        assert value["branch"] != dead.branch, value
        assert not (Path(value["worktree"]) / "kept.py").exists()
    finally:
        _call(fleet, "stop", pid=value["pid"])
