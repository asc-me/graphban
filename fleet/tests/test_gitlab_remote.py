"""GRPH-2862 (P136 GitLab): gbfleet opens, updates and merges with the holder's token.

A repository whose remote is on GitLab never reaches `gh`. The merge request is opened,
updated and merged through GitLab's API with the token the box hands out on the drain
credential; a missing token names the holder (the box's refusal does) and nothing is tried
in its place.

A merge request is merged by `propose._merge`, under the gates a GitHub pull request is: the
reviewed head (on a request somebody already merged, too), `suite_green` and no red run on
it, no file outside the signed-off touchpoints, `scans_clean` on the release ref, the item's
sibling requests, and the migration renumber.
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gbfleet import gitlab_remote
from gbfleet import propose as propose_mod
from gbfleet.client import ObservationRefused

TOKEN = "glpat-project-token-MUST-NOT-LEAK"
HEAD = "a" * 40


def _repo(tmp_path: Path, url: str) -> Path:
    main = tmp_path / "main"
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(["git", "-C", str(main), "remote", "add", "origin", url], check=True)
    return main


class _Box:
    """The box's `/api/fleet/gitlab-token`: a grant, or a 422 refusal naming the holder."""

    def __init__(self, *, refusal: str = "", repository: str = "acme/widget",
                 base_url: str = "https://gitlab.com"):
        self.refusal, self.repository, self.base_url = refusal, repository, base_url
        self.asks = 0

    def post_gitlab_token(self, **kw):
        self.asks += 1
        if self.refusal:
            raise ObservationRefused("refused", status=422,
                                     body=json.dumps({"detail": self.refusal}))
        return {"token": TOKEN, "repository": self.repository, "base_url": self.base_url,
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=55)).isoformat(),
                "identity": "the GitLab service account on acme (held by the org)",
                "holder": "org", "kind": "gitlab"}


MR_URL = "https://gitlab.com/acme/widget/-/merge_requests/{}"
OTHER = "b" * 40
LANDED = "c" * 40


def _mr(iid: int = 3, *, sha: str = HEAD, state: str = "opened", title: str = "GRPH-1: t",
        status: str = "mergeable", branch: str = "gb/x", target: str = "main", **more) -> dict:
    """A merge request as GitLab's API answers one."""
    return {"iid": iid, "sha": sha, "state": state, "title": title,
            "draft": title.startswith("Draft:"), "detailed_merge_status": status,
            "has_conflicts": status == "conflict", "source_branch": branch,
            "target_branch": target, "source_project_id": 1, "target_project_id": 1,
            "web_url": MR_URL.format(iid), "description": "Items: GRPH-1", **more}


