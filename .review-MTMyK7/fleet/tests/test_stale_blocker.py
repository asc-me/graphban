"""A drain pass clears a blocker that names only done items (GRPH-1530).

The server clears one when the dependency reaches done. This pass is what sees
a blocker whose items were already done, and what leaves a person or a decision
alone. A client that cannot write does not pretend it checked.
"""
import ast
import inspect

import pytest

from gbfleet import item_cache
from gbfleet.client import ServerUnreachable, ToolFailed
from gbfleet.supervisor import (
    Wave, blocker_left_alone, clear_stale_blockers, removed_link_status,
    sync_cross_project_waits, watch_tick,
)
from gbfleet.until import (
    cross_project_covers, cross_project_hold, drain_link_status,
    note_cross_project_waits, note_removed_links, settle_removed_link,
)
from gbfleet.until_notices import Report


class _Client:
    def __init__(self, rows, details, *, allowed=None, links=None):
        self.allowed = allowed or frozenset({
            "search_items", "update_item", "get_item_details"})
        self.rows = rows
        self.details = details
        self.links = links
        self.updates = []

    def call(self, tool, **kwargs):
        if tool == "search_items":
            status = kwargs["status"]
            matched = [row for row in self.rows if row.get("status") == status]
            return {"results": matched, "has_more": False, "total": len(matched)}
        if tool == "get_item_details":
            return self.details[kwargs["id"]]
        if tool == "update_item":
            self.updates.append(kwargs)
            return {}
        if tool == "list_project_links":
            if self.links is None:
                raise AssertionError(tool)
            return self.links
        raise AssertionError(tool)


def test_a_blocker_that_names_only_a_done_item_is_cleared():
    client = _Client(
        rows=[{
            "id": "GRPH-1686",
            "status": "blocked",
            "blocker": "needs GRPH-1685's unready claim filter, not on main yet",
            "tags": [],
        }],
        details={"GRPH-1685": {"id": "GRPH-1685", "status": "done"}},
    )
    cleared = clear_stale_blockers(client)
    assert cleared == ["GRPH-1686"]
    assert client.updates == [{
        "id": "GRPH-1686",
        "blocker": "",
        "status": "next",
        "evidence": [{
            "kind": "note",
            "detail": "blocker cleared: GRPH-1685 done",
        }],
    }]


def test_a_next_item_keeps_its_status_when_the_blocker_clears():
    client = _Client(
        rows=[{
            "id": "GBC-78",
            "status": "next",
            "blocker": "needs GBC-77",
            "tags": [],
        }],
        details={"GBC-77": {"status": "done"}},
    )
    assert clear_stale_blockers(client) == ["GBC-78"]
    assert "status" not in client.updates[0]
    assert client.updates[0]["blocker"] == ""


def test_a_person_or_a_decision_or_an_open_dependency_is_left():
    client = _Client(
        rows=[
            {"id": "A", "status": "blocked", "blocker": "needs a person", "tags": []},
            {"id": "B", "status": "blocked", "blocker": "needs a decision", "tags": []},
            {"id": "C", "status": "next", "blocker": "needs GRPH-1", "tags": ["wait:decision"]},
            {"id": "D", "status": "blocked", "blocker": "needs GRPH-2", "tags": []},
            {"id": "E", "status": "next", "blocker": "needs the device-code API", "tags": []},
        ],
        details={
            "GRPH-1": {"status": "done"},
            "GRPH-2": {"status": "in_progress"},
        },
    )
    assert clear_stale_blockers(client) == []
    assert client.updates == []
    assert blocker_left_alone("needs a person", [])
    assert not blocker_left_alone("needs GRPH-1685's filter", [])


def test_a_client_that_cannot_write_does_not_read():
    client = _Client(rows=[], details={}, allowed=frozenset({"fleet_status"}))
    assert clear_stale_blockers(client) == []


