"""GRPH-2479 — a CI run is not attested on an item whose branch history it is not in.

Two drains in separate clones both cut `gb/wave-216`. One pushed (GRPH-2463). Its CI runs
were recorded on GRPH-2455 too: `items_on_branch` matched on the branch NAME, and both
items carried it. GRPH-2455's commits were never on the remote.

Every test here runs `scripts/attest_ci.py` against a real git repository in a temp dir.

Sabotage (a): make `attest_ci.on_another_history` return "". The incident test, the
unfetched-commit test and both `main` tests fail.
Sabotage (b): drop `commit=args.commit` from the `items_on_branch` call in
`attest_ci.main` — the function is correct and nobody asks it. Both `main` tests fail
and every direct test stays green, which is why they exist.
Sabotage (c): make `carries` answer False where it answers None (a checkout that cannot
read the attested commit, or a shallow one). The two "could not compare" tests fail.
Sabotage (d): drop `commit=args.head` from the call in `scan_ci.main`:
`test_a_scan_is_not_attached_through_a_shared_branch_name` fails.
"""
from __future__ import annotations

import http.client
import io
import json
import pathlib
import subprocess
import sys
import urllib.error

import pytest

from app.services import items as items_svc

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "scripts"))
import attest_ci  # noqa: E402
import scan_ci  # noqa: E402

BRANCH = "gb/wave-216"
OURS, THEIRS = "GRPH-2455", "GRPH-2463"


def _git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


def _commit(repo: pathlib.Path, name: str, subject: str) -> str:
    (repo / name).write_text(subject + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", subject)
    return _git(repo, "rev-parse", "HEAD")


class Repo:
    def __init__(self, path: pathlib.Path):
        self.path = path
        path.mkdir(parents=True)
        _git(path, "init", "-q", "-b", "main")
        _git(path, "config", "user.email", "test@example.invalid")
        _git(path, "config", "user.name", "Test")
        self.base = _commit(path, "README.md", "first")
        # The other drain's item: pushed, and the commit CI ran at.
        _git(path, "checkout", "-q", "-b", "theirs", "main")
        self.theirs = _commit(path, "theirs.py", "the other drain's item")
        # This clone's item: cut from the same base under the same name, never pushed.
        _git(path, "checkout", "-q", "-b", "ours", "main")
        self.ours = _commit(path, "ours.py", "the split")
        _git(path, "checkout", "-q", "theirs")


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Repo:
    made = Repo(tmp_path / "checkout")
    monkeypatch.chdir(made.path)  # attest_ci asks git about the checkout it runs in
    return made


def _head_note(sha: str) -> dict:
    """The note `fleet.record_observation` writes for `build_outcome: committed`."""
    return {"kind": "note", "detail": (
        f"gbfleet: build outcome: committed — the child committed its work onto "
        f"`{BRANCH}` `{sha[:12]}`; {items_svc.HEAD_MARKER}{sha}")}


def _row(item: str, *shas: str, branch: str = BRANCH) -> dict:
    return {"id": item, "branch": branch, "evidence": [_head_note(s) for s in shas]}


def _search(rows):
    def search(url, key, status, **_):
        return rows if status == "review" else []
    return search


def _on_branch(rows, commit, base=""):
    dropped: list = []
    found = attest_ci.items_on_branch("u", "k", BRANCH, search=_search(rows), commit=commit,
                                      base=base, dropped=dropped)
    return found, dropped


def test_the_markers_are_the_ones_the_server_writes():
    """The script runs in CI with no backend on its path, so the strings are copied. This
    is what keeps the copies true."""
    assert attest_ci._ITEM_COMMIT_MARKERS == (items_svc.HEAD_MARKER,
                                              items_svc.COMMITTED_MARKER)
    row = {"evidence": [{"kind": "note",
                         "detail": f"x; {items_svc.HEAD_MARKER}{'a' * 40}"},
                        {"kind": "note",
                         "detail": f"{items_svc.COMMITTED_MARKER}{'b' * 12} on `gb/x`"}]}
    assert attest_ci.recorded_commits(row) == ["a" * 40, "b" * 12]
    assert attest_ci.recorded_commits(row) == (
        items_svc.recorded_heads(row["evidence"]) + items_svc.committed_commits(row["evidence"]))


def test_an_item_whose_commits_are_on_another_history_is_not_matched_by_branch_name(repo):
    """The incident. Both items carry `gb/wave-216`; the run is at the other drain's head."""
    rows = [_row(OURS, repo.ours), _row(THEIRS, repo.theirs)]

    found, dropped = _on_branch(rows, repo.theirs, repo.base)

    assert found == [THEIRS]
    [(item, why)] = dropped
    assert item == OURS
    assert repo.ours[:12] in why and repo.theirs[:12] in why
    assert "another item's work under the same branch name" in why


def test_a_commit_that_never_reached_this_checkout_is_not_in_its_history(repo):
    """What CI actually saw: GRPH-2455's commit was never pushed, so the full checkout of
    the PR head does not have the object at all. Absent from a full checkout is absent
    from the history."""
    never_pushed = "d" * 40

    found, dropped = _on_branch([_row(OURS, never_pushed)], repo.theirs, repo.base)

    assert found == [] and [d[0] for d in dropped] == [OURS]


def test_the_items_own_branch_still_matches_after_it_moved_on(repo):
    """The item's recorded head is an ANCESTOR of the attested commit: the child pushed
    more, or main was merged in. That is the item's branch, further along."""
    _git(repo.path, "checkout", "-q", "ours")
    later = _commit(repo.path, "more.py", "one more")

    assert _on_branch([_row(OURS, repo.ours)], later, repo.base) == ([OURS], [])
    # Any one recorded commit being in the history is enough: an earlier attempt's head
    # from before a rebuild does not disown the item.
    assert _on_branch([_row(OURS, "e" * 40, repo.ours)], later, repo.base) == ([OURS], [])


def test_a_later_item_on_the_branch_is_not_attested_at_an_earlier_commit(repo):
    """The direction matters. The attested commit being an ancestor of the item's head
    means the run did not include the item's work."""
    _git(repo.path, "checkout", "-q", "ours")
    later = _commit(repo.path, "second.py", "the second item's work")

    found, dropped = _on_branch([_row("GRPH-9", later)], repo.ours, repo.base)

    assert found == [] and [d[0] for d in dropped] == ["GRPH-9"]


def test_an_item_with_no_commit_recorded_keeps_the_branch_match(repo):
    """Nothing to compare is not a different history (GRPH-1409's case: two items share a
    branch and a PR, and only the title's item ever recorded anything)."""
    assert _on_branch([{"id": OURS, "branch": BRANCH}], repo.theirs, repo.base) == ([OURS], [])
    assert _on_branch([_row(OURS)], repo.theirs, repo.base) == ([OURS], [])
    # And with no commit asked about, the lookup is the one it always was.
    assert attest_ci.items_on_branch("u", "k", BRANCH, search=_search(
        [_row(OURS, repo.ours)])) == [OURS]


def test_a_checkout_that_cannot_read_the_attested_commit_compares_nothing(repo):
    """Unknown is not "another history". The item is kept, as it was before."""
    assert attest_ci.carries("f" * 40, repo.ours) is None
    assert _on_branch([_row(OURS, repo.ours)], "f" * 40, repo.base) == ([OURS], [])


def test_a_shallow_checkout_compares_nothing(repo, tmp_path, monkeypatch):
    """An ancestor past the shallow boundary is missing from the checkout. That is the
    checkout's depth, not the item's history."""
    _git(repo.path, "checkout", "-q", "ours")
    tip = _commit(repo.path, "more.py", "one more")
    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", "--branch", "ours",
                    f"file://{repo.path}", str(shallow)], check=True, capture_output=True)
    monkeypatch.chdir(shallow)

    assert attest_ci.carries(tip, repo.ours) is None
    assert _on_branch([_row(OURS, repo.ours)], tip) == ([OURS], [])


