"""The merger cherry-picks a merged fix onto stable (GRPH-2622).

The caller this guards is `Merger._attempt` / `_discover_candidates`: an item
whose main merge is already recorded must still open the stable PR. Deleting
that exemption leaves the tick with nothing proposed.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gbfleet import propose as propose_mod
from gbfleet.supervisor import Merger, Wave

from tests.test_merge_after_sign_off import _Ledger, _only_gh
from tests.test_propose import MERGE_OID, REVIEWED, _Forge, _att


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _clean(repo: Path) -> str:
    """`stable` at the root commit, and one new commit on main."""
    _git(repo, "branch", "stable")
    (repo / "README.md").write_text("x\ny\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-qm", "fix")
    return _git(repo, "rev-parse", "HEAD")


def _conflict(repo: Path) -> str:
    """The same line changed on stable and on main."""
    _git(repo, "branch", "stable")
    _git(repo, "checkout", "-q", "stable")
    (repo / "README.md").write_text("stable\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-qm", "on stable")
    _git(repo, "checkout", "-q", "main")
    (repo / "README.md").write_text("main\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-qm", "on main")
    return _git(repo, "rev-parse", "HEAD")


class _Remember(_Ledger):
    """The merge-test ledger, plus the backport column and a status reopen."""

    def call(self, tool, **kw):
        if tool == "update_item":
            row = self.items[kw["id"]]
            row.setdefault("evidence", []).extend(
                self._keep(kw.get("evidence")))
            if kw.get("backport") is not None:
                row["backport"] = kw["backport"]
            if kw.get("status"):
                row["status"] = kw["status"]
            self.calls.append((tool, kw))
            return {"id": kw["id"]}
        return super().call(tool, **kw)

    @staticmethod
    def _keep(rows):
        out = []
        for entry in rows or []:
            kept = {
                "kind": entry.get("kind") or "note",
                "detail": entry.get("detail") or "",
                "url": entry.get("url") or "",
            }
            if kept["kind"] in ("url", "attestation") and entry.get("commit"):
                kept["commit"] = entry["commit"]
            if kept["kind"] == "attestation":
                kept["adapter"] = entry.get("adapter")
                kept["predicates"] = entry.get("predicates")
            out.append(kept)
        return out


class _StableGh:
    """`gh` that opens one stable PR and squash-merges it when asked."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.by_branch: dict[str, dict] = {}
        self.merge_oid = "c" * 40

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        args = list(argv[1:])
        if args[:2] == ["pr", "view"]:
            pr = self._match(args[2])
            if pr is None:
                return subprocess.CompletedProcess(
                    argv, 1, "", "no pull requests found for branch")
            return subprocess.CompletedProcess(argv, 0, json.dumps(pr), "")
        if args[:1] == ["api"] and "pulls?state=open" in " ".join(args):
            # GRPH-2828: the open listing is a REST GET over every base; the base is
            # compared by the caller.
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(list(self.by_branch.values())), "")
        if args[:2] == ["pr", "list"]:
            # An unscoped list stays empty: `propose` uses one to decide
            # whether this head already has a PR, and a hit there skips create.
            # `--base stable` is what `_finish_signed` uses when the column has
            # no PR url yet — the state a conflict leaves behind.
            rows = []
            if "--base" in args:
                base = args[args.index("--base") + 1]
                rows = [pr for pr in self.by_branch.values()
                        if pr.get("baseRefName") == base]
            elif "--head" in args:
                head = args[args.index("--head") + 1]
                rows = [pr for pr in self.by_branch.values()
                        if pr.get("headRefName") == head]
            return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
        if args[:2] == ["pr", "create"]:
            head = args[args.index("--head") + 1]
            base = args[args.index("--base") + 1]
            url = "https://github.com/o/r/pull/9"
            self.by_branch[head] = {
                "number": 9, "url": url, "state": "OPEN", "isDraft": True,
                "headRefName": head, "headRefOid": "", "baseRefName": base,
                "title": args[args.index("--title") + 1],
                "body": args[args.index("--body") + 1],
                "mergeCommit": None,
            }
            return subprocess.CompletedProcess(argv, 0, url + "\n", "")
        if args[:2] == ["pr", "ready"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if args[:2] == ["pr", "merge"]:
            pr = self._match(args[2]) or next(iter(self.by_branch.values()), None)
            if pr is None:
                return subprocess.CompletedProcess(argv, 1, "", "no pr")
            pr["state"] = "MERGED"
            pr["isDraft"] = False
            pr["mergeCommit"] = {"oid": self.merge_oid}
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    def _match(self, selector: str):
        for pr in self.by_branch.values():
            if selector in (pr["url"], pr["headRefName"], f"#{pr['number']}"):
                return pr
        return None

    def verbs(self) -> list[str]:
        return [" ".join(call[1:3]) for call in self.calls]


def _marked(sha: str) -> dict:
    return {
        "id": "GRPH-9",
        "status": "done",
        "tags": ["backport: stable"],
        "branch": "gb/w-1",
        "pr": {"url": "https://github.com/o/r/pull/3", "number": 3, "state": "MERGED"},
        "backport": {
            "target": "stable", "state": "marked", "pr": "",
            "main_commit": sha, "stable_commit": "", "branch": "",
            "needs_signoff": False,
        },
        "evidence": [
            _att("fleet.sign_off", "a" * 40, ("independent_review", True)),
            _att("github-actions", sha, ("suite_green", True)),
            {
                "kind": "url",
                "detail": f"merged by gbfleet: squash of #3 landed as {sha[:12]}",
                "url": "https://github.com/o/r/pull/3",
                "commit": sha,
            },
        ],
    }


@pytest.fixture()
def forge(monkeypatch):
    def _wire(fake):
        monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
        monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(fake))
        return fake
    return _wire