def test_a_row_without_a_blocker_field_is_not_treated_as_clear():
    """A lean row omits `blocker`. That is 'not reported', not an empty blocker."""
    client = _Client(
        rows=[{"id": "GRPH-9", "status": "blocked", "tags": []}],
        details={},
    )
    assert clear_stale_blockers(client) == []


_OPEN_PR = "https://github.com/asc-me/graphban/pull/3254"
_OPENED = {
    "kind": "url",
    "detail": "draft PR opened by gbfleet for gb/wave-285",
    "url": _OPEN_PR,
}
_MERGED = {
    "kind": "url",
    "commit": "f82023a9abcd",
    "detail": "merged by gbfleet: squash of #3254 landed as f82023a9abcd",
    "url": _OPEN_PR,
}


def _blocked_on(dep_id, details):
    return _Client(
        rows=[{
            "id": "GRPH-2534",
            "status": "blocked",
            "blocker": f"merge_headings from {dep_id} is not on main",
            "tags": [],
        }],
        details={dep_id: details},
    )


def test_a_done_item_with_an_open_pr_does_not_clear_its_blocker():
    """Sign-off writes `done` before `--merge` lands the PR (GRPH-2572)."""
    client = _blocked_on("GRPH-2533", {
        "id": "GRPH-2533",
        "status": "done",
        "pr": {"url": _OPEN_PR},
        "evidence": [_OPENED],
    })
    assert clear_stale_blockers(client) == []
    assert client.updates == []


def test_the_blocker_clears_once_the_merge_receipt_is_recorded():
    """The first pass after the PR merges: the receipt is on the item, the open
    receipt is still there too, and the dependent moves to next."""
    client = _blocked_on("GRPH-2533", {
        "id": "GRPH-2533",
        "status": "done",
        "pr": _OPEN_PR,
        "evidence": [_OPENED, _MERGED],
    })
    assert clear_stale_blockers(client) == ["GRPH-2534"]
    assert client.updates[0]["status"] == "next"
    assert client.updates[0]["blocker"] == ""


def test_a_done_item_with_no_pr_is_still_cleared():
    """Closed by resolution, or merged outside the drain with nothing recorded."""
    client = _blocked_on("GRPH-2533", {
        "id": "GRPH-2533",
        "status": "done",
        "resolution": {"kind": "duplicate", "of": "GRPH-1"},
    })
    assert clear_stale_blockers(client) == ["GRPH-2534"]


def test_an_owner_close_on_the_base_clears_even_when_the_pr_url_remains():
    client = _blocked_on("GRPH-2533", {
        "id": "GRPH-2533",
        "status": "done",
        "github_url": _OPEN_PR,
        "evidence": [{
            "kind": "attestation",
            "adapter": "owner.close",
            "commit": "f82023a9abcd",
            "predicates": [{"name": "on_base", "passed": True}],
        }],
    })
    assert clear_stale_blockers(client) == ["GRPH-2534"]


def test_one_open_pr_among_done_items_keeps_the_blocker():
    client = _Client(
        rows=[{
            "id": "GRPH-2534",
            "status": "blocked",
            "blocker": "needs GRPH-2533 and GRPH-9",
            "tags": [],
        }],
        details={
            "GRPH-9": {"status": "done"},
            "GRPH-2533": {"status": "done", "evidence": [_OPENED]},
        },
    )
    assert clear_stale_blockers(client) == []
    assert client.updates == []


def test_watch_tick_calls_the_clear():
    """The sweep lives on the drain pass. Deleting the call leaves the function green."""
    tree = ast.parse(inspect.getsource(watch_tick))
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            names.append(node.func.id)
    assert "clear_stale_blockers" in names


class _Links:
    def __init__(self, allowed, payload):
        self.allowed = allowed
        self.payload = payload

    def call(self, tool, **kwargs):
        if tool != "list_project_links":
            raise AssertionError(tool)
        return self.payload


