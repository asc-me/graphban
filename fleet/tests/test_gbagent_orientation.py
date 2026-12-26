"""S6 — ask the graph before reading files (PRD-24 D1, §9.3).

Two things are under test and the second is the harder one.

**The layer**: eight of the server's own tools, advertised with the SERVER's schemas, dispatched
to it, and refusing at startup if any of them has been renamed away. A declared copy of someone
else's tool contract is a thing that goes stale quietly and is discovered as a model calling
with arguments nobody accepts, at 30 seconds a turn.

**The metric**: PRD-24 §9.3 left "how is orientation cost measured?" open, and a claimed
improvement without a metric is unfalsifiable. The answer is turns-to-first-write on runs that
finished — not a count of graph calls, which measures the means, embeds its own conclusion, and
scores a run that called `code_neighbors` three times above one that grepped once and got on
with it.
"""
from __future__ import annotations

import json
import stat
from pathlib import Path

import httpx
import pytest

from gbagent import loop, orient
from gbagent.cli import SYSTEM
from gbagent.config import VerifyConfig
from gbagent.llm import ToolCall, ToolTurn
from gbagent.orient import ORIENTATION_TOOLS, OrientationUnavailable
from gbagent.toolset import Toolset
from conftest import telemetry_ack, make_stub_script, stub_argv  # noqa: E402
from gbfleet.client import Graphban


def _manifest(names) -> list[dict]:
    return [{"name": n, "description": f"{n} does a thing",
             "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}}}
            for n in names]


def _server(handler) -> Graphban:
    from gbagent.coord import WORKER_TOOLS
    return Graphban("http://graphban.invalid", "gbk_seat", allowed=WORKER_TOOLS,
                    transport=httpx.MockTransport(handler))


def _listing(names, calls: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        if calls is not None:
            calls.append(body)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                             "result": {"tools": _manifest(names)}})
        # Real wire shapes: `claim_next` is `{claimed, item}`; `claim_cluster` is
        # `{claimed, items}`. A mock that returned a bare `{id}` hid a parser that
        # never read the wrapper the server actually sends (P30 D4).
        name = body["params"]["name"]
        if name == "claim_next":
            payload = {"claimed": True,
                       "item": {"id": "GRPH-1", "title": "a claimed item", "status": "in_progress"}}
        elif name == "claim_cluster":
            payload = {"claimed": True,
                       "items": [{"id": "GRPH-1", "title": "a claimed item"},
                                 {"id": "GRPH-2", "title": "its neighbour"}]}
        else:
            payload = {"hits": [{"path": "app/items.py", "line": 12}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                         "result": {"structuredContent": payload}})
    return handler


# ---- the layer -------------------------------------------------------------------------


def test_the_eight_graph_tools_are_advertised():
    """D1's third layer. These exist already and a vendor harness ignores them, which is the
    entire opportunity."""
    orientation = orient.build(_server(_listing(ORIENTATION_TOOLS)))

    assert [s.name for s in orientation.specs] == list(ORIENTATION_TOOLS)


def test_the_schemas_come_from_the_server_not_from_a_copy_here():
    """Eight declared duplicates of someone else's contract is a thing that drifts silently."""
    orientation = orient.build(_server(_listing(ORIENTATION_TOOLS)))

    spec = next(s for s in orientation.specs if s.name == "search_code")
    assert spec.description == "search_code does a thing", "the server's words, not ours"
    assert "query" in spec.input_schema["properties"]


def test_a_renamed_tool_refuses_before_a_turn_is_spent():
    """THE FAILURE THIS PREVENTS. The instruction names these tools by name, so advertising
    the other seven leaves the model being told to call something that does not exist —
    discovered one 30-second turn at a time."""
    without = [n for n in ORIENTATION_TOOLS if n != "code_neighbors"]

    with pytest.raises(OrientationUnavailable) as exc:
        orient.build(_server(_listing(without)))

    assert "code_neighbors" in str(exc.value)


def test_an_empty_manifest_says_the_manifest_was_empty_not_that_eight_tools_vanished():
    """Both refuse — the missing-name check would catch this too — so what is under test is
    the MESSAGE, and the first version of this test asserted only the raise and survived
    deleting the guard entirely.

    They are different faults: an empty manifest means the wrong endpoint or a server that
    answered nothing, and reporting it as "no get_code_map, search_code, code_neighbors, …"
    sends the reader looking for eight renames that never happened.
    """
    with pytest.raises(OrientationUnavailable) as exc:
        orient.build(_server(_listing([])))

    assert "empty tool manifest" in str(exc.value)
    assert "code_neighbors" not in str(exc.value), "do not blame a rename for an outage"