def _tick(repo: Path, item: dict, gh):
    ledger = _Remember({item["id"]: item})
    merger = Merger(repo, ledger, enabled=True)
    merger.tick(Wave())
    return ledger, merger


def test_a_recorded_main_merge_still_opens_and_then_lands_the_stable_pr(git_repo, forge):
    """The caller hole: the merge receipt is already on the item, so the old
    early-return never asked GitHub again. The stable PR must still open, and
    once CI is green on a matching diff it merges with no second sign-off."""
    sha = _clean(git_repo)
    gh = forge(_StableGh())
    ledger, merger = _tick(git_repo, _marked(sha), gh)

    assert "pr create" in gh.verbs()
    created = next(call for call in gh.calls if call[1:3] == ["pr", "create"])
    assert created[created.index("--base") + 1] == "stable"
    assert "pr merge" not in gh.verbs()
    row = ledger.items["GRPH-9"]
    assert row["status"] == "done"
    assert row["backport"]["state"] == "pending"
    assert row["backport"]["pr"].endswith("/pull/9")

    pick = _git(git_repo, "rev-parse", "backport/GRPH-9")
    gh.by_branch["backport/GRPH-9"]["headRefOid"] = pick
    row["evidence"].append(_att("github-actions", pick, ("suite_green", True)))
    merger.asked_at.clear()
    merger.tick(Wave())

    assert "pr merge" in gh.verbs()
    assert row["status"] == "done"
    assert row["backport"]["state"] == "on_stable"
    assert row["backport"]["stable_commit"] == gh.merge_oid
    assert row["backport"]["needs_signoff"] is False
    landed = [e for e in row["evidence"] if str(e.get("detail") or "").startswith(
        "backport merged to stable by gbfleet as")]
    assert landed and landed[0]["commit"] == gh.merge_oid
    assert not any(
        str(e.get("detail") or "").startswith("merged by gbfleet:")
        and e.get("commit") == gh.merge_oid
        for e in row["evidence"]
    )
    assert ledger.wrote("bounce") == []


def test_a_conflict_reopens_the_same_item_and_does_not_merge(git_repo, forge):
    sha = _conflict(git_repo)
    gh = forge(_StableGh())
    ledger, _merger = _tick(git_repo, _marked(sha), gh)

    row = ledger.items["GRPH-9"]
    assert row["status"] == "next"
    assert row["backport"]["state"] == "conflict"
    assert row["backport"]["needs_signoff"] is True
    assert row["backport"]["branch"] == "backport/GRPH-9"
    stable = _git(git_repo, "rev-parse", "stable")
    assert _git(git_repo, "rev-parse", "backport/GRPH-9") == stable
    assert "pr create" not in gh.verbs()
    assert "pr merge" not in gh.verbs()
    assert ledger.wrote("bounce") == []
    # No planner id on this merger: a branch write would refuse the whole update.
    assert all("branch" not in kw for kw in ledger.wrote("update_item"))