def test_a_gone_link_still_clears_a_done_blocker_and_says_so():
    client = _Client(
        rows=[{
            "id": "GRPH-1686",
            "status": "blocked",
            "blocker": "needs GRPH-1685's unready claim filter, not on main yet",
            "tags": [],
        }],
        details={"GRPH-1685": {"id": "GRPH-1685", "status": "done"}},
    )
    got = settle_removed_link(client, [{"filing": "the link from a to b is gone"}])
    assert got["cleared"] == ["GRPH-1686"]
    assert got["link_status"] == "the link is gone"
    assert client.updates[0]["blocker"] == ""


def test_not_reading_links_is_not_the_gone_sentence():
    assert drain_link_status(None) is None
    assert drain_link_status([]) == ""
    assert drain_link_status([{"filing": "open"}]) == ""
    assert removed_link_status({"id": "x"}) is None
    assert removed_link_status({"filing": "open"}) is None
    assert removed_link_status({"filing": ""}) is None
    assert removed_link_status("gone") is None


def test_a_dependency_hold_stays_when_the_named_item_is_only_done():
    """Done is not merged. Clearing that hold is GRPH-2579, and a gone link does not do it."""
    client = _Client(
        rows=[{
            "id": "GRPH-9",
            "status": "blocked",
            "blocker": "waiting on GRPH-8 [gbfleet dependency hold]",
            "tags": [],
        }],
        details={"GRPH-8": {"status": "done"}},
    )
    got = settle_removed_link(
        client, [{"filing": "the link from a to b is gone"}],
    )
    assert got["cleared"] == []
    assert client.updates == []
    assert got["link_status"] == "the link is gone"


def test_the_drain_reads_link_status_from_the_list_and_the_report_says_it():
    unread = Wave()
    note_removed_links(unread, _Links(frozenset(), {}))
    assert unread.link_status is None
    assert "link_status" not in Report(ok=True, reason="idle", exit=0, wave=unread).as_json()

    looked = Wave()
    note_removed_links(looked, _Links(
        frozenset({"list_project_links"}),
        {"results": [{"filing": "open"}]},
    ))
    assert looked.link_status == ""
    assert Report(ok=True, reason="idle", exit=0, wave=looked).as_json()["link_status"] == ""

    gone = Wave()
    note_removed_links(gone, _Links(
        frozenset({"list_project_links"}),
        {"results": [{"filing": "the link from a to b is gone"}]},
    ))
    assert gone.link_status == "the link is gone"
    assert Report(ok=True, reason="idle", exit=0, wave=gone).as_json()["link_status"] == (
        "the link is gone"
    )


def test_the_drain_reads_links_after_each_tick():
    """Deleting the call leaves `removed_link_status` green and the wave silent."""
    import gbfleet.until as until_mod

    for fn in (until_mod._drain_live, until_mod._loop):
        src = inspect.getsource(fn)
        assert "note_removed_links" in src
        assert src.index("watch_tick") < src.index("note_removed_links")


_WITH_LINKS = frozenset({
    "search_items", "update_item", "get_item_details", "list_project_links",
})
_LIVE = {"results": [{
    "from_project_id": "alpha",
    "to_project_id": "beta",
    "filing": "open",
    "direction": "out",
}]}
_HOLD = "waiting on GRPH-8 [gbfleet dependency hold]"
_MARK = "waiting on GRPH-8 [gbfleet cross-project wait]"


def _hold(dep, *, links, project="alpha", dep_project="beta"):
    return _Client(
        rows=[{
            "id": "GRPH-9",
            "status": "blocked",
            "project_id": project,
            "blocker": _HOLD,
            "tags": [],
        }],
        details={"GRPH-8": {"id": "GRPH-8", "status": "done",
                            "project_id": dep_project, **dep}},
        allowed=_WITH_LINKS,
        links=links,
    )


def test_a_linked_hold_stays_while_the_other_projects_pr_is_open():
    client = _hold({"pr": {"url": _OPEN_PR}, "evidence": [_OPENED]}, links=_LIVE)
    assert clear_stale_blockers(client) == []
    assert client.updates == []