def test_a_call_is_forwarded_to_the_server_and_its_answer_returned():
    orientation = orient.build(_server(_listing(ORIENTATION_TOOLS)))

    result = orientation.execute(ToolCall(id="c", name="search_code", input={"query": "claim"}))

    assert result.is_error is False
    assert "app/items.py" in result.content


def test_the_manifest_is_fetched_once_not_per_call():
    """At 22-45s a turn the model's time is what matters, but a fetch per call would also mean
    the tool list could change mid-run under a model that had already read it."""
    calls: list = []
    orientation = orient.build(_server(_listing(ORIENTATION_TOOLS, calls)))

    orientation.execute(ToolCall(id="c", name="search_code", input={"query": "x"}))
    orientation.execute(ToolCall(id="c", name="related_work", input={"query": "x"}))

    assert [b["method"] for b in calls] == ["tools/list", "tools/call", "tools/call"]


def test_a_server_refusal_reaches_the_model_as_something_it_can_correct():
    """Same rule as the execution layer: a wrong argument costs a turn, not the run."""
    def handler(request: httpx.Request) -> httpx.Response:
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                             "result": {"tools": _manifest(ORIENTATION_TOOLS)}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
            "isError": True,
            "structuredContent": {"error": {"code": "bad_request", "message": "no such node"}}}})

    orientation = orient.build(_server(handler))

    result = orientation.execute(ToolCall(id="c", name="code_neighbors", input={"query": "x"}))

    assert result.is_error is True
    assert "no such node" in result.content


def test_a_failed_graphban_call_names_the_report_skill_and_says_nothing_was_filed():
    """GRPH-P87 Hook: this harness has no stop event, so the failed result carries the
    stop hook's message. A successful call carries none."""
    def handler(request: httpx.Request) -> httpx.Response:
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                             "result": {"tools": _manifest(ORIENTATION_TOOLS)}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
            "isError": True,
            "structuredContent": {"error": {"code": "bad_request", "message": "no such node"}}}})

    result = orient.build(_server(handler)).execute(
        ToolCall(id="c", name="code_neighbors", input={"query": "x"}))

    assert result.is_error is True
    assert "graphban-report" in result.content and "filed nothing" in result.content

    ok = orient.build(_server(_listing(ORIENTATION_TOOLS))).execute(
        ToolCall(id="c", name="search_code", input={"query": "claim"}))
    assert "graphban-report" not in ok.content


def test_a_hook_that_raises_leaves_the_failed_result_as_it_was(monkeypatch):
    """GRPH-P87 Hook: fail-open. A stop hook that raises, or cannot be loaded, adds no
    note and the model still reads the tool's own error — the turn goes on."""
    def handler(request: httpx.Request) -> httpx.Response:
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                             "result": {"tools": _manifest(ORIENTATION_TOOLS)}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
            "isError": True,
            "structuredContent": {"error": {"code": "bad_request", "message": "no such node"}}}})

    class _Raising:
        @staticmethod
        def report_message(tool=""):
            raise RuntimeError("hook blew up")

    def _broken_loader(name):
        raise SyntaxError("unreadable hook")

    for loader in (lambda name: (_Raising, None), _broken_loader):
        monkeypatch.setattr(orient, "_load_hook", loader)
        result = orient.build(_server(handler)).execute(
            ToolCall(id="c", name="code_neighbors", input={"query": "x"}))
        assert result.is_error is True
        assert "no such node" in result.content
        assert "graphban-report" not in result.content


def test_an_outage_mid_run_is_a_result_not_a_crash():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        calls["n"] += 1
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                             "result": {"tools": _manifest(ORIENTATION_TOOLS)}})
        raise httpx.ConnectError("gone")

    orientation = orient.build(_server(handler))

    result = orientation.execute(ToolCall(id="c", name="get_context", input={}))

    assert result.is_error is True


def test_an_enormous_answer_is_bounded():
    """A `get_code_map` can run to thousands of lines. Bounded here rather than by compaction,
    which only helps after the window has already been filled."""
    def handler(request: httpx.Request) -> httpx.Response:
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                             "result": {"tools": _manifest(ORIENTATION_TOOLS)}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
            "structuredContent": {"nodes": ["x" * 200] * 500}}})

    orientation = orient.build(_server(handler))

    result = orientation.execute(ToolCall(id="c", name="get_code_map", input={}))

    assert len(result.content) < orient.MAX_RESULT_CHARS + 200
    assert "truncated" in result.content