class _GitLab:
    """GitLab behind `glab api`, recorded. `mrs` are the project's merge requests and
    `files` the paths each one changes. A `glab` argv is answered from them; a `gh` call is
    recorded in `other` and refused; `git` that would reach the network is refused without
    going there; any other command (local `git`) runs for real."""

    def __init__(self, *, open_mr: dict | None = None, mrs=(), files: dict | None = None,
                 broken: str = ""):
        self.mrs: dict[int, dict] = {int(m["iid"]): dict(m) for m in mrs}
        if open_mr is not None:
            self.mrs[int(open_mr["iid"])] = dict(open_mr)
        self.files = dict(files or {})
        self.broken = broken
        self.calls: list[tuple] = []
        self.other: list[list[str]] = []
        self._real = subprocess.run

    def _row(self, iid: int) -> dict:
        mr = self.mrs[iid]
        return {"changes_count": str(len(self.files.get(iid, []))), **mr}

    def run(self, argv, *a, input=None, env=None, **kw):
        argv = [str(x) for x in argv]
        if not argv or argv[0] != "/usr/bin/glab":
            if argv and argv[0] == "gh":
                self.other.append(argv)
                return subprocess.CompletedProcess(argv, 1, "", "gh must not be called")
            if argv[:1] == ["git"] and {"fetch", "push", "ls-remote"} & set(argv):
                self.other.append(argv)
                return subprocess.CompletedProcess(argv, 1, "", "offline in tests")
            return self._real(argv, *a, input=input, env=env, **kw)
        method = argv[argv.index("--method") + 1]
        host = argv[argv.index("--hostname") + 1]
        path = argv[argv.index("--method") + 2]
        params = dict(argv[i + 1].split("=", 1) for i, x in enumerate(argv) if x == "--raw-field")
        body = json.loads(input) if input else None
        token = (env or {}).get("GITLAB_TOKEN")
        self.calls.append((method, path, params, body, token, host))

        def answer(obj, code=0):
            return subprocess.CompletedProcess(argv, code, json.dumps(obj), "")

        def refuse(status, said):
            return subprocess.CompletedProcess(
                argv, 1, json.dumps({"message": said}), f"glab: {said} (HTTP {status})")
        if token != TOKEN:
            return refuse(401, "401 Unauthorized")
        if self.broken:
            return refuse(500, self.broken)
        base = "projects/acme%2Fwidget/merge_requests"
        if not path.startswith(base):
            return refuse(404, "404 Not Found")
        rest = path[len(base):].strip("/").split("/") if path != base else []
        if not rest:
            if method == "POST":
                return answer({"iid": 3, "web_url": "https://gitlab.com/mr/3"})
            rows = [self._row(i) for i in sorted(self.mrs, reverse=True)]
            if params.get("source_branch"):
                rows = [r for r in rows
                        if r.get("source_branch", params["source_branch"])
                        == params["source_branch"]]
            if params.get("state", "all") != "all":
                rows = [r for r in rows if r.get("state", "opened") == params["state"]]
            return answer(rows)
        iid = int(rest[0])
        if iid not in self.mrs:
            return refuse(404, "404 Not found")
        mr = self.mrs[iid]
        if len(rest) == 1 and method == "GET":
            return answer(self._row(iid))
        if len(rest) == 1 and method == "PUT":
            if "title" in (body or {}):
                mr["title"] = body["title"]
                mr["draft"] = body["title"].startswith("Draft:")
            if (body or {}).get("state_event") == "close":
                mr["state"] = "closed"
            return answer({"iid": iid})
        if rest[1:] == ["diffs"] and method == "GET":
            page, per = int(params.get("page", 1)), int(params.get("per_page", 20))
            names = self.files.get(iid, [])[(page - 1) * per:page * per]
            return answer([{"old_path": n, "new_path": n} for n in names])
        if rest[1:] == ["merge"] and method == "PUT":
            if (body or {}).get("sha") != mr.get("sha"):
                return refuse(409, "409 SHA does not match HEAD of source branch")
            mr.update(state="merged", merge_commit_sha=LANDED)
            return answer(self._row(iid))
        if rest[1:] == ["rebase"] and method == "PUT":
            if mr.get("rebase_refused"):
                return refuse(409, "409 Conflict")
            return answer({"rebase_in_progress": True})
        if rest[1:] == ["notes"] and method == "POST":
            return answer({"id": 1})
        return refuse(404, "404 Not Found")

    def gh(self) -> list[list[str]]:
        return [c for c in self.other if c and c[0] == "gh"]

    def did(self, method: str, tail: str) -> list[tuple]:
        """The recorded calls of `method` whose endpoint ends in `tail`."""
        return [c for c in self.calls if c[0] == method and c[1].endswith(tail)]

    def install(self, monkeypatch) -> "_GitLab":
        monkeypatch.setattr(subprocess, "run", self.run)
        monkeypatch.setattr(gitlab_remote, "find", lambda: "/usr/bin/glab")
        monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
        return self


def _no_gh(monkeypatch):
    calls: list[list[str]] = []

    def run(argv, *a, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "[]", "")
    monkeypatch.setattr(propose_mod.subprocess, "run", run)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    return calls


def _bind(box):
    gitlab_remote.bind(box, agent_id="GRPH-A1", drain="main", host="box-a")


@pytest.mark.parametrize("url", ["https://gitlab.com/acme/widget.git",
                                 "git@gitlab.com:acme/widget.git"])