def test_a_linked_hold_clears_on_the_first_pass_after_the_merge():
    """The other project's commit is never in this repo. Landed is the receipt."""
    client = _hold(
        {"pr": _OPEN_PR, "evidence": [_OPENED, _MERGED]}, links=_LIVE)
    assert clear_stale_blockers(client) == ["GRPH-9"]
    assert client.updates[0]["status"] == "next"
    assert client.updates[0]["blocker"] == ""
    assert client.updates[0]["evidence"][0]["detail"] == "blocker cleared: GRPH-8 landed"


def test_a_same_project_hold_stays_even_when_some_other_link_is_live():
    client = _hold(
        {"evidence": [_MERGED]}, links=_LIVE, dep_project="alpha")
    assert clear_stale_blockers(client) == []
    assert client.updates == []


def test_a_gone_link_does_not_clear_a_landed_hold():
    gone = {"results": [{
        "from_project_id": "alpha", "to_project_id": "beta",
        "filing": "the link from alpha to beta is gone", "direction": "out",
    }]}
    client = _hold({"evidence": [_MERGED]}, links=gone)
    got = settle_removed_link(client, gone["results"])
    assert got["cleared"] == []
    assert client.updates == []
    assert got["link_status"] == "the link is gone"


def test_an_unread_link_list_does_not_clear_a_landed_hold():
    """No `list_project_links` is not 'no links'. The hold stays."""
    client = _Client(
        rows=[{
            "id": "GRPH-9", "status": "blocked", "project_id": "alpha",
            "blocker": _HOLD, "tags": [],
        }],
        details={"GRPH-8": {
            "status": "done", "project_id": "beta", "evidence": [_MERGED],
        }},
    )
    assert clear_stale_blockers(client) == []
    assert client.updates == []


def test_the_cross_project_wait_mark_is_left_alone_by_the_clear():
    assert blocker_left_alone(_MARK, [])
    client = _Client(
        rows=[{"id": "GRPH-9", "status": "blocked", "blocker": _MARK, "tags": []}],
        details={"GRPH-8": {"status": "done"}},
    )
    assert clear_stale_blockers(client) == []


def test_sync_writes_the_wait_and_names_the_other_item():
    client = _Client(
        rows=[{"id": "GRPH-9", "status": "next", "blocker": "", "tags": []}],
        details={"GRPH-9": {"brief": {"cross_project_waits": ["GRPH-8"]}}},
    )
    sentences, other = sync_cross_project_waits(client)
    assert sentences == ["GRPH-9 waiting on GRPH-8"]
    assert other == []
    assert client.updates[0]["blocker"] == _MARK
    assert "GRPH-8" in client.updates[0]["evidence"][0]["detail"]


def test_sync_replaces_a_dependency_hold_and_leaves_a_person_blocker():
    held = _Client(
        rows=[{"id": "GRPH-9", "status": "blocked", "blocker": _HOLD, "tags": []}],
        details={"GRPH-9": {"brief": {"cross_project_waits": ["GRPH-8"]}}},
    )
    sentences, other = sync_cross_project_waits(held)
    assert sentences == ["GRPH-9 waiting on GRPH-8"] and other == []
    assert held.updates[0]["blocker"] == _MARK

    person = _Client(
        rows=[{"id": "GRPH-9", "status": "blocked", "blocker": "needs a person",
               "tags": []}],
        details={"GRPH-9": {"brief": {"cross_project_waits": ["GRPH-8"]}}},
    )
    sentences, other = sync_cross_project_waits(person)
    assert sentences == ["GRPH-9 waiting on GRPH-8"] and other == []
    assert person.updates == []


def test_sync_clears_the_mark_when_the_brief_says_the_wait_is_over():
    client = _Client(
        rows=[{"id": "GRPH-9", "status": "blocked", "blocker": _MARK, "tags": []}],
        details={"GRPH-9": {"brief": {"cross_project_waits": []}}},
    )
    sentences, other = sync_cross_project_waits(client)
    assert sentences == [] and other == []
    assert client.updates[0]["blocker"] == ""
    assert client.updates[0]["status"] == "next"
    assert client.updates[0]["evidence"][0]["detail"] == (
        "cross-project wait cleared on GRPH-9")