def test_every_orientation_tool_is_a_read():
    """What makes handing this layer to a weak model need no further argument. A write here
    would belong in `coord.WORKER_TOOLS` with the give-up path, not among the reads."""
    # An empty set satisfies "every one of them is a read" vacuously, and this claim is what
    # makes handing the layer to a weak model need no further argument — so the count is
    # asserted first. Measured: emptying the set left this test passing.
    assert len(ORIENTATION_TOOLS) >= 5, (
        f"ORIENTATION_TOOLS has {len(ORIENTATION_TOOLS)} entries — too few for this to be "
        "checking the layer it claims to, and an empty set passes the loop below trivially")

    for name in ORIENTATION_TOOLS:
        assert not name.startswith(("create_", "update_", "claim_", "sign_", "release_",
                                    "assign_", "mint_", "close_", "delete_", "bounce"))


def test_describe_code_is_excluded_even_though_D1_lists_it():
    """A DELIBERATE DEVIATION, pinned so it cannot be undone by tidying.

    Found by running `orient.build` against the live server rather than by reading the PRD:
    `describe_code` is the only one of D1's eight that WRITES. Its own description is "Upsert
    the codebase's structure as a queryable graph of nodes and edges", with a `prune=true`
    that marks unseen nodes stale — so a weak model mid-build can damage the map every other
    agent orients against.

    It is also 1628 characters of schema against 242-535 for the rest: about 40% of the
    orientation budget, on every turn, for a capability a builder has no use for.

    The prefix guard above does not catch it, which is why this is a separate assertion by
    name rather than a cleverer rule.
    """
    assert "describe_code" not in ORIENTATION_TOOLS
    assert "describe_code" in orient.NOT_ORIENTATION
    assert len(ORIENTATION_TOOLS) == 7, "D1 says eight; one of them writes"


# ---- the toolset offers them first ------------------------------------------------------


@pytest.fixture()
def wt(tmp_path: Path) -> Path:
    root = tmp_path / "wt"
    (root / "backend").mkdir(parents=True)
    (root / "README.md").write_text("# repo\n")
    return root


def _toolset(root: Path, orientation=None) -> Toolset:
    runner = make_stub_script(root / "backend" / "r.py", prints=("1 passed in 1.0s",))
    return Toolset(root=root, cfg=VerifyConfig(argv=stub_argv(runner), cwd=root / "backend",
                                               source="r.py"), orientation=orientation)


def test_the_graph_tools_are_listed_before_the_filesystem_ones(wt):
    """The order a model reads a tool list in is the cheapest nudge available, and D1's whole
    point is that it reaches for the graph first."""
    orientation = orient.build(_server(_listing(ORIENTATION_TOOLS)))

    names = [s.name for s in _toolset(wt, orientation).specs]

    assert names[:len(ORIENTATION_TOOLS)] == list(ORIENTATION_TOOLS)
    assert names.index("search_code") < names.index("grep")
    assert names.index("code_neighbors") < names.index("read_file")


def test_an_agent_with_no_server_still_has_its_execution_tools(wt):
    """Orientation is an addition, not a dependency. The boundary and the test loop are what
    this agent is, and they work with no graph at all."""
    names = [s.name for s in _toolset(wt).specs]

    assert "read_file" in names and "run_tests" in names
    assert "search_code" not in names


def test_a_graph_call_is_routed_to_the_graph_and_a_file_call_is_not(wt):
    orientation = orient.build(_server(_listing(ORIENTATION_TOOLS)))
    toolset = _toolset(wt, orientation)

    graph = toolset.execute(ToolCall(id="1", name="search_code", input={"query": "x"}))
    local = toolset.execute(ToolCall(id="2", name="read_file", input={"path": "README.md"}))

    assert "app/items.py" in graph.content
    assert "# repo" in local.content
    assert orientation.calls == 1, "the filesystem read did not go to the server"


def test_an_unknown_name_lists_the_graph_tools_too(wt):
    """The refusal has to name the surface that exists, and after S6 that surface is bigger."""
    orientation = orient.build(_server(_listing(ORIENTATION_TOOLS)))

    result = _toolset(wt, orientation).execute(ToolCall(id="c", name="nope", input={}))

    assert "search_code" in result.content and "run_tests" in result.content


# ---- the instruction ---------------------------------------------------------------------


def test_the_instruction_names_the_tools_rather_than_saying_orient_first():
    """"Orient first" is advice nobody can follow. A model that does not know
    `code_neighbors` exists will grep."""
    for named in ("search_code", "code_neighbors", "get_item_details", "search_memory"):
        assert named in orient.INSTRUCTION


