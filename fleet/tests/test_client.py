"""The supervisor's reach, made a set with a test in front of it.

PRD-22 §4. The authority table is prose, and prose is what stops binding when somebody
adds a convenient call. These tests are about two things: that the set is what the PRD
says it is, and that there is no second door around it.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import httpx
import pytest

from gbfleet.client import (
    ALLOWED_TOOLS,
    Graphban,
    NotPermitted,
    ObservationRefused,
    ProtocolError,
    ServerUnreachable,
    ToolFailed,
)

FLEET_SRC = Path(__file__).resolve().parents[1] / "src"

#: Calls PRD-22 §4 names under "May not", plus the ones a tired implementer would
#: reach for. Listed separately from `ALLOWED_TOOLS` so this test fails if a name ever
#: appears in both — an allowlist checked against itself proves nothing.
FORBIDDEN = [
    "mint_enrolment",  # may not mint a seat
    "assign_role",  # may not assign a role
    "claim_next",  # may not claim work
    "claim_cluster",
    "claim_review",
    "sign_off",  # may not sign off
    "bounce",  # may not bounce
    "submit_verdict",
    "register_agent",  # the CHILD registers itself, on its own seat
    "heartbeat",  # likewise
    "update_item",
    "create_item",
    "release_item",
]


def _reply(result: dict, id_: int = 1, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"jsonrpc": "2.0", "id": id_, "result": result})


def _ok(payload: dict) -> httpx.Response:
    return _reply(
        {"content": [{"type": "text", "text": json.dumps(payload)}], "structuredContent": payload}
    )


def _server(handler) -> Graphban:
    return Graphban("http://graphban.invalid", "gbk_test", transport=httpx.MockTransport(handler))


# --- the set --------------------------------------------------------------------


def test_the_permitted_set_is_exactly_this():
    """Pinned exactly, not checked for membership.

    A test that only asserts `sign_off not in ALLOWED_TOOLS` passes for every widening
    nobody thought to name. This one fails on any change, which makes widening the
    supervisor's reach a deliberate edit with a reviewer attached.
    """
    assert ALLOWED_TOOLS == frozenset({"fleet_status", "propose_allocation"})


def test_nothing_the_prd_forbids_is_permitted():
    overlap = sorted(set(FORBIDDEN) & ALLOWED_TOOLS)
    assert not overlap, f"PRD-22 §4 says the supervisor may not call {overlap}"


@pytest.mark.parametrize("tool", FORBIDDEN)
def test_a_forbidden_call_is_refused_before_it_leaves_the_process(tool: str):
    def never(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError(f"{tool} reached the network")

    with pytest.raises(NotPermitted) as exc:
        _server(never).call(tool, whatever=1)
    assert tool in str(exc.value)


def test_the_refusal_says_what_to_do_about_it():
    """A refusal a reader cannot act on gets worked around rather than considered."""
    with pytest.raises(NotPermitted) as exc:
        _server(lambda r: _ok({})).call("sign_off")
    message = str(exc.value)
    assert "ALLOWED_TOOLS" in message
    assert "fleet_status" in message and "propose_allocation" in message


# --- no second door ---------------------------------------------------------------


#: Every module permitted to open a socket, and the counterpart it may reach. Pinned by exact
#: equality below, so a third door fails a test rather than passing review.
#:
#: There are two because the distribution holds two programs. The supervisor talks to Graphban
#: holding a credential with authority, and every such call is checked against an allowlist.
#: `gbagent` (PRD-24 S3) talks to a model endpoint, which has authority over nothing: it cannot
#: claim work, sign off, or move an item. When `gbagent` needs Graphban it goes through
#: `client.py` like everything else, with a worker's allowlist rather than the supervisor's.
#:
#: The third (GRPH-3053) is not the supervisor at all. `outside_proxy.py` is the allow-list
#: proxy an outside review's container reaches the network through: it runs only inside its
#: own container, with no Graphban key, no model token and no seat in its environment, and
#: relays the reviewer's bytes to the named hosts. The supervisor imports its pure rules and
#: never serves it (`test_the_proxy_door_holds_no_credential_and_the_supervisor_never_serves_it`).
NETWORK_DOORS = {
    "gbfleet/client.py": "Graphban, through the checked allowlist",
    "gbagent/llm.py": "a local model endpoint, which holds no authority",
    "gbfleet/outside_proxy.py": "the hosts an outside review may reach, relayed from inside "
                                "the proxy container, which holds no credential",
}


def test_only_the_named_doors_make_requests():
    """The structural half of the guarantee.

    An allowlist is decoration if any other module can reach httpx directly, and that
    is a normal thing to do by accident — the supervisor already imports httpx, and a
    one-off `httpx.get` looks like the smallest possible change.
    """
    sources = sorted(FLEET_SRC.rglob("*.py"))
    # THE CONTROL, borrowed from `test_packaging.py`, which already does this correctly:
    # "no python sources under {FLEET_SRC} — this guard scanned nothing". This sweep did not,
    # and it is the one that decides which modules may reach the network at all. Measured:
    # pointing the walk at a directory with no sources left this file passing 31 tests, so an
    # allowlist guarded by nothing read exactly like an allowlist that held.
    assert sources, (
        f"no python sources under {FLEET_SRC} — this guard scanned nothing, and an egress "
        "allowlist that examined no modules cannot have found a violation")

    offenders: list[str] = []
    network_modules = ("httpx", "requests", "urllib", "http.client")
    for path in sources:
        if path.relative_to(FLEET_SRC).as_posix() in NETWORK_DOORS:
            continue
        text = path.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(text)):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                if any(name == bad or name.startswith(bad + ".")
                       for bad in network_modules):
                    offenders.append(
                        f"{path.relative_to(FLEET_SRC)}:{node.lineno}: "
                        f"imports {name}")
        for lineno, line in enumerate(text.splitlines(), 1):
            # GRPH-2551: the libraries above are not the only way out. A raw
            # `socket.create_connection` in `matrix.py` passed this sweep while being exactly
            # the third door it exists to refuse. The CALLS are matched, not the word:
            # `socket.gethostname()` and a comment about unix sockets open nothing.
            if re.search(r"\bsocket\.(?:socket|create_connection|create_server|socketpair)\s*\("
                         r"|\bfrom\s+socket\s+import\b|\basyncio\.open_connection\b", line):
                offenders.append(f"{path.relative_to(FLEET_SRC)}:{lineno}: {line.strip()}")
    assert not offenders, (
        "only these modules may talk to the network:\n"
        + "\n".join(f"  {k} -> {v}" for k, v in NETWORK_DOORS.items())
        + "\n\noffenders:\n"
        + "\n".join(offenders)
    )


def test_the_set_of_doors_is_exactly_three():
    """`not in NETWORK_DOORS` passes for every widening of NETWORK_DOORS, so the set itself is
    pinned. Adding a door should be an edit somebody has to explain, which is the same argument
    `ALLOWED_TOOLS` is pinned by exact equality above."""
    assert set(NETWORK_DOORS) == {"gbfleet/client.py", "gbagent/llm.py",
                                  "gbfleet/outside_proxy.py"}
    for door in NETWORK_DOORS:
        assert (FLEET_SRC / door).is_file(), f"{door} is named as a door but does not exist"


def test_the_model_door_cannot_reach_graphban():
    """What keeps the second door narrow.

    The Graphban allowlist would be worth nothing if the module exempted from the httpx guard
    could also post to `/api/mcp`. It talks to a model endpoint and nothing else, and this is
    the assertion rather than the docstring that says so.
    """
    source = (FLEET_SRC / "gbagent" / "llm.py").read_text(encoding="utf-8").lower()

    for forbidden in ("api/mcp", "x-api-key", "tools/call", "graphban.call"):
        assert forbidden not in source, (
            f"gbagent/llm.py mentions {forbidden!r} — the model door must not reach Graphban"
        )


def test_the_proxy_door_holds_no_credential_and_the_supervisor_never_serves_it():
    """What keeps the third door narrow (GRPH-3053).

    The proxy relays an outside reviewer's traffic from inside its own container. It must not
    be able to act on Graphban for itself: it imports nothing of gbfleet (so not the client,
    not a key), names no credential, and only the standard library. And the supervisor must
    never become a proxy: nothing else under `src` calls `serve_proxy`.
    """
    path = FLEET_SRC / "gbfleet" / "outside_proxy.py"
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = sorted(
        {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)
         for a in n.names}
        | {("." * n.level) + (n.module or "").split(".")[0] for n in ast.walk(tree)
           if isinstance(n, ast.ImportFrom)})
    assert imported == ["__future__", "ipaddress", "os", "socket", "sys", "threading", "typing"]
    for forbidden in ("api/mcp", "x-api-key", "tools/call", "api_key", "oauth", "enrolment",
                      "authorization"):
        assert forbidden not in source.lower(), (
            f"gbfleet/outside_proxy.py mentions {forbidden!r} — the proxy holds no credential")
    # The only environment it reads is its two allow lists.
    assert sorted(set(re.findall(r"GBFLEET_[A-Z_]+", source))) == [
        "GBFLEET_PROXY_ALLOW", "GBFLEET_PROXY_EXEMPT"]
    callers = [p.relative_to(FLEET_SRC).as_posix() for p in sorted(FLEET_SRC.rglob("*.py"))
               if p != path and re.search(r"\bserve_proxy\s*\(", p.read_text(encoding="utf-8"))]
    assert callers == [], f"the supervisor must never serve the proxy: {callers}"


#: Public methods that legitimately do NOT route through the allowlist-checked `call`.
#: Pinned by exact equality, so a second one is an edit somebody has to justify.
#:
#: `list_tools` fetches `tools/list`, and **listing is not calling**. The allowlist governs
#: what a credential may DO; the manifest is the same document every MCP client fetches at
#: connect, before it has a role at all (PRD-17 D-b — the manifest is not trimmed by role,
#: the call gate refuses instead). Routing it through `call` would mean putting a
#: pseudo-tool name in every allowlist to permit reading a public document.
#: `server_info` (GRPH-2522) is the MCP `initialize` handshake, on the same terms: every MCP
#: client sends it before it has a role, and it reads the box's name and CalVer, nothing more.
#: `post_attempt` (PRD-38 D3) posts telemetry to a REST route, which is not a tool and has no
#: entry in any tool allowlist to route through. `post_surface` posts skill and MCP *names*
#: to the Harness page, on the same terms. `post_observation` (GRPH-975) posts a fact about
#: a tree the supervisor cut — a base, a PR, a salvage, a withheld proposal — and raises
#: when that post is refused, which telemetry must not. All three are exempt from THIS
#: check and governed by `ALLOWED_PATHS`, pinned below, and the `_post` helper that refuses
#: anything else. An exemption with no replacement gate would be the second door this file
#: exists to prevent.
#: `get_grid` (GRPH-1862) is a read of one fixed path, GRID_PATH, with no path parameter.
#: `list_bench_results` (GRPH-1863) is the same: a GET of BENCH_RESULTS_PATH, no path parameter.
#: `bench_task_seat` (GRPH-1888) POSTs the fixed BENCH_SEAT_PATH through the checked `_post`;
#: the run and task go in the body, never the path.
#: `post_drain_notice` (GRPH-1912) POSTs the fixed DRAIN_NOTICES_PATH through the checked `_post`.
#: `post_unstick` (GRPH-2286) POSTs the fixed UNSTICK_PATH through the checked `_post`: the
#: `--on stuck` watcher's seat and Response Needed per drain and reason.
#: `post_merger_lease` (GRPH-2398) POSTs the fixed MERGER_LEASE_PATH through the checked `_post`:
#: a Merger asks for its drain's one merger lease before it lands a PR.
#: `post_cluster_lease` / `post_drain_host` (GRPH-2411) POST the fixed CLUSTER_LEASE_PATH and
#: DRAIN_HOST_PATH through the checked `_post`: a host leases a cluster of its drain, and
#: declares its capacity and the leases it still builds every cycle.
#: `post_github_token` (GRPH-2632) POSTs the fixed GITHUB_TOKEN_PATH through the checked
#: `_post`: a drain host asks the box for an installation token on its drain credential,
#: the supervisor's coordination with the box like `post_drain_host`, not an agent's act.
#: `post_gitlab_token` (GRPH-2862) is the same for GitLab: GITLAB_TOKEN_PATH, the holder's
#: token for the drain's GitLab repository.
#: `post_watcher_report` (GRPH-2342) POSTs the fixed WATCHER_REPORT_PATH through the checked
#: `_post`: one watcher cycle, so a silent watcher reads as not reporting, not as zero.
#: `read_bench_request` (GRPH-2263) is a GET of the fixed BENCH_REQUESTS_PATH, no path
#: parameter: it reads the open request so a closed bench can say why. It claims nothing.
#: `get_tier_map` (GRPH-2281) is a GET of the fixed TIER_MAP_PATH, no path parameter: it reads
#: each cell's availability so a bench or drain skips a row the box knows is unavailable.
#: `get_watcher_attempts` (GRPH-2288) is a GET of the fixed WATCHER_ATTEMPTS_PATH, no path
#: parameter: it reads one watcher's finished children for its spend cap. It claims nothing.
#: `get_spend_limits` (GRPH-2746) is a GET of the fixed SPEND_LIMITS_PATH, no path
#: parameter: the deployment and org ceilings, once a cycle. It claims nothing.
#: `get_unreported_qwen_attempts` (GRPH-2715) is a GET of the fixed QWEN_UNREPORTED_PATH,
#: no path parameter: qwen-code attempts whose token counts are still null. It claims nothing.
#: `get_cap_notice` (GRPH-2289) is a GET of the fixed DRAIN_NOTICES_PATH + "/latest": it reads
#: one watcher's own last cap notice so it posts once per stretch over the cap. Claims nothing.
#: `get_paused_watchers` (GRPH-2292) is a GET of the fixed /api/fleet/watchers/paused: it reads
#: which watchers a person paused, once per cycle. Claims nothing.
#: `mint_review_seat_key` (GRPH-3053) POSTs to FLEET_KEYS_PATH, which is NOT in `ALLOWED_PATHS`:
#: `_post` admits that path only for a body that names one review-only seat and one item
#: (`_is_review_seat_key_mint`), so the client can ask for the key an outside reviewer's
#: container holds and for no wider key; a reply not bound to that seat is dropped.
#: `mint_arbiter_key` (GRPH-3110) POSTs to FLEET_KEYS_PATH like `mint_review_seat_key`, admitted
#: only for a body naming one review-only seat and one question (`_is_arbiter_key_mint`); a reply
#: not bound to that seat is dropped. `get_arbiter` GETs /api/projects/<project>/arbiter (the
#: switch and the questions wanted) and `post_arbiter_try` POSTs its /tries through the checked
#: `_post` (`_is_arbiter_try`): the ruling-wanted watcher's own reads and records. Claim nothing.
#: `get_arbiter_wanted`, `post_arbiter_start`, `post_arbiter_server_try` and `put_arbiter_watcher`
#: (GRPH-3431) call the whole-server arbiter's four routes with the watcher key, which reaches
#: those and nothing else. Claim nothing.
#: `mint_spec_review_key` (GRPH-3468) POSTs to FLEET_KEYS_PATH, admitted only for a body naming one
#: review-only seat and one spec (`_is_spec_review_key_mint`); `get_spec_reviews_waiting` GETs the
#: specs waiting for a review. Claim nothing.
#: `post_seat_launch` (GRPH-3117) POSTs the fixed SEAT_LAUNCHES_PATH through the checked `_post`:
#: the vendor, model and tier about to run on a seat this key minted.
#: `get_contributions` GETs /api/projects/<project>/contributions with the watcher key and
#: `post_target_report` POSTs its /target-report through the checked `_post` by path shape
#: (GRPH-3556): the target's read outcome and time, never the GitHub login.
#: `post_look_report` POSTs its /look-report the same way (GRPH-3720): the last look's fixed
#: fields only, never Git output, file contents or the login.
#: `get_sent_files` and `post_update_problem` (GRPH-3563) read the sent file versions and
#: report an update that needs work, POSTing through the checked `_post` by path shape.
#: `get_contribution_requests` and `post_contribution_preview` (GRPH-3566) read pending
#: picks and report the prepared branch and preview, POSTing through `_post` by path shape.
#: `post_contribution_opened` and `post_contribution_opening_problem` (GRPH-3567) report the
#: opened target PR or why opening it failed, through the same checked path shape.
NOT_TOOL_CALLS = {"get_cap_notice", "get_paused_watchers", "get_tier_map", "get_watcher_attempts", "get_spend_limits", "get_unreported_qwen_attempts", "list_tools", "server_info", "post_attempt", "post_seat_launch", "post_surface", "post_observation", "get_grid",
                 "get_suite", "adopt_suite", "open_bench_run", "post_bench_result",
                 "list_bench_results", "list_sendback_pairs", "bench_task_seat", "post_drain_notice", "post_model_inventory",
                 "post_unstick", "post_watcher_report", "post_merger_lease", "post_cluster_lease", "post_drain_host", "post_drain_cycle", "post_github_token", "post_gitlab_token", "claim_bench_request", "bench_request_heartbeat",
                 "bench_request_progress", "claim_bench_task", "bench_task_heartbeat",
                 "bench_task_outcome", "read_bench_request", "mint_review_seat_key",
                 "mint_arbiter_key", "mint_spec_review_key", "get_spec_reviews_waiting", "mint_build_key", "get_arbiter", "post_arbiter_try", "get_arbiter_wanted",
                 "post_arbiter_start", "post_arbiter_server_try", "put_arbiter_watcher",
                 "get_arbiter_turns", "post_arbiter_turn_start", "post_arbiter_turn_try",
                 "get_contributions", "post_target_report", "post_look_report",
                 "get_sent_files", "post_update_problem",
                 "get_contribution_requests", "post_contribution_preview",
                 "post_contribution_failure", "post_contribution_opened",
                 "post_contribution_opening_problem"}


def test_every_named_helper_goes_through_the_checked_call():
    """The other way round the allowlist: a helper that built its own request would be
    unchecked while looking exactly like the ones that are not."""
    source = (FLEET_SRC / "gbfleet" / "client.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    cls = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "Graphban")

    helpers = [
        n
        for n in cls.body
        if isinstance(n, ast.FunctionDef)
        and not n.name.startswith("_")
        # `endpoint` and `item_cache` are properties that reach no server.
        and n.name not in {"call", "close", "endpoint", "item_cache"} | NOT_TOOL_CALLS
    ]
    assert helpers, "no helpers found — this test would pass vacuously"

    for helper in helpers:
        calls = [
            n.func.attr
            for n in ast.walk(helper)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        ]
        assert "call" in calls, f"{helper.name} does not route through call()"
        assert "post" not in calls, f"{helper.name} makes its own request"


def test_the_exemptions_from_the_allowlist_are_pinned():
    """`not in NOT_TOOL_CALLS` passes for every widening of NOT_TOOL_CALLS, so the set is
    pinned. The next method that skips the check should be an edit with a reason attached."""
    assert NOT_TOOL_CALLS == {"get_cap_notice", "get_paused_watchers", "get_tier_map", "get_watcher_attempts", "get_spend_limits", "get_unreported_qwen_attempts", "list_tools", "server_info", "post_attempt", "post_seat_launch", "post_surface", "post_observation",
                              "get_grid", "get_suite", "adopt_suite", "open_bench_run",
                              "post_bench_result", "list_bench_results", "list_sendback_pairs", "bench_task_seat",
                              "post_drain_notice", "post_model_inventory", "post_unstick",
                              "post_watcher_report", "post_merger_lease",
                              "post_cluster_lease", "post_drain_host", "post_drain_cycle",
                              "post_github_token", "post_gitlab_token",
                              "claim_bench_request",
                              "bench_request_heartbeat", "bench_request_progress",
                              "claim_bench_task", "bench_task_heartbeat", "bench_task_outcome",
                              "read_bench_request", "mint_review_seat_key",
                              "mint_arbiter_key", "mint_spec_review_key", "get_spec_reviews_waiting", "mint_build_key", "get_arbiter", "post_arbiter_try", "get_arbiter_wanted",
                 "post_arbiter_start", "post_arbiter_server_try", "put_arbiter_watcher",
                 "get_arbiter_turns", "post_arbiter_turn_start", "post_arbiter_turn_try",
                 "get_contributions", "post_target_report", "post_look_report",
                 "get_sent_files", "post_update_problem",
                 "get_contribution_requests", "post_contribution_preview",
                 "post_contribution_failure", "post_contribution_opened",
                 "post_contribution_opening_problem"}


def test_the_rest_surface_is_pinned_and_every_post_is_checked_against_it():
    """The replacement gate for the REST exemptions.

    A credential with authority reaches `/api/mcp` and the REST paths on one connection
    pool. The tool allowlist governs `/api/mcp` and says nothing about anything else, so
    the paths get an allowlist of their own — pinned by exact equality here for the same
    reason the tool set is, and enforced in `_post` rather than trusted to callers.
    """
    from gbfleet.client import ALLOWED_PATHS, ATTEMPTS_PATH, OBSERVATIONS_PATH, SURFACE_PATH

    assert ALLOWED_PATHS == {
        "/api/fleet/attempts", "/api/fleet/seat-launches", "/api/fleet/observations", "/api/harness/surface",
        "/api/bench/suite/adopt", "/api/bench/runs", "/api/bench/results",
        "/api/bench/seat", "/api/fleet/drain-notices", "/api/fleet/model-inventory",
        "/api/fleet/unstick", "/api/fleet/watchers/report", "/api/fleet/merger-lease",
        "/api/fleet/cluster-lease", "/api/fleet/drain-host",
        "/api/fleet/drain-cycle", "/api/fleet/github-token", "/api/fleet/gitlab-token",
            "/api/bench/requests/claim",
            "/api/bench/requests/claim-task",
    }
    assert ATTEMPTS_PATH in ALLOWED_PATHS
    assert SURFACE_PATH in ALLOWED_PATHS
    assert OBSERVATIONS_PATH in ALLOWED_PATHS

    source = (FLEET_SRC / "gbfleet" / "client.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    cls = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "Graphban")
    posts = [n for n in cls.body if isinstance(n, ast.FunctionDef)
             and any(isinstance(c, ast.Call) and (
                         (isinstance(c.func, ast.Attribute) and c.func.attr == "post")
                         # GRPH-1179: `_rpc` posts through the total-deadline helper.
                         or (isinstance(c.func, ast.Name) and c.func.id == "_post_within"))
                     for c in ast.walk(n))]
    # ...and that helper is the one place a module-level function opens the stream.
    streams = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)
               and any(isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                       and c.func.attr == "stream" for c in ast.walk(n))]
    assert streams == ["_post_within"], streams
    # `_rpc` is the MCP endpoint, governed by `ALLOWED_TOOLS`; `_post` is everything else,
    # governed by `ALLOWED_PATHS`. Two POSTing methods, two gates, and no third.
    assert sorted(n.name for n in posts) == ["_post", "_rpc"], (
        "every method that issues an httpx POST must be one of the two gated ones")

    server = _server(lambda r: httpx.Response(200, json={"ok": True}))
    with pytest.raises(NotPermitted):
        server._post("/api/items", {}, timeout=1.0)
    # GRPH-3053: the key route is not in the set. It is reachable for one body shape only —
    # a key bound to one review seat and one item — and an ordinary wave key is refused.
    with pytest.raises(NotPermitted):
        server._post("/api/fleet/keys", {"project_id": "p", "role": "planner", "wave": "w"},
                     timeout=1.0)


def test_sent_files_restore_git_paths_for_conflict_lookup():
    files = {r"bad\xff": ["a" * 40], r"bad\\xff": ["b" * 40], "café": ["c" * 40]}
    server = _server(lambda request: httpx.Response(200, json={"files": files}))
    assert server.get_sent_files(repo="github.com/acme/app") == {
        "bad\udcff": ["a" * 40], r"bad\xff": ["b" * 40], "café": ["c" * 40],
    }


def test_a_telemetry_post_that_cannot_land_returns_none_rather_than_raising():
    """D3: the supervisor posts this beside real work, twice per child. A measurement that
    could fail a spawn would be a worse bargain than having no measurement."""
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="down")

    assert _server(refuse).post_attempt(enrolment_code="ENR-1", winner="gbagent:") is None

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    assert _server(unreachable).post_attempt(enrolment_code="ENR-1") is None


def test_an_observation_posts_to_its_route_and_a_refusal_raises():
    """GRPH-975. Telemetry returns None. A base that did not land must not look like one
    that did — the wave logs the status, and the test that drives the real client fails
    if this method swallows it.

    Sabotage: drop `strict=True` on `post_observation` and this raises nothing.
    """
    seen: dict = {}

    def ok(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"item_id": "GRPH-1", "kind": "cut_from", "recorded": True})

    got = _server(ok).post_observation(
        item_id="GRPH-1", kind="cut_from", branch="gb/x", base="a" * 40, url=None)
    assert seen["path"] == "/api/fleet/observations"
    assert seen["body"]["kind"] == "cut_from" and "url" not in seen["body"]
    assert got["recorded"] is True

    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="not a supervisor wave key")

    with pytest.raises(ObservationRefused, match="403"):
        _server(refuse).post_observation(item_id="GRPH-1", kind="cut_from", branch="gb/x")

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    with pytest.raises(ObservationRefused, match="no route"):
        _server(down).post_observation(item_id="GRPH-1", kind="cut_from")


def test_a_telemetry_post_sends_only_what_it_knows():
    """A null is not a value here. Sending `turns_used: None` would have the server store a
    null over something a previous post got right — which its merge rule forbids, but the
    client should not be asking."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": "at_1"})

    reply = _server(handler).post_attempt(enrolment_id="enr_1", turns_used=None,
                                          wall_seconds=12, adapter="gbagent")
    assert reply == {"id": "at_1"}
    assert seen["path"] == "/api/fleet/attempts"
    assert seen["body"] == {"enrolment_id": "enr_1", "wall_seconds": 12, "adapter": "gbagent"}


