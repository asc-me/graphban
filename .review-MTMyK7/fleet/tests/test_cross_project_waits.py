"""A line or drain wait pass reads its scope once and does not brief (GRPH-2614).

The counting board records an id when it returns the row. A search that names
`line_id` or `scopes` returns only those items. A search that names neither
returns every open row, which is what a `--line` or `--drain` run used to do
by passing `prd=None`. Dropping `line_id` and `scopes` from
`_search_wait_batch` makes the line and drain tests see the outsiders. A
later client-side drop does not shrink this record. Dropping the `line`
branch of `wait_pass_kwargs` makes the kwargs test red, and deleting the
call from `_loop` or `_drain_live` makes the source test red.
"""
import inspect

from gbfleet.client import ToolFailed
from gbfleet.scheduler import Scope
from gbfleet.supervisor import (
    CROSS_PROJECT_WAIT, Wave, cross_project_wait_text, sync_cross_project_waits,
)
from gbfleet.until import _drain_live, _loop, note_cross_project_waits, wait_pass_kwargs


_OUTSIDERS = 40


class _Board:
    """The project: a few in-scope rows and many that a scoped pass must not read."""

    def __init__(self, rows, briefs=None):
        self.allowed = frozenset({"search_items", "update_item", "get_item_details"})
        self.rows = rows
        self.briefs = briefs or {}
        self.read: list[str] = []
        self.searches: list[dict] = []
        self.details: list[str] = []
        self.updates: list[dict] = []

    def call(self, tool, **kwargs):
        if tool == "search_items":
            self.searches.append(dict(kwargs))
            page = self._selected(kwargs)
            self.read.extend(str(row["id"]) for row in page)
            return {"results": page, "has_more": False, "total": len(page)}
        if tool == "get_item_details":
            self.details.append(kwargs["id"])
            return self.briefs[kwargs["id"]]
        if tool == "update_item":
            self.updates.append(kwargs)
            return {}
        raise AssertionError(tool)

    def _selected(self, kwargs) -> list[dict]:
        page = list(self.rows)
        if "status" in kwargs:
            page = [row for row in page if row.get("status") == kwargs["status"]]
        if "scopes" in kwargs:
            prds: set[str] = set()
            lines: set[str] = set()
            for scope in kwargs["scopes"] or []:
                kind = scope.get("kind")
                key = scope.get("scope") or scope.get("key")
                if kind == "prd":
                    prds.add(key)
                elif kind == "line":
                    lines.add(key)
            return [row for row in page
                    if row.get("prd_id") in prds or row.get("line_id") in lines]
        if kwargs.get("line_id"):
            return [row for row in page if row.get("line_id") == kwargs["line_id"]]
        if kwargs.get("prd_id"):
            return [row for row in page if row.get("prd_id") == kwargs["prd_id"]]
        return page


def _outsiders(n: int = _OUTSIDERS) -> list[dict]:
    rows = []
    for i in range(n):
        rows.append({
            "id": f"OUT-{i}",
            "status": "next" if i % 2 == 0 else "blocked",
            "prd_id": f"PRD-OTHER-{i % 5}" if i % 3 else None,
            "line_id": f"LINE-OTHER-{i % 4}" if i % 3 else None,
            "blocker": "",
            "tags": [],
            "cross_project_waits": [f"FAR-{i}"],
        })
    return rows


def _line_board():
    inside = [
        {"id": "WAIT", "status": "next", "line_id": "LINE-L", "prd_id": None,
         "blocker": "", "tags": [], "cross_project_waits": ["OTHER-1"]},
        {"id": "OPEN", "status": "blocked", "line_id": "LINE-L", "prd_id": None,
         "blocker": "", "tags": [], "cross_project_waits": []},
        {"id": "BUSY", "status": "in_progress", "line_id": "LINE-L", "prd_id": None,
         "blocker": "", "tags": [], "cross_project_waits": []},
    ]
    return _Board(inside + _outsiders()), inside


def test_a_line_run_reads_only_that_line_and_does_not_brief():
    board, inside = _line_board()
    sentences, other = sync_cross_project_waits(board, line="LINE-L")
    assert set(board.read) == {row["id"] for row in inside}
    assert len(board.read) == len(inside)
    assert board.details == []
    assert len(board.searches) == 1
    assert board.searches[0]["line_id"] == "LINE-L"
    assert board.searches[0]["cross_project_waits"] is True
    assert "status" not in board.searches[0]
    assert "scopes" not in board.searches[0]
    assert sentences == ["WAIT waiting on OTHER-1"]
    assert other == ["OPEN", "BUSY"]
    assert [row["id"] for row in board.updates] == ["WAIT"]
    assert board.updates[0]["blocker"] == cross_project_wait_text(["OTHER-1"])
    assert CROSS_PROJECT_WAIT in board.updates[0]["blocker"]
    assert all(not str(row["id"]).startswith("OUT-") for row in board.updates)