def test_a_rebased_branch_whose_commits_name_the_item_is_kept(repo):
    """The recorded head is gone after a rebase, and a commit in the PR's own range names
    the item. `GRPH-24` in a subject does not name `GRPH-2455`."""
    _git(repo.path, "checkout", "-q", "-b", "rebased", "main")
    head = _commit(repo.path, "ours.py", f"{OURS}: the split, rebased")

    assert _on_branch([_row(OURS, repo.ours)], head, repo.base) == ([OURS], [])
    found, dropped = _on_branch([_row("GRPH-24", repo.ours)], head, repo.base)
    assert found == [] and [d[0] for d in dropped] == ["GRPH-24"]


# ---- the callers ------------------------------------------------------------------------

class _Recorder:
    def __init__(self):
        self.calls: list[dict] = []

    @property
    def written(self) -> list[str]:
        return sorted({c["id"] for c in self.calls})

    def __call__(self, url, key, arguments, *, timeout=15.0):
        self.calls.append(arguments)


@pytest.fixture
def ledger(monkeypatch, repo):
    server = _Recorder()
    rows = [_row(OURS, repo.ours), _row(THEIRS, repo.theirs)]
    monkeypatch.setattr(attest_ci, "_call", server)
    monkeypatch.setattr(attest_ci, "_search_items", _search(rows))
    monkeypatch.setenv("GRAPHBAN_URL", "http://gb.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_test")
    return server


@pytest.mark.parametrize("mode", ["attest", "head", "started", "failed"])
def test_a_run_is_not_recorded_on_the_item_that_only_shares_the_branch_name(
        ledger, repo, capsys, mode):
    """Every mode writes to the item — a receipt, a red receipt, or the observed head that
    makes the commit a known head of the item — so every mode has to leave it out."""
    args = ["--commit", repo.theirs, "--branch", BRANCH, "--mode", mode,
            "--title", f"{THEIRS}: the other drain's item", "--body", ""]
    if mode in ("attest", "failed"):
        args += ["--base", repo.base]

    assert attest_ci.main(args) == 0

    assert ledger.written == [THEIRS], f"{mode}: {ledger.written}"
    out = capsys.readouterr().out
    assert f"{OURS}: recorded branch is {BRANCH}, but" in out
    assert "not attesting it" in out