def test_a_brief_missing_the_field_writes_nothing():
    """One old brief is unread, not 'no waits'. Writes queued earlier are dropped."""
    client = _Client(
        rows=[
            {"id": "GRPH-9", "status": "next", "blocker": "", "tags": []},
            {"id": "GRPH-7", "status": "next", "blocker": "", "tags": []},
        ],
        details={
            "GRPH-9": {"brief": {"cross_project_waits": ["GRPH-8"]}},
            "GRPH-7": {"id": "GRPH-7", "brief": {"lane": "backend"}},
        },
    )
    assert sync_cross_project_waits(client) is None
    assert client.updates == []


def test_another_open_item_and_an_in_progress_item_are_not_only_a_wait():
    client = _Client(
        rows=[
            {"id": "GRPH-9", "status": "blocked", "blocker": "", "tags": []},
            {"id": "GRPH-7", "status": "next", "blocker": "", "tags": []},
            {"id": "GRPH-3", "status": "in_progress", "tags": []},
        ],
        details={
            "GRPH-9": {"brief": {"cross_project_waits": ["GRPH-8"]}},
            "GRPH-7": {"brief": {"cross_project_waits": []}},
        },
    )
    sentences, other = sync_cross_project_waits(client)
    assert sentences == ["GRPH-9 waiting on GRPH-8"]
    assert other == ["GRPH-7", "GRPH-3"]


def test_an_empty_board_was_looked_at():
    assert sync_cross_project_waits(_Client(rows=[], details={})) == ([], [])


def test_sync_does_not_read_when_it_cannot_write():
    client = _Client(rows=[{"id": "GRPH-9", "status": "next"}], details={},
                     allowed=frozenset({"fleet_status"}))
    assert sync_cross_project_waits(client) is None


def test_the_report_names_the_wait_and_omits_it_when_unread():
    unread = Wave()
    assert "cross_project_waits" not in Report(
        ok=True, reason="idle", exit=0, wave=unread).as_json()

    client = _Client(
        rows=[{"id": "GRPH-9", "status": "next", "blocker": _MARK, "tags": []}],
        details={"GRPH-9": {"brief": {"cross_project_waits": ["GRPH-8"]}}},
    )
    looked = Wave()
    note_cross_project_waits(looked, client)
    assert looked.cross_project_waits == ["GRPH-9 waiting on GRPH-8"]
    assert client.updates == []  # the mark already matches
    assert Report(ok=True, reason="idle", exit=0, wave=looked).as_json()[
        "cross_project_waits"] == ["GRPH-9 waiting on GRPH-8"]


def test_a_failed_read_leaves_the_previous_wait():
    class _Down:
        allowed = frozenset({"search_items", "update_item", "get_item_details"})

        def call(self, tool, **kwargs):
            raise ToolFailed(tool, "error", "down")

    wave = Wave()
    wave.cross_project_waits = ["GRPH-9 waiting on GRPH-8"]
    wave.cross_project_other = []
    note_cross_project_waits(wave, _Down())
    assert wave.cross_project_waits == ["GRPH-9 waiting on GRPH-8"]


def test_a_hold_is_only_a_board_of_waits_and_a_cover_names_every_item():
    wave = Wave()
    assert cross_project_hold(wave) is False
    wave.cross_project_waits = []
    wave.cross_project_other = []
    assert cross_project_hold(wave) is False
    wave.cross_project_waits = ["GRPH-9 waiting on GRPH-8"]
    assert cross_project_hold(wave) is True
    wave.cross_project_other = ["GRPH-7"]
    assert cross_project_hold(wave) is False
    wave.cross_project_other = []
    wave.delegate_refused = [{"id": "GRPH-9"}]
    assert cross_project_hold(wave) is False

    covered = Wave()
    covered.cross_project_waits = ["GRPH-9 waiting on GRPH-8"]
    assert cross_project_covers(covered, {"GRPH-9": "blocked"}) is True
    assert cross_project_covers(covered, {"GRPH-9": "blocked", "GRPH-7": "next"}) is False
    assert cross_project_covers(covered, {}) is False
    assert cross_project_covers(Wave(), {"GRPH-9": "blocked"}) is False