def test_a_gitlab_repository_never_invokes_gh(tmp_path, monkeypatch, url):
    repo = _repo(tmp_path, url)
    calls = _no_gh(monkeypatch)
    done = propose_mod._gh(repo, "pr", "list")
    assert done.returncode != 0 and gitlab_remote.GITLAB_REMOTE in done.stderr
    assert not [c for c in calls if c and c[0] == "gh"]


def test_propose_opens_a_draft_merge_request_with_the_holders_token(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://gitlab.com/acme/widget.git")
    _no_gh(monkeypatch)
    box = _Box()
    _bind(box)
    lab = _GitLab().install(monkeypatch)
    out = propose_mod.propose(repo, "gb/x", "main", title="GRPH-1: t", body="b")
    assert out.ok and out.url == "https://gitlab.com/mr/3", out.reason
    [lookup, create] = lab.calls
    assert lookup[0] == "GET" and lookup[2]["source_branch"] == "gb/x"
    assert create[0] == "POST" and create[3]["source_branch"] == "gb/x"
    assert create[3]["target_branch"] == "main" and create[3]["title"] == "Draft: GRPH-1: t"
    assert {c[4] for c in lab.calls} == {TOKEN} and {c[5] for c in lab.calls} == {"gitlab.com"}
    assert not lab.gh()


def test_propose_updates_the_open_merge_request_instead_of_opening_another(
        tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://gitlab.com/acme/widget.git")
    _no_gh(monkeypatch)
    _bind(_Box())
    lab = _GitLab(open_mr={"iid": 3, "title": "Draft: old", "web_url": "u"}).install(monkeypatch)
    out = propose_mod.propose(repo, "gb/x", "main", title="new", body="b2")
    assert out.ok
    assert [c[0] for c in lab.calls] == ["GET", "PUT"]
    assert lab.calls[1][3] == {"title": "Draft: new", "description": "b2",
                               "target_branch": "main"}


def test_a_missing_token_names_the_holder_and_does_not_try_gh(tmp_path, monkeypatch):
    """Acceptance (host half): no token from the holder — the refusal is the box's, naming
    the holder and why; no GitLab call, no `gh` call."""
    repo = _repo(tmp_path, "https://gitlab.com/acme/widget.git")
    _no_gh(monkeypatch)
    _bind(_Box(refusal="no GitLab token from the holder (the org) for gitlab.com/acme/widget: "
                       "gitlab_token_unavailable"))
    lab = _GitLab().install(monkeypatch)
    out = propose_mod.propose(repo, "gb/x", "main", title="t", body="b")
    assert out.skipped and not out.ok
    assert gitlab_remote.TOKEN_MISSING in out.reason
    assert "holder (the org)" in out.reason and "gitlab_token_unavailable" in out.reason
    assert "gh was not tried" in out.reason
    assert lab.calls == [] and not lab.gh()


# ---- merging: one set of gates for both forges (the bounce) ----------------------------------
#
# Every test below goes through `propose.merge`, the call the Merger makes. None of them
# calls a GitLab-only merge: there is none.


def _lab_repo(tmp_path, monkeypatch, **lab):
    repo = _repo(tmp_path, "https://gitlab.com/acme/widget.git")
    _bind(_Box())
    return repo, _GitLab(**lab).install(monkeypatch)


def _merge(repo, selector=MR_URL.format(3), **kw):
    kw = {"reviewed": HEAD, "green": {HEAD}, "branch": "gb/x", **kw}
    return propose_mod.merge(repo, "GRPH-1", selector, **kw)


def test_merge_is_pinned_to_the_reviewed_head_with_suite_green(tmp_path, monkeypatch):
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr(title="Draft: GRPH-1: t")])
    out = _merge(repo)
    assert out.ok and out.commit == LANDED, out.reason
    assert {"head=reviewed", "ci=suite_green", "marked-ready", "merged"} <= set(out.checked)
    [call] = lab.did("PUT", "/3/merge")
    assert call[3] == {"sha": HEAD, "squash": True, "should_remove_source_branch": False}
    assert lab.mrs[3]["title"] == "GRPH-1: t"  # out of draft before the merge
    assert {c[4] for c in lab.calls} == {TOKEN} and not lab.gh()


