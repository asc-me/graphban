"""`search_items(merge_unrecorded=true)` and `branch` for the fleet merger (GRPH-3228).

The merger read every finished item of its line, evidence and all, to drop nearly all of
them. The first filter leaves the recorded merges on the server; the second is the read of
one branch. The receipt test runs as SQL, so this file is worth its Postgres shard.

Sabotage: make `_merge_recorded_clause` match on the detail alone, without the kind or the
commit, and a row that only carries the receipt's words disappears: a signed-off item that
would never be merged.
"""
import pytest

from app.db import SessionLocal
from app.models import BACKPORT_TAG, Item
from app.services import fleet as fleet_svc
from app.services import items as items_svc
from app.services import lines as lines_svc

from tests.test_search_wait_scope import _call, _key, _ok, _project

RECEIPT = {"kind": "url", "detail": "merged by gbfleet: squash of #1 landed as cccccccccccc",
           "url": "https://github.com/o/r/pull/1", "commit": "c" * 40}
QUOTED = '{"kind": "url", "detail": "merged by gbfleet: x", "commit": "cccc"}'

#: title -> (evidence, tags, backport, still the merger's work?)
ROWS = {
    "signed off": ([{"kind": "attestation", "commit": "a" * 40}], [], None, True),
    "no evidence": ([], [], None, True),
    "merged": ([{"kind": "note", "detail": "built"}, RECEIPT], [], None, False),
    "merged, emoji": ([{"kind": "note", "detail": "ok \U0001f600"}, RECEIPT], [], None, False),
    # Neither string can be decoded by Postgres; one such row must not fail the look.
    "merged, NUL": ([{"kind": "note", "detail": "a\x00b"}, RECEIPT], [], None, False),
    "merged, half a pair": ([{"kind": "note", "detail": "\ud83d"}, RECEIPT], [], None, False),
    "receipt without a commit": ([{**RECEIPT, "commit": ""}], [], None, True),
    "receipt text on a note": ([{**RECEIPT, "kind": "note"}], [], None, True),
    "note quoting a receipt": ([{"kind": "note", "detail": QUOTED}], [], None, True),
    "parts on separate entries": (
        [{"kind": "url", "detail": "PR", "commit": "c" * 40},
         {"kind": "note", "detail": RECEIPT["detail"]}], [], None, True),
    "uncovered merge": (
        [{"kind": "note", "detail": "merge skipped by gbfleet: #1: head moved"}], [], None, True),
    "entries that are not objects": (["text", None, 3], [], None, True),
    "evidence that is not a list": ({"kind": "url"}, [], None, True),
    "backport marked": ([RECEIPT], [BACKPORT_TAG], None, True),
    "backport open": ([RECEIPT], [BACKPORT_TAG], {"state": "pr_open"}, True),
    "backport on stable": ([RECEIPT], [BACKPORT_TAG], {"state": "on_stable"}, False),
}


@pytest.fixture()
def board(client, auth):
    proj = _project(client, auth, "Merge filter")
    with SessionLocal() as db:
        line = lines_svc.create_line(db, proj)
        for title, (evidence, tags, backport, _) in ROWS.items():
            it = items_svc.create_item(db, title=title, project_id=proj, status="next",
                                       kind="fix", line_id=line.id)
            it.status, it.evidence, it.tags, it.backport = "done", evidence, tags, backport
            it.branch = "gb/shared" if title in ("merged", "signed off") else "gb/shared-2"
        db.commit()
        return proj, _key(client, auth, proj), line.key


def _titles(page):
    return {r["title"] for r in page["results"]}


def test_only_items_with_merge_work_left_are_returned(client, board):
    _, key, line = board
    want = {title for title, row in ROWS.items() if row[3]}
    ask = {"status": "done", "line_id": line, "limit": 10_000}
    page = _ok(client, key, {**ask, "merge_unrecorded": True})
    assert _titles(page) == want and page["total"] == len(want)
    assert _titles(_ok(client, key, ask)) == set(ROWS)
    assert _titles(_ok(client, key, {**ask, "merge_unrecorded": False})) == set(ROWS)


def test_the_sql_agrees_with_the_receipt_the_bounce_gate_reads(board):
    """`merge_landed` is the Python reader of the same receipt: two answers would be two merges."""
    proj = board[0]
    with SessionLocal() as db:
        rows = db.query(Item).filter(Item.project_id == proj).all()
        landed = {i.title for i in rows
                  if isinstance(i.evidence, list) and fleet_svc.merge_landed(i)}
        clause = items_svc._merge_recorded_clause(db)
        assert {i.title for i in db.query(Item).filter(
            Item.project_id == proj, clause)} == landed


def test_branch_is_an_exact_match(client, board):
    _, key, _line = board
    page = _ok(client, key, {"status": "done", "branch": "gb/shared", "limit": 10_000})
    assert _titles(page) == {"merged", "signed off"}


@pytest.mark.parametrize("bad", [{"branch": " "}, {"branch": 3}, {"merge_unrecorded": "yes"}])
def test_a_value_that_cannot_filter_is_refused(client, board, bad):
    reply = _call(client, board[1], {"status": "done", **bad})
    assert reply["isError"] is True and next(iter(bad)) in str(reply)