def test_a_diff_that_does_not_match_is_not_auto_merged(git_repo, forge, monkeypatch):
    """Patch-id is the gate on the clean path. Forcing it false must not merge."""
    sha = _clean(git_repo)
    gh = forge(_StableGh())
    monkeypatch.setattr(propose_mod, "patch_ids_match", lambda *_a, **_k: False)
    ledger, _merger = _tick(git_repo, _marked(sha), gh)

    row = ledger.items["GRPH-9"]
    assert row["status"] == "next"
    assert row["backport"]["state"] == "conflict"
    assert row["backport"]["needs_signoff"] is True
    assert "pr merge" not in gh.verbs()


def test_a_main_merge_of_a_marked_item_starts_the_backport(forge, monkeypatch):
    """The other caller: the tick that lands main also starts the cherry-pick.
    The receipt is not on the dict yet, so the commit is passed in."""
    seen = {}

    def _fake(self, wave, item, main_commit=""):
        seen["commit"] = main_commit
        seen["tags"] = list(item.get("tags") or [])

    monkeypatch.setattr(Merger, "_advance_backport", _fake)
    gh = forge(_Forge(draft=True))
    item = {
        "id": "SA-417", "status": "done", "branch": "gb/w-1", "pr": None,
        "tags": ["backport: stable"],
        "evidence": [
            _att("github-actions", REVIEWED, ("suite_green", True)),
            _att("fleet.sign_off", REVIEWED, ("independent_review", True)),
        ],
    }
    ledger = _Remember({"SA-417": item})
    merger = Merger(Path("/tmp/does-not-matter"), ledger, enabled=True)
    assert merger.tick(Wave()) is True
    assert seen["commit"] == MERGE_OID
    assert "backport: stable" in seen["tags"]
    assert gh.calls  # the main PR was asked; the fake above is what landed it


def test_missing_stable_is_a_hold_and_not_on_stable(git_repo):
    sha = _git(git_repo, "rev-parse", "HEAD")
    got = propose_mod.advance_backport(git_repo, _marked(sha), green=set())
    assert got is not None
    assert got.write is False
    assert got.state != "on_stable"
    assert "stable is not in this clone" in got.reason


def test_an_unreadable_diff_is_not_treated_as_a_conflict(git_repo, monkeypatch):
    sha = _clean(git_repo)
    monkeypatch.setattr(propose_mod, "patch_ids_match", lambda *_a, **_k: None)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    got = propose_mod.advance_backport(git_repo, _marked(sha), green=set())
    assert got is not None
    assert got.write is False
    assert got.reopen is False
    assert got.state != "on_stable"


def test_a_conflict_is_rebuilt_on_stable_signed_off_and_merged(git_repo, forge):
    """Conflict, then a builder commit on the stable branch, then an independent
    sign-off at that head, then green CI, then the merger lands it on stable.

    The first tick must not open or merge a PR. The main sign-off does not
    cover the resolution commit. The conflict column records no stable PR, so
    the landing tick has to find the builder's open PR into stable by listing
    it — stuffing `backport.pr` would pass while that lookup still returned
    nothing.
    """
    sha = _conflict(git_repo)
    stable = _git(git_repo, "rev-parse", "stable")
    gh = forge(_StableGh())
    item = _marked(sha)
    ledger = _Remember({item["id"]: item})
    merger = Merger(git_repo, ledger, enabled=True, agent_id="GRPH-A1")
    merger.tick(Wave())

    row = ledger.items["GRPH-9"]
    assert row["status"] == "next"
    assert row["backport"]["state"] == "conflict"
    assert _git(git_repo, "rev-parse", "backport/GRPH-9") == stable
    assert "pr create" not in gh.verbs()
    assert "pr merge" not in gh.verbs()
    assert any(kw.get("branch") == "backport/GRPH-9" for kw in ledger.wrote("update_item"))

    _git(git_repo, "checkout", "-q", "backport/GRPH-9")
    (git_repo / "README.md").write_text("resolved\n", encoding="utf-8")
    _git(git_repo, "add", "README.md")
    _git(git_repo, "commit", "-qm", "GRPH-9: resolve the stable conflict")
    head = _git(git_repo, "rev-parse", "HEAD")
    _git(git_repo, "checkout", "-q", "main")
    assert head != stable

    opened = propose_mod.propose(
        git_repo, "backport/GRPH-9", propose_mod.STABLE_BRANCH,
        title="GRPH-9: backport to stable",
        body="Items: GRPH-9\n",
        head=head,
    )
    assert opened.url
    created = next(call for call in gh.calls if call[1:3] == ["pr", "create"])
    assert created[created.index("--base") + 1] == "stable"
    gh.by_branch["backport/GRPH-9"]["headRefOid"] = head

    row["status"] = "done"
    row["backport"]["state"] = "conflict"
    row["backport"]["pr"] = ""
    row["evidence"].append(_att("fleet.sign_off", head, ("independent_review", True)))
    row["evidence"].append(_att("github-actions", head, ("suite_green", True)))
    merger.asked_at.clear()
    merger.tick(Wave())

    listed = [c for c in gh.calls if "pulls?state=open" in " ".join(c)]
    assert listed, "the open listing was never read for the stable PR"
    assert "pr merge" in gh.verbs()
    assert row["status"] == "done"
    assert row["backport"]["state"] == "on_stable"
    assert row["backport"]["stable_commit"] == gh.merge_oid
    assert row["backport"]["needs_signoff"] is False
    assert ledger.wrote("bounce") == []