def test_the_instruction_says_what_to_use_INSTEAD_of_what():
    """A preference with no alternative named is a preference the model cannot act on."""
    assert "before `grep`" in orient.INSTRUCTION
    assert "before reading a file" in orient.INSTRUCTION


def test_the_system_prompt_actually_carries_it():
    """The instruction existing in a module nobody wires in is the failure this catches."""
    assert orient.INSTRUCTION in SYSTEM
    assert "worktree root" in SYSTEM, "the boundary is still stated too"


def test_the_instruction_names_measured_base_branch_and_does_not_guess_main():
    """GRPH-P31 D18 / open question 2. Warn only; do not invent main when unmeasured."""
    assert "gitops.base_branch.value" in orient.INSTRUCTION
    assert "`get_context`" in orient.INSTRUCTION
    assert "do not guess main" in orient.INSTRUCTION
    assert "linked_unreachable" in orient.INSTRUCTION
    assert "unmeasured" in orient.INSTRUCTION
    assert "release_defined_in" in orient.INSTRUCTION
    assert "do not invent docs/release.md" in orient.INSTRUCTION


def test_get_context_orientation_carries_gitops_and_does_not_invent_main():
    """json.loads the dump — D18: unmeasured must not look chosen.

    A substring pin missed compact separators, an appended "use main" line, and a
    renderer that invents main only under linked_unreachable. The object is the pin;
    there is still no gitops parser in production.
    """
    unmeasured = {"value": None, "source": "unmeasured"}
    fields = {
        "base_branch": unmeasured,
        "no_push_to_base": unmeasured,
        "branch_name_pattern": unmeasured,
        "pr_title_pattern": unmeasured,
        "reviewer_bar": unmeasured,
        "tokens": ["item_id", "tag", "slug", "version", "date"],
        "version_from": unmeasured,
    }

    def dumped_get_context(gitops: dict) -> dict:
        def handler(request: httpx.Request) -> httpx.Response:
            ack = telemetry_ack(request)
            if ack is not None:
                return ack
            body = json.loads(request.content)
            if body["method"] == "tools/list":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                                 "result": {"tools": _manifest(ORIENTATION_TOOLS)}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
                "structuredContent": {"project_id": "core", "gitops": gitops}}})

        orientation = orient.build(_server(handler))
        result = orientation.execute(ToolCall(id="c", name="get_context", input={}))
        assert result.is_error is False
        return json.loads(result.content)

    local = dumped_get_context({
        **fields,
        "note": "unset fields are unmeasured — not 'use main' and not 'no requirements'",
    })
    assert local["gitops"]["base_branch"] == {"value": None, "source": "unmeasured"}

    unreachable = dumped_get_context({
        **fields,
        "control": "linked_unreachable",
        "note": "linked; the org could not be reached — do not treat unset fields as no process",
    })
    assert unreachable["gitops"]["base_branch"] == {"value": None, "source": "unmeasured"}
    assert unreachable["gitops"]["control"] == "linked_unreachable"


# ---- the metric (PRD-24 §9.3) -------------------------------------------------------------


class Session:
    def __init__(self, turns):
        self._turns = list(turns)
        self.messages: list[dict] = []
        self.calls = 0

    def run_turn(self, specs):
        turn = self._turns[min(self.calls, len(self._turns) - 1)]
        self.calls += 1
        return turn

    def add_results(self, results):
        pass


class Coord:
    def adopt(self, item_id): self.adopted = item_id
    def write_handoff(self, note, touchpoints=None): return {}
    def release(self): return {}


def _wants(name, **kw) -> ToolTurn:
    return ToolTurn(tool_calls=[ToolCall(id="c", name=name, input=kw)], wants_tools=True)


def test_the_metric_is_the_turn_the_work_started_on(wt):
    """Turns to first write, because latency is the constraint and the turn is the unit."""
    session = Session([
        _wants("read_file", path="README.md"),
        _wants("read_file", path="README.md"),
        _wants("write_file", path="a.py", content="x = 1\n"),
        # A SECOND write, later. Without it this test cannot tell "first" from "last", and a
        # guard that reassigned on every write would pass it.
        _wants("write_file", path="b.py", content="y = 2\n"),
        ToolTurn(text="DONE", wants_tools=False),
    ])

    outcome = loop.run(session, _toolset(wt), coordinator=Coord(), window=100_000, budget=9)

    assert outcome.turns_to_first_write == 3, "the FIRST write, not the most recent one"
    assert outcome.turns == 5, "total turns is reported alongside, not instead"