def test_a_branch_selector_finds_the_open_merge_request(tmp_path, monkeypatch):
    repo, lab = _lab_repo(tmp_path, monkeypatch,
                          mrs=[_mr(2, state="closed", sha=OTHER), _mr(3)])
    out = _merge(repo, "gb/x")
    assert out.ok and out.url == MR_URL.format(3), out.reason
    assert lab.did("PUT", "/3/merge") and not lab.did("PUT", "/2/merge")


def test_merge_refuses_a_head_that_is_not_the_reviewed_commit(tmp_path, monkeypatch):
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr(sha=OTHER)])
    out = _merge(repo, green={HEAD, OTHER})
    assert not out.ok and out.rereview and "is not the reviewed commit" in out.reason
    assert not lab.did("PUT", "/merge") and not lab.gh()


def test_a_merged_request_whose_head_is_not_the_reviewed_commit_is_not_ok(
        tmp_path, monkeypatch):
    """The bounce, (1): #1505 on GitLab. A person merged a head the review never saw. No
    merge receipt: the result is not ok, and is the uncovered skip the Merger writes down."""
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[
        _mr(sha=OTHER, state="merged", status="not_open", merge_commit_sha=LANDED)])
    out = _merge(repo, green={HEAD, OTHER}, paths=["src/a.py"])
    assert not out.ok and out.uncovered and out.skipped
    assert "which is not the reviewed commit" in out.reason and OTHER[:12] in out.reason
    assert not lab.did("PUT", "/merge") and not lab.gh()


@pytest.mark.parametrize("landed,expect", [
    ({"merge_commit_sha": LANDED}, LANDED),
    ({"merge_commit_sha": None, "squash_commit_sha": "d" * 40}, "d" * 40),
    ({"merge_commit_sha": None, "squash_commit_sha": None}, HEAD),  # fast-forward
])
def test_a_merged_request_at_the_reviewed_head_is_recorded_with_what_landed(
        tmp_path, monkeypatch, landed, expect):
    repo, lab = _lab_repo(tmp_path, monkeypatch,
                          mrs=[_mr(state="merged", status="not_open", **landed)])
    out = _merge(repo)
    assert out.ok and out.commit == expect and out.checked == ("state=MERGED",)
    assert not lab.did("PUT", "/merge")


def test_a_merge_request_touching_an_uncovered_file_is_refused(tmp_path, monkeypatch):
    """The bounce, (2): a file neither this item's touchpoints nor another signed-off
    item's cover is work nobody reviewed. Refused naming it; covered, it merges."""
    files = {3: ["src/a.py", "src/b.py"]}
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr()], files=files)
    out = _merge(repo, paths=["src/a.py"])
    assert not out.ok and "outside GRPH-1's touchpoints" in out.reason
    assert "src/b.py" in out.reason and "src/a.py" not in out.reason
    assert lab.did("GET", "/3/diffs") and not lab.did("PUT", "/merge")
    asked: list[int] = []

    def covering():
        asked.append(1)
        return ["src/b.py"]
    out = _merge(repo, paths=["src/a.py"], covering=covering)
    assert out.ok and asked == [1] and "files-within-touchpoints" in out.checked, out.reason


def test_an_uncovered_file_on_a_later_page_of_the_diff_is_still_found(tmp_path, monkeypatch):
    files = {3: [f"src/a/{n}.py" for n in range(gitlab_remote.PAGE + 20)] + ["other/z.py"]}
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr()], files=files)
    out = _merge(repo, paths=["src/a/*"])
    assert not out.ok and "other/z.py" in out.reason
    assert [c[2]["page"] for c in lab.did("GET", "/3/diffs")] == ["1", "2"]
    assert not lab.did("PUT", "/merge")