def _green_conflict(git_repo, forge):
    """A conflicted item whose stable PR is open and green at the resolution head.

    The column records no PR url, so the next tick finds that PR by listing,
    the same way a signed-off resolution is landed.
    """
    sha = _conflict(git_repo)
    stable = _git(git_repo, "rev-parse", "stable")
    gh = forge(_StableGh())
    item = _marked(sha)
    ledger = _Remember({item["id"]: item})
    merger = Merger(git_repo, ledger, enabled=True, agent_id="GRPH-A1")
    merger.tick(Wave())

    row = ledger.items["GRPH-9"]
    assert row["backport"]["state"] == "conflict"

    _git(git_repo, "checkout", "-q", "backport/GRPH-9")
    (git_repo / "README.md").write_text("resolved\n", encoding="utf-8")
    _git(git_repo, "add", "README.md")
    _git(git_repo, "commit", "-qm", "GRPH-9: resolve the stable conflict")
    head = _git(git_repo, "rev-parse", "HEAD")
    _git(git_repo, "checkout", "-q", "main")
    assert head not in (stable, sha)

    opened = propose_mod.propose(
        git_repo, "backport/GRPH-9", propose_mod.STABLE_BRANCH,
        title="GRPH-9: backport to stable",
        body="Items: GRPH-9\n",
        head=head,
    )
    assert opened.url
    gh.by_branch["backport/GRPH-9"]["headRefOid"] = head

    row["status"] = "done"
    row["backport"]["state"] = "conflict"
    row["backport"]["pr"] = ""
    row["backport"]["needs_signoff"] = True
    row["evidence"].append(_att("github-actions", head, ("suite_green", True)))
    return ledger, merger, gh, sha, head, stable


@pytest.mark.parametrize("state", ["pending", "conflict"])
@pytest.mark.parametrize("outcome", ["off", "unread"])
def test_watcher_rechecks_the_box_after_ready_before_stable_merge(
    git_repo, forge, monkeypatch, state, outcome,
):
    if state == "conflict":
        ledger, merger, gh, _, head, _ = _green_conflict(git_repo, forge)
        row = ledger.items["GRPH-9"]
        row["evidence"].append(_att("fleet.sign_off", head, ("independent_review", True)))
    else:
        gh = forge(_StableGh())
        ledger, merger = _tick(git_repo, _marked(_clean(git_repo)), gh)
        row = ledger.items["GRPH-9"]
        head = _git(git_repo, "rev-parse", "backport/GRPH-9")
        gh.by_branch["backport/GRPH-9"]["headRefOid"] = head
        row["evidence"].append(_att("github-actions", head, ("suite_green", True)))

    row["prd_id"] = "GRPH-P1"
    merger.follow_prd_box = True
    box = {"watcher_merge": False} if outcome == "off" else {}
    call = ledger.call

    def read_box(tool, **kw):
        if tool == "get_prd":
            return box if "pr ready" in gh.verbs() else {"watcher_merge": True}
        return call(tool, **kw)

    monkeypatch.setattr(ledger, "call", read_box)
    merger.asked_at.clear()
    wave = Wave()
    merger.tick(wave)

    assert "pr ready" in gh.verbs()
    assert "pr merge" not in gh.verbs()
    assert row["backport"]["state"] == state
    assert row["status"] == "done"
    if outcome == "off":
        assert merger.left_to_person == {"GRPH-9"}
        assert "GRPH-9" not in wave.merged
    else:
        assert not merger.left_to_person
        assert propose_mod.WATCHER_MERGE_UNREAD in wave.merged["GRPH-9"].checked
        assert wave.merged["GRPH-9"].pending

    box["watcher_merge"] = True
    merger.asked_at.clear()
    merger.tick(Wave())
    assert gh.verbs().count("pr merge") == 1
    assert row["backport"]["state"] == "on_stable"
    assert not merger.left_to_person