def test_a_run_that_never_wrote_reports_None_not_zero(wt):
    """THE LIE THIS AVOIDS. Averaging a never-wrote run in as `0` makes the worst possible
    run — forty turns of reading that changed nothing — look like the best one."""
    session = Session([_wants("read_file", path="README.md")])

    outcome = loop.run(session, _toolset(wt), coordinator=Coord(), window=100_000, budget=4)

    assert outcome.turns_to_first_write is None
    assert outcome.turns_to_first_write != 0


def test_the_metric_survives_a_give_up_so_a_stuck_run_can_still_be_read(wt):
    session = Session([
        _wants("write_file", path="a.py", content="x = 1\n"),
        _wants("read_file", path="README.md"),
    ])

    outcome = loop.run(session, _toolset(wt), coordinator=Coord(), window=100_000, budget=3)

    assert outcome.status == "stuck"
    assert outcome.turns_to_first_write == 1


def test_the_metric_is_not_a_count_of_graph_calls(wt):
    """PRD-24 §9.3, settled. Counting graph calls measures the MEANS: it would score a run
    that called `code_neighbors` three times above one that grepped once and got on with it,
    and it embeds its own conclusion — the tools we added cannot fail if the metric is how
    often they were used."""
    orientation = orient.build(_server(_listing(ORIENTATION_TOOLS)))
    grepper = Session([_wants("grep", pattern="claim"),
                       _wants("write_file", path="fast.py", content="x = 1\n"),
                       ToolTurn(text="DONE", wants_tools=False)])
    asker = Session([_wants("search_code", query="claim"), _wants("code_neighbors", query="c"),
                     _wants("get_context"),
                     _wants("write_file", path="slow.py", content="x = 1\n"),
                     ToolTurn(text="DONE", wants_tools=False)])

    fast = loop.run(grepper, _toolset(wt, orientation), coordinator=Coord(),
                    window=100_000, budget=9)
    slow = loop.run(asker, _toolset(wt, orientation), coordinator=Coord(),
                    window=100_000, budget=9)

    assert fast.turns_to_first_write < slow.turns_to_first_write, (
        "the run that started work sooner scores better, whichever tools it used"
    )


def test_the_metric_is_written_down_where_it_can_be_argued_with():
    """A metric that lives only in a docstring is one nobody can disagree with before the
    number is claimed."""
    doc = (Path(__file__).resolve().parents[2] / "docs" / "orientation-metric-prd24.md")

    # Whitespace-normalised: prose gets rewrapped, and a guard that fails when a sentence
    # moves across a line break is noise that teaches people to weaken it.
    text = " ".join(doc.read_text(encoding="utf-8").split())
    assert "turns_to_first_write" in text
    assert "not the arc's success metric" in text.lower()
    assert "allowed to fail" in text, "the walk must be allowed to disprove this"
    assert "obvious proxy is rejected" in text.lower(), "say what was NOT chosen, and why"


def _with_coordination():
    """A layer carrying the coordination WRITES as well as the reads, which is what S7 wires."""
    from gbagent.orient import COORDINATION_TOOLS
    return orient.build(_server(_listing([*ORIENTATION_TOOLS, *COORDINATION_TOOLS])),
                        extra=COORDINATION_TOOLS)


# ---- the completion guard (S7 walk finding) ------------------------------------------------


def test_moving_to_review_having_written_nothing_is_refused(wt):
    """THE FINDING OF THE S7 WALK, and the reason a walk exists.

    qwen3-coder:30b claimed a real item, ran the suite — which passed, because it had changed
    nothing — and moved the item to `review` with a `test` receipt reading "Ran all tests and
    verified the fix". `git diff` was empty. Seven turns and a false completion in the ledger.

    The server cannot catch this: it does not know worktrees exist, and an item arriving in
    review with evidence looks exactly like finished work. This agent owns the write tool.
    """
    orientation = _with_coordination()
    toolset = _toolset(wt, orientation)

    result = toolset.execute(ToolCall(id="c", name="update_item",
                                      input={"id": "GRPH-1", "status": "review",
                                             "evidence": [{"kind": "test", "detail": "all pass"}]}))

    assert result.is_error is True
    assert "not changed any file" in result.content
    assert orientation.calls == 0, "the call must not have reached the server at all"