def test_a_drain_run_reads_only_the_record_scopes():
    inside = [
        {"id": "PRD-WAIT", "status": "next", "prd_id": "PRD-1", "line_id": None,
         "blocker": "", "tags": [], "cross_project_waits": ["OTHER-9"]},
        {"id": "LINE-BUSY", "status": "in_progress", "prd_id": None, "line_id": "LINE-1",
         "blocker": "", "tags": [], "cross_project_waits": []},
    ]
    scopes = [Scope(key="PRD-1", kind="prd"), Scope(key="LINE-1", kind="line")]
    board = _Board(inside + _outsiders())
    sentences, other = sync_cross_project_waits(board, scopes=scopes)
    assert set(board.read) == {"PRD-WAIT", "LINE-BUSY"}
    assert board.details == []
    assert len(board.searches) == 1
    assert board.searches[0]["scopes"] == [
        {"kind": "prd", "scope": "PRD-1"},
        {"kind": "line", "scope": "LINE-1"},
    ]
    assert board.searches[0]["cross_project_waits"] is True
    assert "line_id" not in board.searches[0]
    assert "prd_id" not in board.searches[0]
    assert sentences == ["PRD-WAIT waiting on OTHER-9"]
    assert other == ["LINE-BUSY"]
    assert [row["id"] for row in board.updates] == ["PRD-WAIT"]


def test_scopes_win_when_a_line_is_also_passed():
    """A drain record is the scope. The line argument is not a second filter."""
    row = {"id": "ON-LINE", "status": "next", "line_id": "LINE-A", "prd_id": None,
           "blocker": "", "tags": [], "cross_project_waits": []}
    other = {"id": "ON-OTHER", "status": "next", "line_id": "LINE-B", "prd_id": None,
             "blocker": "", "tags": [], "cross_project_waits": []}
    board = _Board([row, other])
    sync_cross_project_waits(board, line="LINE-B", scopes=[Scope(key="LINE-A", kind="line")])
    assert board.read == ["ON-LINE"]
    assert "line_id" not in board.searches[0]
    assert board.searches[0]["scopes"] == [{"kind": "line", "scope": "LINE-A"}]


def test_an_empty_drain_reads_nothing():
    board = _Board(_outsiders())
    assert sync_cross_project_waits(board, scopes=[]) == ([], [])
    assert board.searches == []
    assert board.read == []
    assert board.details == []
    assert board.updates == []


def test_a_scoped_row_missing_the_field_is_unread_and_does_not_brief():
    row = {"id": "QUIET", "status": "next", "line_id": "LINE-L", "prd_id": None,
           "blocker": "", "tags": []}
    board = _Board([row] + _outsiders())
    assert sync_cross_project_waits(board, line="LINE-L") is None
    assert board.read == ["QUIET"]
    assert board.details == []
    assert board.updates == []


def test_a_prd_run_still_briefs_only_that_prd():
    """`--prd` is the brief pass. It does not send the light-read flag."""
    rows = [
        {"id": "MINE", "status": "next", "prd_id": "PRD-1", "line_id": None,
         "blocker": "", "tags": []},
        {"id": "MINE-BUSY", "status": "in_progress", "prd_id": "PRD-1", "line_id": None,
         "blocker": "", "tags": []},
    ] + _outsiders()
    board = _Board(rows, briefs={"MINE": {"brief": {"cross_project_waits": ["OTHER-1"]}}})
    sentences, other = sync_cross_project_waits(board, prd="PRD-1")
    assert set(board.read) == {"MINE", "MINE-BUSY"}
    assert board.details == ["MINE"]
    assert sentences == ["MINE waiting on OTHER-1"]
    assert other == ["MINE-BUSY"]
    assert all("cross_project_waits" not in call for call in board.searches)
    assert all(call.get("prd_id") == "PRD-1" and "status" in call for call in board.searches)
    assert [row["id"] for row in board.updates] == ["MINE"]


def test_a_failed_scoped_read_leaves_the_previous_wait():
    class _Down:
        allowed = frozenset({"search_items", "update_item", "get_item_details"})

        def call(self, tool, **kwargs):
            raise ToolFailed(tool, "error", "down")

    wave = Wave()
    wave.cross_project_waits = ["WAIT waiting on OTHER-1"]
    wave.cross_project_other = []
    note_cross_project_waits(wave, _Down(), line="LINE-L")
    assert wave.cross_project_waits == ["WAIT waiting on OTHER-1"]


class _Drain:
    def __init__(self, scopes):
        self.scopes = scopes


def test_wait_pass_kwargs_names_the_run():
    drain = _Drain([Scope(key="PRD-1", kind="prd")])
    assert wait_pass_kwargs(prd="PRD-9", line="LINE-9", drain=drain) == {"scopes": drain.scopes}
    assert wait_pass_kwargs(prd="PRD-9", line="LINE-9", drain=_Drain([])) == {"scopes": []}
    assert wait_pass_kwargs(prd="PRD-9", line="LINE-9") == {"line": "LINE-9"}
    assert wait_pass_kwargs(prd="PRD-9") == {"prd": "PRD-9"}
    assert wait_pass_kwargs() == {"prd": None}


def test_the_loop_and_the_cap_exit_pass_the_run_scope():
    """Inlining `note_cross_project_waits(..., prd=prd)` leaves both green without this."""
    for fn in (_loop, _drain_live):
        src = inspect.getsource(fn)
        assert "wait_pass_kwargs" in src
        assert src.index("note_removed_links") < src.index("note_cross_project_waits")