@pytest.mark.parametrize("count", ["1000+", "3"])
def test_a_diff_gitlab_did_not_list_whole_is_an_error_not_a_pass(
        tmp_path, monkeypatch, count):
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr(changes_count=count)],
                          files={3: ["src/a.py"]})
    out = _merge(repo, paths=["src/a.py"])
    assert not out.ok and "could not read every changed file" in out.reason
    assert count in out.reason and not lab.did("PUT", "/merge")


def test_merge_refuses_a_head_without_suite_green(tmp_path, monkeypatch):
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr()])
    out = _merge(repo, green=set())
    assert not out.ok and "CI has not attested suite_green" in out.reason
    assert not lab.did("PUT", "/merge")


def test_a_red_suite_on_the_head_blocks_even_with_full_local_receipts(tmp_path, monkeypatch):
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr()])
    out = _merge(repo, green=set(), red={HEAD}, local_full=True)
    assert not out.ok and "suite_green FAILED" in out.reason
    assert not lab.did("PUT", "/merge")


def test_a_merge_into_the_release_ref_needs_scans_clean_on_the_head(tmp_path, monkeypatch):
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr()])
    out = _merge(repo, release="main")
    assert not out.ok and "CI has not attested scans_clean" in out.reason
    assert not lab.did("PUT", "/merge")
    failed = [propose_mod.ScanVerdict(commit=HEAD, passed=False, detail="bandit backend/")]
    out = _merge(repo, release="main", scans=failed)
    assert not out.ok and "scans_clean failed" in out.reason and not lab.did("PUT", "/merge")
    out = _merge(repo, release="main",
                 scans=[propose_mod.ScanVerdict(commit=HEAD, passed=True)])
    assert out.ok and "scans_clean=head" in out.checked, out.reason


def test_the_sibling_at_the_reviewed_commit_is_merged_and_the_other_is_closed(
        tmp_path, monkeypatch):
    """Sibling handling (GRPH-1219) on GitLab: the selected request moved; the item's other
    one is at the signed-off commit. That one merges, the moved one is closed as superseded."""
    repo, lab = _lab_repo(tmp_path, monkeypatch,
                          mrs=[_mr(3, sha=OTHER), _mr(4, branch="gb/x-2")])
    out = _merge(repo, siblings=[MR_URL.format(3), MR_URL.format(4)])
    assert out.ok and out.url == MR_URL.format(4) and out.commit == LANDED, out.reason
    assert lab.did("PUT", "/4/merge") and not lab.did("PUT", "/3/merge")
    assert out.closed == ("!3",) and lab.mrs[3]["state"] == "closed"
    [note] = lab.did("POST", "/3/notes")
    assert note[3] == {"body": "Superseded by !4"}


def test_a_stale_migration_is_renumbered_before_the_merge(tmp_path, monkeypatch):
    """The bounce, (3): the renumber runs for a GitLab request too, and the merge waits for
    CI on the commit it pushed."""
    from gbfleet import migration_renumber
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr()])
    seen: list[tuple] = []

    def renumber(path, base_rev, head, branch):
        seen.append((base_rev, head, branch))
        return migration_renumber.Attempt(action="pushed")
    monkeypatch.setattr(migration_renumber, "renumber_for_merge", renumber)
    out = _merge(repo)
    assert seen == [("origin/main", HEAD, "gb/x")]
    assert out.pending and not out.ok and "migration-renumbered" in out.checked
    assert not lab.did("PUT", "/merge")


@pytest.mark.parametrize("status,pending,skipped,says", [
    ("checking", False, False, "not mergeable yet"),
    ("ci_still_running", False, False, "a required check is still running"),
    ("not_approved", False, True, "branch protection blocks it"),
    ("need_rebase", True, False, "has been rebased"),
    ("some_status_from_the_future", False, False, "not mergeable yet"),
])
def test_gitlabs_merge_status_is_held_or_refused_as_githubs_is(
        tmp_path, monkeypatch, status, pending, skipped, says):
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr(status=status)])
    out = _merge(repo)
    assert not out.ok and says in out.reason, out.reason
    assert (out.pending, out.skipped) == (pending, skipped)
    assert bool(lab.did("PUT", "/3/rebase")) == (status == "need_rebase")
    if status != "need_rebase":
        assert f"GitLab says {status}" in out.reason
    assert not lab.did("PUT", "/merge")