def test_the_refusal_says_what_to_do_next(wt):
    """At 22-45 seconds a turn, a refusal the model cannot act on costs the run."""
    orientation = _with_coordination()

    result = _toolset(wt, orientation).execute(
        ToolCall(id="c", name="update_item", input={"id": "GRPH-1", "status": "review"}))

    for hint in ("write_file", "edit_file", "run_tests", "git_diff"):
        assert hint in result.content


def test_moving_to_review_after_writing_is_allowed(wt):
    """The control. Without it the guard above could be refusing every review move, which
    would be a different and equally broken agent."""
    orientation = _with_coordination()
    toolset = _toolset(wt, orientation)
    toolset.execute(ToolCall(id="1", name="write_file",
                             input={"path": "a.py", "content": "x = 1\n"}))

    result = toolset.execute(ToolCall(id="2", name="update_item",
                                      input={"id": "GRPH-1", "status": "review"}))

    assert result.is_error is False
    assert orientation.calls == 1


def test_moving_to_review_sends_the_files_this_run_wrote(wt):
    """P30 D10. The harness owns the measurement. A model that moves to review without
    naming touchpoints still writes what it actually changed; the server unions."""
    from gbagent.orient import COORDINATION_TOOLS
    calls: list = []
    orientation = orient.build(
        _server(_listing([*ORIENTATION_TOOLS, *COORDINATION_TOOLS], calls)),
        extra=COORDINATION_TOOLS,
    )
    toolset = _toolset(wt, orientation)
    toolset.execute(ToolCall(id="1", name="write_file",
                             input={"path": "a.py", "content": "x = 1\n"}))
    toolset.execute(ToolCall(id="2", name="update_item",
                             input={"id": "GRPH-1", "status": "review"}))

    update = next(c for c in calls if c.get("method") == "tools/call"
                  and c["params"]["name"] == "update_item")
    assert update["params"]["arguments"]["touchpoints"] == ["a.py"]


def test_empty_touchpoints_are_stripped_so_they_cannot_wipe_a_prediction(wt):
    """Zero files touched is not a write. Sending `[]` would otherwise replace
    declared paths and read as no collision."""
    from gbagent.orient import COORDINATION_TOOLS
    calls: list = []
    orientation = orient.build(
        _server(_listing([*ORIENTATION_TOOLS, *COORDINATION_TOOLS], calls)),
        extra=COORDINATION_TOOLS,
    )
    _toolset(wt, orientation).execute(ToolCall(
        id="c", name="update_item",
        input={"id": "GRPH-1", "blocker": "waiting", "touchpoints": []}))

    update = next(c for c in calls if c.get("method") == "tools/call"
                  and c["params"]["name"] == "update_item")
    assert "touchpoints" not in update["params"]["arguments"]


def test_the_model_cannot_invent_touchpoints_it_did_not_write(wt):
    """The client sends this reap's measured paths only. Guessed paths are not measured."""
    from gbagent.orient import COORDINATION_TOOLS
    calls: list = []
    orientation = orient.build(
        _server(_listing([*ORIENTATION_TOOLS, *COORDINATION_TOOLS], calls)),
        extra=COORDINATION_TOOLS,
    )
    _toolset(wt, orientation).execute(ToolCall(
        id="c", name="update_item",
        input={"id": "GRPH-1", "touchpoints": ["invented.py"]}))

    update = next(c for c in calls if c.get("method") == "tools/call"
                  and c["params"]["name"] == "update_item")
    assert "touchpoints" not in update["params"]["arguments"]


def test_the_guard_does_not_block_ordinary_updates(wt):
    """A note, a blocker, touchpoints — none of those claim the work is finished, and an agent
    that could not record a blocker until it had edited something would be worse."""
    orientation = _with_coordination()

    result = _toolset(wt, orientation).execute(ToolCall(
        id="c", name="update_item",
        input={"id": "GRPH-1", "blocker": "the endpoint is down"}))

    assert result.is_error is False


def test_the_guard_covers_done_as_well_as_review(wt):
    """`done` is the reviewer's word and the server clamps a worker at `review` anyway — but a
    guard that named only one of the two would be relying on that clamp to hold forever."""
    orientation = _with_coordination()

    result = _toolset(wt, orientation).execute(
        ToolCall(id="c", name="update_item", input={"id": "GRPH-1", "status": "done"}))

    assert result.is_error is True


# ---- the give-up path learns what the model claimed (S7 walk finding) ----------------------