def test_a_pr_that_names_no_item_attests_only_the_item_whose_history_it_is(ledger, repo):
    """The branch-only path with nothing in the PR text: the one item found is the one
    whose commit this is."""
    assert attest_ci.main(["--commit", repo.theirs, "--branch", BRANCH, "--base", repo.base,
                           "--title", "A split", "--body", ""]) == 0
    assert ledger.written == [THEIRS]


def test_a_scan_is_not_attached_through_a_shared_branch_name(repo, monkeypatch, capsys):
    written: list[str] = []
    rows = [_row(OURS, repo.ours), _row(THEIRS, repo.theirs)]
    monkeypatch.setenv("GRAPHBAN_URL", "https://example.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_x")
    monkeypatch.setattr(scan_ci, "_write_attestation",
                        lambda url, key, item, head, receipt: written.append(item))
    monkeypatch.setattr(attest_ci, "_search_items", _search(rows))
    monkeypatch.setattr(scan_ci, "evaluate", lambda *a, **k: scan_ci.Verdict(
        passed=True, detail="nothing scannable changed", results=[], touched=None))

    scan_ci.main(["--repo", str(repo.path), "--base", repo.base, "--head", repo.theirs,
                  "--branch", BRANCH, "--title", "A split", "--body", ""])

    out = capsys.readouterr().out
    assert f"{THEIRS}: recorded branch is {BRANCH}; attesting it too" in out
    assert f"{OURS}: recorded branch is {BRANCH}, but" in out
    assert written == [THEIRS]


# ---- asking the server for one branch (GRPH-3508) ---------------------------------------

_STATUSES = ["in_progress", "review", "done"]


def _wire(monkeypatch, answer):
    """Replace the wire under `_search_items`; `answer(arguments)` is the tool result."""
    sent: list[dict] = []

    def urlopen(req, timeout):
        arguments = json.loads(req.data)["params"]["arguments"]
        sent.append(arguments)
        return io.BytesIO(json.dumps({"result": answer(arguments)}).encode())

    monkeypatch.setattr(attest_ci.urllib.request, "urlopen", urlopen)
    return sent


def _results(*rows):
    return {"structuredContent": {"results": list(rows)}}


def _refusal(message):
    return {"isError": True,
            "structuredContent": {"error": {"code": "validation", "message": message}}}


def _ask(**kwargs):
    return attest_ci.items_on_branch("http://gb.invalid", "k", BRANCH, **kwargs)


def test_every_search_sends_the_branch_and_the_script_still_compares_it(monkeypatch):
    # A server that ignores the filter sends another branch's row too.
    sent = _wire(monkeypatch, lambda a: _results(_row(OURS), _row(THEIRS, branch="gb/other")))

    assert _ask() == [OURS]
    assert sent == [{"branch": BRANCH, "status": s, "fields": "full", "limit": 10_000}
                    for s in _STATUSES]


def test_a_server_that_refuses_the_branch_argument_is_asked_without_it(monkeypatch, capsys):
    sent = _wire(monkeypatch, lambda a: (
        _refusal("search_items does not take branch") if "branch" in a
        else _results(_row(OURS))))

    assert _ask() == [OURS]
    assert [("branch" in a, a["status"]) for a in sent] == [
        (asked, s) for s in _STATUSES for asked in (True, False)]
    assert "not read" not in capsys.readouterr().out


def _raising(exc):
    def answer(arguments):
        raise exc
    return answer


@pytest.mark.parametrize("answer", [
    _raising(TimeoutError("timed out")),
    _raising(urllib.error.URLError("connection refused")),
    _raising(http.client.IncompleteRead(b"")),
    lambda a: _refusal("search_items does not take limit"),
    lambda a: _refusal("branch must be a non-empty branch name"),
    lambda a: {"structuredContent": {}},
], ids=["timeout", "connection", "cut-off", "other-argument", "other-refusal", "no-results"])
def test_a_search_that_fails_is_said_not_read(monkeypatch, capsys, answer):
    sent = _wire(monkeypatch, answer)
    unread: list = []

    assert _ask(unread=unread) == []
    assert unread == _STATUSES and len(sent) == 3, "no retry without the filter"
    out = capsys.readouterr().out
    for status in _STATUSES:
        assert f"branch tickets not read for status {status}: " in out


def test_one_unread_status_keeps_what_the_others_found(monkeypatch, capsys):
    def answer(arguments):
        if arguments["status"] == "done":
            raise TimeoutError("timed out")
        return _results(_row(OURS))

    _wire(monkeypatch, answer)

    assert _ask() == [OURS]
    assert "branch tickets not read for status done" in capsys.readouterr().out


def test_a_run_that_found_no_key_says_the_branch_was_not_read(monkeypatch, capsys):
    _wire(monkeypatch, _raising(TimeoutError("timed out")))
    monkeypatch.setenv("GRAPHBAN_URL", "http://gb.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_test")

    assert attest_ci.main(["--commit", "a" * 40, "--branch", BRANCH, "--title", "A split"]) == 0

    assert ("nothing to attest (branch tickets not read for: in_progress, review, done)"
            in capsys.readouterr().out)