def test_the_loop_notes_the_wait_and_does_not_count_it_as_empty():
    """Deleting the call or the hold leaves the pure functions green and the drain idle."""
    import gbfleet.until as until_mod

    for fn in (until_mod._drain_live, until_mod._loop):
        src = inspect.getsource(fn)
        assert src.index("note_removed_links") < src.index("note_cross_project_waits")
    loop = inspect.getsource(until_mod._loop)
    assert loop.index("cross_project_hold") < loop.index("empty += 1")
    finish = inspect.getsource(until_mod._finish)
    assert "cross_project_covers" in finish
    assert 'reason = "waiting"' in finish


class _Asked(_Client):
    """Counts item reads, answers `not_found` as the server does, and holds the real cache
    on a clock the test moves."""

    def __init__(self, blocker, details):
        super().__init__(
            rows=[{"id": "GRPH-9", "status": "blocked", "blocker": blocker, "tags": []}],
            details=details)
        self.now = 0.0
        self.item_cache = item_cache.ItemCache(clock=lambda: self.now)
        self.asked = []

    def call(self, tool, **kwargs):
        if tool == "get_item_details":
            self.asked.append(kwargs["id"])
            got = self.details.get(kwargs["id"])
            if got is None:
                raise ToolFailed(tool, "not_found", f"no item {kwargs['id']}")
            if isinstance(got, Exception):
                raise got
        return super().call(tool, **kwargs)


@pytest.mark.parametrize("name", [
    "GRPH-P109", "PRD-P10", "GRPH-A137", "GRPH-L1", "GRPH-R31", "grph-p109"])
def test_a_name_that_is_not_an_item_is_never_asked_for(name):
    client = _Asked(f"needs {name} first", {})
    assert clear_stale_blockers(client) == []
    assert client.asked == []


def test_a_blocker_that_names_a_done_item_and_a_prd_stays():
    """Not asking about the PRD must not drop it from what the blocker waits on."""
    client = _Asked("needs GRPH-8 and GRPH-P109", {"GRPH-8": {"status": "done"}})
    assert clear_stale_blockers(client) == []
    assert client.updates == []


def test_a_blocker_that_names_only_done_items_is_read_and_cleared():
    client = _Asked("needs GRPH-8 and GRPH-7", {
        "GRPH-8": {"status": "done"},
        "GRPH-7": {"status": "done", "pr": _OPEN_PR, "evidence": [_OPENED, _MERGED]}})
    assert clear_stale_blockers(client) == ["GRPH-9"]
    assert client.asked == ["GRPH-8", "GRPH-7"]


def test_a_not_found_is_remembered_across_passes_for_a_bounded_time():
    """`PRD-10` could be item 10 of a project tagged PRD, so the server is asked, once."""
    client = _Asked("needs PRD-10", {})
    clear_stale_blockers(client)
    client.now = item_cache.ABSENT_S
    assert clear_stale_blockers(client) == []
    assert client.asked == ["PRD-10"]

    client.now = item_cache.ABSENT_S + 1
    client.details["PRD-10"] = {"status": "done"}  # filed, and finished, since
    assert clear_stale_blockers(client) == ["GRPH-9"]
    assert client.asked == ["PRD-10", "PRD-10"]


@pytest.mark.parametrize("failure", [
    ServerUnreachable("timed out"),
    ToolFailed("get_item_details", "internal", "safe to retry once"),
], ids=["timeout", "internal"])
def test_a_read_that_failed_another_way_is_asked_again_next_pass(failure):
    client = _Asked("needs GRPH-8", {"GRPH-8": failure})
    assert clear_stale_blockers(client) == []
    client.details["GRPH-8"] = {"status": "done"}
    assert clear_stale_blockers(client) == ["GRPH-9"]
    assert client.asked == ["GRPH-8", "GRPH-8"]