def test_a_successful_claim_is_remembered():
    """FOUND BY THE S7 WALK. When the model claims its own work the harness was never told
    what it claimed, so the give-up path called `update_item(id="")`, the server refused, and
    the run exited 70 with the item stuck claimed until its lease expired.

    P30 D3: the advertised claim is `claim_cluster` (seed first).
    """
    orientation = _with_coordination()

    orientation.execute(ToolCall(id="c", name="claim_cluster", input={"wait_seconds": 0}))

    assert orientation.claimed_item == "GRPH-1", "the seed, not the neighbour"


def test_claim_next_is_not_advertised_to_a_fleet_child():
    """P30 D3. `claim_next` stays on the server for humans and solo sessions. Teaching it
    to a fleet child is how four overnight workers take items that share a directory.
    """
    from gbagent.orient import COORDINATION_TOOLS

    orientation = _with_coordination()

    assert "claim_cluster" in COORDINATION_TOOLS
    assert "claim_next" not in COORDINATION_TOOLS
    assert orientation.handles("claim_cluster")
    assert not orientation.handles("claim_next")


def test_cli_run_is_what_passes_coordination_tools_into_orientation():
    """THE CALL, not the constant (P30 D3 bounce).

    Every advertisement test feeds `extra=COORDINATION_TOOLS` into `orient.build` itself.
    Removing that argument from `cli._run` left those green — the model is then taught a
    name `Toolset.specs` does not have. Pin the production site.
    """
    import inspect

    from gbagent import cli
    from gbagent.orient import COORDINATION_TOOLS

    from gbagent.coord import MERGED_COORDINATION

    src = inspect.getsource(cli._run)
    # S6 (PRD-39 D-h): the production site passes the MERGED tuple — the worker's
    # coordination verbs plus the review verbs it owns since S3. Pinned by name so
    # swapping it for either half alone goes red here.
    assert "extra=MERGED_COORDINATION" in src, (
        "cli._run no longer passes MERGED_COORDINATION into orientation — a spawned "
        "fleet child will not advertise claim_cluster and claim_review"
    )
    assert set(COORDINATION_TOOLS) <= set(MERGED_COORDINATION)
    assert "claim_cluster" in MERGED_COORDINATION and "claim_review" in MERGED_COORDINATION
    assert "bounce" in MERGED_COORDINATION, "GRPH-778: the merged reviewer must be able to bounce"
    assert "claim_next" not in MERGED_COORDINATION


def test_an_empty_queue_leaves_nothing_claimed():
    """`claim_next` on an empty queue answers with no item, and remembering a phantom would
    send the handoff to a row that does not exist."""
    def handler(request: httpx.Request) -> httpx.Response:
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        if body["method"] == "tools/list":
            from gbagent.orient import COORDINATION_TOOLS
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
                "tools": _manifest([*ORIENTATION_TOOLS, *COORDINATION_TOOLS])}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                         "result": {"structuredContent": {"claimed": False}}})

    from gbagent.orient import COORDINATION_TOOLS
    orientation = orient.build(_server(handler), extra=COORDINATION_TOOLS)

    orientation.execute(ToolCall(id="c", name="claim_cluster", input={}))

    assert orientation.claimed_item is None


def test_the_give_up_path_adopts_the_claimed_item(wt):
    """The whole point: a run that claimed its own work can still write a handoff."""
    orientation = _with_coordination()
    toolset = _toolset(wt, orientation)
    toolset.execute(ToolCall(id="c", name="claim_cluster", input={}))
    coordinator = Coord()

    loop.run(Session([_wants("read_file", path="README.md")]), toolset,
             coordinator=coordinator, window=100_000, budget=1)

    assert coordinator.adopted == "GRPH-1"


def test_adopt_never_overrides_an_item_the_harness_was_given():
    """A coordinator constructed with `--item` is working that item, and a `claim_next` the
    model made anyway must not silently redirect the handoff to somewhere else."""
    from gbagent.coord import Coordinator

    c = Coordinator(client=None, item_id="GRPH-9")
    c.adopt("GRPH-1")

    assert c.item_id == "GRPH-9"


def test_a_handoff_with_no_item_at_all_says_so():
    """Rather than calling update_item with an empty id and reading the server's confusion."""
    from gbagent.coord import Coordinator, HandoffFailed

    with pytest.raises(HandoffFailed) as exc:
        Coordinator(client=None, item_id="").write_handoff("note")

    assert "nothing was claimed" in str(exc.value).lower()