def test_listing_the_manifest_cannot_invoke_anything():
    """The reason the exemption is safe. `tools/list` takes no tool name, so there is no
    argument through which it could become a call — this asserts that rather than trusting
    the method name."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": seen["id"],
                                         "result": {"tools": [{"name": "search_code"}]}})

    tools = _server(handler).list_tools()

    assert seen["method"] == "tools/list"
    assert seen["params"] == {}, "no name, no arguments, nothing to invoke"
    assert [t["name"] for t in tools] == ["search_code"]


def test_a_manifest_reply_without_tools_is_empty_rather_than_a_crash():
    """A server that answers something unexpected must not take down a run before it starts;
    `orient.build` is what decides an empty manifest is fatal, and it says so by name."""
    empty = _server(lambda r: httpx.Response(
        200, json={"jsonrpc": "2.0", "id": 1, "result": {}}))

    assert empty.list_tools() == []


def test_the_helpers_cover_the_permitted_set():
    """If a permitted tool has no helper, call sites reach for `call` with a string —
    and a string is what the next widening will be spelled with."""
    named = {n for n in dir(Graphban) if not n.startswith("_")}
    assert ALLOWED_TOOLS <= named


# --- the wire -------------------------------------------------------------------


def test_a_permitted_call_reaches_the_server_in_the_expected_shape():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("X-API-Key")
        seen["body"] = json.loads(request.content)
        return _ok({"agents": [], "idle": True})

    result = _server(handler).fleet_status(project_id="agentledger")

    assert result == {"agents": [], "idle": True}
    assert seen["url"] == "http://graphban.invalid/api/mcp"
    assert seen["key"] == "gbk_test"
    assert seen["body"]["method"] == "tools/call"
    assert seen["body"]["params"] == {
        "name": "fleet_status",
        # The roster view is this client's default (GRPH-2791): see test_light_reads.py.
        "arguments": {"project_id": "agentledger", "view": "roster"},
    }


def test_a_tool_error_is_not_a_transport_failure():
    """D-a and D-i both turn on this distinction. `isError` means the server is fine
    and answered; treating it as unreachable would stop the supervisor spawning over a
    bad argument."""

    def handler(request: httpx.Request) -> httpx.Response:
        return _reply(
            {
                "content": [{"type": "text", "text": "no_such_project: nope"}],
                "structuredContent": {
                    "error": {"code": "no_such_project", "message": "nope", "hint": "check the id"}
                },
                "isError": True,
            }
        )

    with pytest.raises(ToolFailed) as exc:
        _server(handler).fleet_status()
    assert exc.value.code == "no_such_project"
    assert "check the id" in str(exc.value)
    assert not isinstance(exc.value, ServerUnreachable)


def test_a_connection_failure_is_unreachable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    with pytest.raises(ServerUnreachable):
        _server(handler).fleet_status()


def test_a_server_error_is_unreachable_and_a_client_error_is_not():
    """A 5xx is the server failing to answer — retrying is right and spawning is not.
    A 4xx is an answer: a bad credential does not become true by waiting, and treating
    it as a partition would make the supervisor sit quietly forever."""
    with pytest.raises(ServerUnreachable):
        _server(lambda r: httpx.Response(503, text="down")).fleet_status()

    with pytest.raises(ProtocolError) as exc:
        _server(lambda r: httpx.Response(401, text="invalid api key")).fleet_status()
    assert "401" in str(exc.value)


def test_a_reply_to_a_different_request_is_refused():
    """Cheap, and the failure it prevents is a supervisor acting on somebody else's
    answer — from a proxy, a cache, or a retry that overtook itself."""
    with pytest.raises(ProtocolError) as exc:
        _server(lambda r: _reply({"structuredContent": {}}, id_=999)).fleet_status()
    assert "999" in str(exc.value)


def test_a_jsonrpc_error_is_reported_as_one():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "no such tool"}},
        )

    with pytest.raises(ProtocolError) as exc:
        _server(handler).fleet_status()
    assert "no such tool" in str(exc.value)


def test_a_reply_with_no_structured_content_is_refused_rather_than_guessed():
    """The text block is a JSON-in-a-string mirror kept for back-compat. Parsing it
    would work today and silently diverge the moment the two stop agreeing."""
    with pytest.raises(ProtocolError):
        _server(lambda r: _reply({"content": [{"type": "text", "text": '{"a": 1}'}]})).fleet_status()


def test_bench_task_outcome_sends_baseline_id_only_when_given():
    """GRPH-2269: the record a task posted into goes on the outcome; an empty one is omitted,
    so the server leaves the pair's baseline as it was."""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={})

    client = Graphban("http://graphban.invalid", "gbk_test",
                      transport=httpx.MockTransport(handler), project_id="P")
    client.bench_task_outcome("r1", "GRPH-A9", "anthropic", "sonnet", "t1", "check_green",
                              baseline_id="bnb_abc")
    client.bench_task_outcome("r1", "GRPH-A9", "anthropic", "sonnet", "t2", "harness_error")
    assert bodies[0]["baseline_id"] == "bnb_abc"
    assert "baseline_id" not in bodies[1]


def test_opened_report_sends_the_approved_preview_id():
    seen = []

    def handler(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"status": "opened"})

    client = Graphban("http://graphban.invalid", "gbk_test", transport=httpx.MockTransport(handler))
    client.post_contribution_opened(
        project_id="core", request_id="req123", repo="github.com/acme/fork",
        preview_id="a" * 64, pr_number=7, pr_url="https://github.com/upstream/project/pull/7",
    )
    assert seen == [("/api/projects/core/contributions/requests/req123/opened", {
        "repo": "github.com/acme/fork", "preview_id": "a" * 64, "pr_number": 7,
        "pr_url": "https://github.com/upstream/project/pull/7",
    })]


def test_post_model_inventory_goes_to_its_own_permitted_path():
    seen = []

    def handler(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"stored": True})

    c = Graphban("http://graphban.invalid", "gbk_test", transport=httpx.MockTransport(handler))
    c.post_model_inventory(project_id="P", machine="m", harness="agy", models=None,
                           asked_at="2026-12-07T10:00:00+00:00")
    assert seen[0][0] == "/api/fleet/model-inventory"
    assert "models" not in seen[0][1]