def test_a_not_found_is_kept_per_project():
    """One process drains several projects on one key, and shares the cache between them."""
    cache = item_cache.ItemCache()
    cache.note_absent("alpha", "PRD-10")
    assert cache.absent("alpha", "PRD-10")
    assert not cache.absent("beta", "PRD-10")


def test_a_real_client_remembers_the_not_found_the_server_sent():
    """Over the wire: the error code the client parses is the one the sweep keys on, and a
    second client on the same key shares the answer."""
    import json

    import httpx

    from gbfleet.client import Graphban

    asked = []

    def server(request):
        body = json.loads(request.content)
        name, args = body["params"]["name"], body["params"]["arguments"]
        if name == "get_item_details":
            asked.append(args["id"])
            result = {"isError": True, "structuredContent": {
                "error": {"code": "not_found", "message": "no such item"}}}
        else:
            rows = [{"id": "GRPH-9", "status": "blocked", "blocker": "needs PRD-10",
                     "tags": []}] if args.get("status") == "blocked" else []
            result = {"structuredContent": {
                "results": rows, "has_more": False, "total": len(rows)}}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    transport = httpx.MockTransport(server)
    for _ in range(2):
        client = Graphban(
            "http://box", "k", transport=transport, project_id="alpha",
            allowed=frozenset({"search_items", "update_item", "get_item_details"}))
        assert clear_stale_blockers(client) == []
    assert asked == ["PRD-10"]


# ---- GRPH-3485: the server refuses a new task with no type on its way to `next` -----------

_NO_TYPE = ("a task needs a type before it moves to next: set kind to one of "
            "feature, fix, performance, chore")


class _TypeChecking(_Client):
    """Answers a move to `next` as the server does for a new task with no type."""

    def __init__(self, *args, refusal=_NO_TYPE, **kwargs):
        super().__init__(*args, **kwargs)
        self.refusal = refusal
        self.sent = []

    def call(self, tool, **kwargs):
        if tool == "update_item":
            self.sent.append(kwargs)
            if kwargs.get("status") == "next":
                raise ToolFailed("update_item", "invalid", self.refusal)
        return super().call(tool, **kwargs)


def _stale(client_type=_TypeChecking, **kwargs):
    return client_type(
        rows=[{"id": "GRPH-1686", "status": "blocked", "blocker": "needs GRPH-1685",
               "tags": []}],
        details={"GRPH-1685": {"id": "GRPH-1685", "status": "done"}},
        **kwargs,
    )


def test_a_cleared_blocker_on_a_task_with_no_type_lands_in_backlog():
    """The pass cannot name a type. It clears the stale blocker and leaves the task in
    backlog; it does not stop, and it does not send a kind."""
    client = _stale()
    assert clear_stale_blockers(client) == ["GRPH-1686"]
    assert [w["status"] for w in client.sent] == ["next", "backlog"]
    assert len(client.updates) == 1
    landed = client.updates[0]
    assert (landed["status"], landed["blocker"]) == ("backlog", "")
    assert "kind" not in landed
    assert landed["evidence"][0]["detail"] == "blocker cleared: GRPH-1685 done"


def test_another_refusal_of_the_clear_is_still_raised():
    client = _stale(refusal="GRPH-1686 cannot move from blocked to next: its blocker waits")
    with pytest.raises(ToolFailed, match="its blocker waits"):
        clear_stale_blockers(client)
    assert [w["status"] for w in client.sent] == ["next"]
    assert client.updates == []


def test_the_cross_project_mark_clears_into_backlog_on_a_task_with_no_type():
    client = _TypeChecking(
        rows=[{"id": "GRPH-9", "status": "blocked", "blocker": _MARK, "tags": []}],
        details={"GRPH-9": {"brief": {"cross_project_waits": []}}},
    )
    sync_cross_project_waits(client)
    assert [w["status"] for w in client.sent] == ["next", "backlog"]
    assert (client.updates[0]["status"], client.updates[0]["blocker"]) == ("backlog", "")