def test_a_rebase_gitlab_would_not_queue_is_not_read_as_a_file_conflict(
        tmp_path, monkeypatch):
    """`409 Conflict` from the rebase call means one is already running. Reading the word
    as conflicting files would bounce a signed-off item for nothing."""
    repo, lab = _lab_repo(tmp_path, monkeypatch,
                          mrs=[_mr(status="need_rebase", rebase_refused=True)])
    out = _merge(repo)
    assert not out.ok and not out.conflicts and not out.rereview
    assert "GitLab did not rebase the merge request" in out.reason and "409" in out.reason


def test_a_conflicted_merge_request_names_conflicts(tmp_path, monkeypatch):
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr(status="conflict")])
    out = _merge(repo)
    assert not out.ok and out.conflicts and "conflicts with the base" in out.reason
    assert not lab.did("PUT", "/merge")


def test_a_merge_request_from_a_fork_is_not_merged(tmp_path, monkeypatch):
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr(source_project_id=9)])
    out = _merge(repo)
    assert out.skipped and "fork" in out.reason and not lab.did("PUT", "/merge")


def test_a_push_between_the_gates_and_the_merge_is_refused_by_the_pin(tmp_path, monkeypatch):
    """GitLab refuses a `sha` that is no longer the head. That is a terminal miss in the
    connector's words, which the Merger takes out of `done` as it does `gh pr merge failed`."""
    from gbfleet import supervisor
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr()])
    real = lab.run

    def push_first(argv, *a, **kw):
        if any(str(x).endswith("/3/merge") for x in argv):
            lab.mrs[3]["sha"] = OTHER
        return real(argv, *a, **kw)
    monkeypatch.setattr(subprocess, "run", push_first)
    out = _merge(repo)
    assert not out.ok and out.skipped and out.reason.startswith(gitlab_remote.MERGE_FAILED)
    assert "409" in out.reason and lab.mrs[3]["state"] == "opened"
    assert supervisor._should_leave_done(out)


def test_a_merge_with_no_token_is_held_and_names_the_holder(tmp_path, monkeypatch):
    """No token from the holder: the item is not skipped and not taken out of `done`; the
    reason is the box's, naming the holder. No GitLab call, no `gh`."""
    from gbfleet import supervisor
    repo = _repo(tmp_path, "https://gitlab.com/acme/widget.git")
    _bind(_Box(refusal="no GitLab token from the holder (the org) for gitlab.com/acme/widget: "
                       "gitlab_token_unavailable"))
    lab = _GitLab(mrs=[_mr()]).install(monkeypatch)
    out = _merge(repo)
    assert not out.ok and not out.skipped and not out.pending
    assert out.reason.startswith(gitlab_remote.TOKEN_MISSING)
    assert "holder (the org)" in out.reason and "gh was not tried" in out.reason
    assert not supervisor._should_leave_done(out)
    assert lab.calls == [] and not lab.gh()


def test_a_gitlab_that_did_not_answer_is_held_not_read_as_no_merge_request(
        tmp_path, monkeypatch):
    from gbfleet import supervisor
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr()], broken="500 Internal Server Error")
    out = _merge(repo)
    assert not out.ok and not out.skipped and out.reason.startswith(gitlab_remote.UNREADABLE)
    assert "no PR for" not in out.reason and not supervisor._should_leave_done(out)
    assert not lab.gh()


def test_a_recorded_request_that_is_gone_falls_back_to_the_branch(tmp_path, monkeypatch):
    """GRPH-1348 on GitLab: the recorded URL 404s and the branch still has a request."""
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr(4)])
    out = _merge(repo, MR_URL.format(404))
    assert out.ok and out.url == MR_URL.format(4), out.reason
    repo2, _ = _lab_repo(tmp_path / "none", monkeypatch)
    out = _merge(repo2, MR_URL.format(404))
    assert out.skipped and out.reason.startswith("no PR for")