def test_an_agent_id_the_model_made_up_is_overwritten_not_kept():
    """FOUND BY THE GRPH-506 TRACE, on turn 1 of a spawned run.

    `claim_next` came back "needs to know which agent is calling" because the model had
    supplied an agent_id of its own. It was truthy, so the fill-a-blank version left it alone,
    and the server saw a caller it could not identify. Two of twelve turns went on recovering
    from it.

    Identity is not a field a model gets an opinion about.
    """
    sent: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        if body["method"] == "tools/list":
            from gbagent.orient import COORDINATION_TOOLS
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
                "tools": [{"name": n, "description": n, "inputSchema": {
                    "type": "object", "properties": {"agent_id": {"type": "string"}}}}
                    for n in (*ORIENTATION_TOOLS, *COORDINATION_TOOLS)]}})
        sent.append(body["params"]["arguments"])
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                         "result": {"structuredContent": {"claimed": False}}})

    from gbagent.orient import COORDINATION_TOOLS
    orientation = orient.build(_server(handler), extra=COORDINATION_TOOLS, agent_id="GRPH-A99")

    orientation.execute(ToolCall(id="c", name="claim_cluster", input={"agent_id": "gbagent"}))

    assert sent[0]["agent_id"] == "GRPH-A99", "the model's guess must not survive"


def test_an_agent_with_no_identity_does_not_inject_an_empty_one():
    """The control. Overwriting with "" would turn every call into the same refusal, for the
    direct-invocation path that legitimately has no registered id."""
    sent: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        if body["method"] == "tools/list":
            from gbagent.orient import COORDINATION_TOOLS
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
                "tools": [{"name": n, "description": n, "inputSchema": {
                    "type": "object", "properties": {"agent_id": {"type": "string"}}}}
                    for n in (*ORIENTATION_TOOLS, *COORDINATION_TOOLS)]}})
        sent.append(body["params"]["arguments"])
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                         "result": {"structuredContent": {}}})

    from gbagent.orient import COORDINATION_TOOLS
    orientation = orient.build(_server(handler), extra=COORDINATION_TOOLS)

    orientation.execute(ToolCall(id="c", name="claim_cluster", input={"agent_id": "mine"}))

    assert sent[0]["agent_id"] == "mine", "nothing to substitute, so nothing is taken away"


# ---- the metric's RENDERING, not just its value (GRPH-533) ---------------------------------


def _line(first_write):
    """The summary line for a run whose first write landed on `first_write` (None = never)."""
    from gbagent.cli import _summary
    from gbagent.loop import Outcome

    outcome = Outcome(status="finished", exit_code=0, turns=40, text="", handoff="",
                      compactions=0, slowest_turn=1.0, turns_to_first_write=first_write)
    return _summary(outcome, graph_calls=2, beats=12)


def test_a_run_that_never_wrote_says_NEVER_and_never_says_turn_zero():
    """The value is `None` and four tests above pin that. This is the sentence a person
    reads, and it was pinned by nothing — rendering it as `{first or 0}` left Outcome
    carrying None, every value assertion holding, and the reader told "first write on turn 0".

    Zero is not a neutral wrong answer here: it is the BEST possible score. A run that read
    for forty turns and changed nothing would average in as instant productivity.
    """
    line = _line(None)

    assert "first write on turn NEVER" in line, line
    assert "first write on turn 0" not in line, (
        f"a run that never wrote is rendered as having written on turn 0: {line}"
    )


def test_a_run_that_did_write_reports_the_turn_rather_than_NEVER():
    """The control. Without it, hardcoding the word NEVER satisfies the test above and the
    metric stops distinguishing the two runs it exists to distinguish."""
    line = _line(3)

    assert "first write on turn 3" in line, line
    assert "NEVER" not in line, f"a run that wrote on turn 3 is rendered as NEVER: {line}"


def test_writing_on_turn_zero_is_still_reported_as_turn_zero():
    """`0` and `None` are different runs and must render differently. A fix that special-cased
    falsiness rather than `is None` would collapse them — and turn 0 is a real value, since
    `first_write` is assigned before the counter increments on a first-turn write.
    """
    assert "first write on turn 0" in _line(0), _line(0)
    assert "NEVER" not in _line(0)


def test_the_cli_actually_prints_the_summary_it_builds():
    """A helper nobody calls is indistinguishable from one that does not exist — the lesson
    GRPH-496 and GRPH-506 both landed after shipping correct code nothing invoked. This line
    was extracted from `_run` to make it testable, and extraction is exactly the move that
    can leave the original inline copy behind.
    """
    import inspect

    from gbagent import cli

    source = inspect.getsource(cli._run)
    assert "_summary(" in source, "_run no longer calls _summary — the extraction came undone"
    assert "first write on turn" not in source, (
        "_run builds its own summary line again; there are now two renderings that can drift"
    )
