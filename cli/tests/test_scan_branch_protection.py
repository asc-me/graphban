"""GRPH-3188 (P152 S2) — `gban scan` asks the box to read branch protection.

The box holds the forge credential and writes the record (backend
`tests/test_branch_protection_scan.py` pins what it records). Here: the request is made only
when the repository cell is due, an older box that does not serve the reader gets a
`tool_missing` row (never clean), and `mcp_caller` routes the tool to the box's REST route.
"""
from __future__ import annotations

import pytest

from gban import codemap, scan, scan_branch_protection as sbp
from gban.client import Refused
from test_codemap import _git


@pytest.fixture()
def repo(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    (tmp_path / "README.md").write_text("hello\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "c1")
    return tmp_path


class Srv:
    def __init__(self, category, answer=None):
        self.category, self.answer = category, answer
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, tool, args, timeout=None):
        if tool == "get_context":
            return {"project_id": "p", "repo_url": None}
        if tool == "scans_due":
            return {"due": [{"component": "repo", "path": ".", "category": self.category}]}
        if tool == "scan_status":
            return {"scans": []}
        self.calls.append((tool, dict(args)))
        if tool == sbp.TOOL:
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer
        assert tool == "record_scan"
        return {}


def test_gban_scan_asks_the_box_once_at_the_repo_cell_when_branch_protection_is_due(repo):
    srv = Srv("branch_protection", {"result": "complete", "findings_recorded": 2})
    sha = codemap.head(repo)
    counts = scan.run_scan(repo, sha, srv, out=lambda _l: None)
    assert srv.calls == [(sbp.TOOL, {"scanned_sha": sha})]
    assert counts["recorded"] == 1 and counts["incomplete"] == 0


def test_an_incomplete_read_is_counted_and_its_reason_shown(repo):
    lines: list[str] = []
    srv = Srv("branch_protection", {"result": "incomplete", "reason": "no forge credential: x"})
    counts = scan.run_scan(repo, codemap.head(repo), srv, out=lines.append)
    assert counts["incomplete"] == 1
    assert any("incomplete: no forge credential: x" in ln for ln in lines)


def test_a_box_that_does_not_serve_the_reader_records_tool_missing_never_clean(repo):
    srv = Srv("branch_protection", sbp.NotServed("404"))
    sha = codemap.head(repo)
    counts = scan.run_scan(repo, sha, srv, out=lambda _l: None)
    tool, args = srv.calls[-1]
    assert tool == "record_scan"
    assert args["result"] == "tool_missing" and args["category"] == "branch_protection"
    assert args["path"] == "." and args["scanned_sha"] == sha and args["findings"] == []
    assert counts["tool_missing"] == 1


def test_gban_scan_does_not_ask_the_box_when_branch_protection_is_not_due(repo):
    srv = Srv("tests")
    scan.run_scan(repo, codemap.head(repo), srv)
    assert srv.calls == []


class FakeClient:
    def __init__(self, exc=None):
        self.exc, self.sent = exc, []

    def call(self, method, path, body=None, *, timeout=None):
        self.sent.append((method, path, body))
        if self.exc:
            raise self.exc
        return {"result": "complete"}


def test_mcp_caller_routes_the_tool_to_the_boxs_rest_route():
    client = FakeClient()
    out = codemap.mcp_caller(client, "proj")(sbp.TOOL, {"scanned_sha": "abc"})
    assert out == {"result": "complete"}
    assert client.sent == [("POST", "/api/platform/stack/branch-protection",
                            {"scanned_sha": "abc", "project_id": "proj"})]


@pytest.mark.parametrize("status", [404, 405])
def test_an_older_box_answering_404_or_405_is_not_served(status):
    call = codemap.mcp_caller(FakeClient(Refused(status, "Not Found", "")), "proj")
    with pytest.raises(sbp.NotServed):
        call(sbp.TOOL, {"scanned_sha": "abc"})


def test_any_other_refusal_is_a_failed_record_not_tool_missing():
    call = codemap.mcp_caller(FakeClient(Refused(403, "write access required", "")), "proj")
    with pytest.raises(codemap.MapError):
        call(sbp.TOOL, {"scanned_sha": "abc"})