@pytest.mark.parametrize("which", ["missing", "main", "earlier"])
def test_a_green_conflict_is_not_merged_without_a_sign_off_at_its_head(
    git_repo, forge, which,
):
    """Acceptance point 2. Green CI on the stable PR is not an independent sign-off.

    The latest fleet.sign_off is absent, names the main squash, or names an
    earlier head of the backport branch. None of those is this head, so there
    is no `pr merge` and backport.state stays conflict.

    Sabotage: in propose._finish_signed, change
    `if not head or not reviewed or not same_commit(reviewed, head) or not _is_green(green, head)`
    to `if not head or not _is_green(green, head)`. Each case then squash-merges.
    """
    ledger, merger, gh, sha, head, stable = _green_conflict(git_repo, forge)
    row = ledger.items["GRPH-9"]
    if which == "missing":
        row["evidence"] = [
            entry for entry in row["evidence"]
            if not (isinstance(entry, dict) and entry.get("adapter") == "fleet.sign_off")
        ]
        # Discovery will not adopt an item with no sign-off. A conflict already
        # due is still asked, and the hold is in _finish_signed.
        merger.watching["GRPH-9"] = str(row.get("branch") or "")
    elif which == "main":
        row["evidence"].append(
            _att("fleet.sign_off", sha, ("independent_review", True)))
    else:
        row["evidence"].append(
            _att("fleet.sign_off", stable, ("independent_review", True)))
    assert propose_mod.reviewed_commit(row) != head
    assert head in propose_mod.green_commits(row)

    merger.asked_at.clear()
    merger.tick(Wave())

    assert "pr merge" not in gh.verbs()
    assert row["backport"]["state"] == "conflict"
    assert row["backport"]["needs_signoff"] is True


def test_item_status_keeps_a_backport_conflict():
    from gbfleet.supervisor import item_status

    class _Items:
        def call(self, tool, **_kw):
            assert tool == "search_items"
            return {"results": [{
                "id": "GRPH-9",
                "status": "next",
                "branch": "gb/w-1",
                "backport": {"state": "conflict", "branch": "backport/GRPH-9"},
            }]}

    got = item_status(_Items())
    assert got["GRPH-9"]["backport"]["state"] == "conflict"
    assert got["GRPH-9"]["branch"] == "gb/w-1"