def test_a_url_of_another_project_is_not_this_projects_merge_request(tmp_path, monkeypatch):
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr()])
    pr, err = propose_mod.view(repo, "https://gitlab.com/acme/other/-/merge_requests/3")
    assert pr is None and err.startswith("no PR for") and lab.calls == []


def test_no_glab_holds_the_merge_and_does_not_fall_back_to_gh(tmp_path, monkeypatch):
    repo, lab = _lab_repo(tmp_path, monkeypatch, mrs=[_mr()])
    monkeypatch.setattr(gitlab_remote, "find", lambda: "")
    out = _merge(repo)
    assert not out.ok and not out.skipped
    assert "glab" in out.reason and "gh was not tried" in out.reason
    assert lab.calls == [] and not lab.gh()


def test_a_merge_request_receipt_is_a_selector_and_a_sibling():
    item = {"branch": "gb/x", "evidence": [
        {"kind": "url", "url": MR_URL.format(3), "detail": "draft PR opened by gbfleet for gb/x"},
        {"kind": "url", "url": MR_URL.format(4), "detail": "draft PR opened by gbfleet for gb/y"},
    ]}
    assert propose_mod.pr_selector(item) == MR_URL.format(3)
    assert propose_mod.pr_receipts(item) == [MR_URL.format(3), MR_URL.format(4)]


def test_the_grant_is_asked_once_inside_its_expiry(tmp_path):
    box = _Box()
    _bind(box)
    assert gitlab_remote.current() is not None
    assert gitlab_remote.current() is not None
    assert box.asks == 1


def test_a_push_rewrites_only_the_granted_project_with_the_token(tmp_path):
    repo = _repo(tmp_path, "git@gitlab.com:acme/widget.git")
    _bind(_Box())
    env = gitlab_remote.overlay_env({}, repo)
    assert env["GIT_CONFIG_KEY_0"] == (
        f"url.https://oauth2:{TOKEN}@gitlab.com/acme/widget.git.insteadOf")
    assert env["GIT_CONFIG_VALUE_0"] == "git@gitlab.com:acme/widget.git"
    other = _repo(tmp_path / "o", "git@gitlab.com:acme/other.git")
    assert gitlab_remote.overlay_env({}, other) == {}


def test_a_self_hosted_host_the_box_named_is_gitlab(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://git.acme.dev/acme/widget.git")
    assert gitlab_remote.remote(repo) is None  # not known yet: GitHub's rules apply
    _bind(_Box(base_url="https://git.acme.dev"))
    gitlab_remote.current()
    assert gitlab_remote.remote(repo) == ("git.acme.dev", "acme/widget")
    monkeypatch.setenv(gitlab_remote.HOSTS_ENV, "code.example.org")
    assert gitlab_remote.remote(_repo(tmp_path / "e", "https://code.example.org/a/b")) == (
        "code.example.org", "a/b")


def test_a_github_repository_stays_on_gh(tmp_path, monkeypatch):
    from gbfleet import github_rate
    monkeypatch.setattr(github_rate, "gate", lambda *a, **kw: None)
    monkeypatch.setattr(github_rate, "note", lambda *a, **kw: None)
    repo = _repo(tmp_path, "https://github.com/acme/widget.git")
    calls = _no_gh(monkeypatch)
    assert gitlab_remote.refusal(repo) is None
    propose_mod._gh(repo, "pr", "list")
    assert calls and calls[-1][:3] == ["gh", "pr", "list"]


def test_the_token_is_never_in_the_grants_repr():
    box = _Box()
    _bind(box)
    assert TOKEN not in repr(gitlab_remote.current())


def test_no_glab_names_it_and_does_not_fall_back_to_gh(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://gitlab.com/acme/widget.git")
    lab = _GitLab().install(monkeypatch)
    monkeypatch.setattr(gitlab_remote, "find", lambda: "")
    _bind(_Box())
    out = propose_mod.propose(repo, "gb/x", "main", title="t", body="b")
    assert not out.ok and "glab" in out.reason and "gh was not tried" in out.reason
    assert lab.calls == [] and not lab.gh()