def test_a_conflict_seat_is_cut_from_stable_not_the_main_branch(
    git_repo, tmp_path, scripts,
):
    """The caller. The recorded branch is ahead of the wave base, so the
    ordinary resume would check it out and merge main. A conflict column
    checks out backport/<id> at stable instead.

    Sabotage: make conflict_backport_resume return ("", "") and this child
    starts on gb/w-1.
    """
    sha = _conflict(git_repo)
    stable = _git(git_repo, "rev-parse", "stable")
    _git(git_repo, "checkout", "-q", "-b", "gb/w-1")
    (git_repo / "extra.txt").write_text("prior\n", encoding="utf-8")
    _git(git_repo, "add", "extra.txt")
    _git(git_repo, "commit", "-qm", "prior attempt on main")
    _git(git_repo, "checkout", "-q", "main")

    row = _marked(sha)
    row["status"] = "next"
    row["branch"] = "gb/w-1"
    row["backport"] = {
        "target": "stable", "state": "conflict", "pr": "",
        "main_commit": sha, "stable_commit": "",
        "branch": "backport/GRPH-9", "needs_signoff": True,
    }
    from gbfleet.seat import Seat
    from gbfleet.supervisor import Limits, Wave, _start
    from tests.test_supervisor import _factory, _server

    workspace = tmp_path / "ws"
    wave = Wave()
    started: list = []
    try:
        started = list(_start(
            wave, [Seat(code="WORKER-1", server_url="http://gb.invalid",
                        api_key="k", item="GRPH-9")],
            _factory(scripts, "works_then_exits"),
            git_repo, workspace, "wave", _server(workspace),
            Limits(max_workers=1),
            items={"GRPH-9": row}, base=sha,
        ))
        assert started, (wave.resume_misses, wave.failures, wave.resume_blocked)
        child = started[0]
        assert child.branch == "backport/GRPH-9"
        assert child.base == stable
        assert _git(Path(child.worktree), "rev-parse", "HEAD") == stable
        assert "extra.txt" not in _git(Path(child.worktree), "ls-files")
    finally:
        for child in started:
            proc = child.process
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)


def test_a_conflict_without_stable_is_not_started_on_main(git_repo, tmp_path):
    sha = _git(git_repo, "rev-parse", "HEAD")
    _git(git_repo, "branch", "gb/w-1")
    row = {
        "id": "GRPH-9", "status": "next", "branch": "gb/w-1",
        "backport": {"state": "conflict", "branch": "backport/GRPH-9"},
    }
    from gbfleet.seat import Seat
    from gbfleet.supervisor import Limits, Wave, _start

    wave = Wave()
    started = list(_start(
        wave, [Seat(code="W", server_url="http://x", api_key="k", item="GRPH-9")],
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("launched")),
        git_repo, tmp_path / "ws", "wave", None, Limits(max_workers=1),
        items={"GRPH-9": row}, base=sha,
    ))
    assert started == []
    assert wave.resume_blocked[0]["branch"] == "backport/GRPH-9"
    assert _git(git_repo, "branch", "--list", "gb/wave-*") == ""


def test_publish_proposes_a_backport_branch_into_stable(monkeypatch):
    """The other caller. Sabotage: pass base_branch through unchanged and
    this sees main."""
    from gbfleet import supervisor as sup

    seen: dict = {}

    def capture(wave, tree, *, client=None, child=None, base_override=""):
        seen["base"] = base_override
        seen["branch"] = tree.branch

    monkeypatch.setattr(sup, "_propose", capture)
    monkeypatch.setattr(
        sup.wt_mod, "push_branch",
        lambda *a, **k: sup.wt_mod.Pushed(branch="backport/GRPH-9", ok=True),
    )
    tree = sup.Worktree(
        path=Path("/tmp"), branch="backport/GRPH-9", repo=Path("/tmp"), base="abc",
    )
    sup._publish(sup.Wave(), tree, propose_prs=True, base_branch="main")
    assert seen == {"base": "stable", "branch": "backport/GRPH-9"}


def test_publish_keeps_the_wave_base_for_an_ordinary_branch(monkeypatch):
    from gbfleet import supervisor as sup

    seen: dict = {}

    def capture(wave, tree, *, client=None, child=None, base_override=""):
        seen["base"] = base_override

    monkeypatch.setattr(sup, "_propose", capture)
    monkeypatch.setattr(
        sup.wt_mod, "push_branch",
        lambda *a, **k: sup.wt_mod.Pushed(branch="gb/w-1", ok=True),
    )
    tree = sup.Worktree(path=Path("/tmp"), branch="gb/w-1", repo=Path("/tmp"), base="abc")
    sup._publish(sup.Wave(), tree, propose_prs=True, base_branch="main")
    assert seen["base"] == "main"


def test_a_change_already_on_stable_is_on_stable(git_repo):
    sha = _clean(git_repo)
    _git(git_repo, "checkout", "-q", "stable")
    _git(git_repo, "cherry-pick", sha)
    _git(git_repo, "checkout", "-q", "main")
    got = propose_mod.advance_backport(git_repo, _marked(sha), green=set())
    assert got is not None
    assert got.state == "on_stable"
    assert got.reopen is False
