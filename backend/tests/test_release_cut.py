"""Cutting a named Graphban version is stamp then publish (GRPH-656).

The loop that was reconstructed each time: write three version files, merge,
pack a tarball, attach it to a GitHub Release (not the source zip), then
Settings → Updates → Install. A helper that stamps while publish still packs
cwd, or creates a GitHub Release with no tarball, is that session wearing
script clothes.
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "scripts"))
import graphban_release as rel  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parents[2]
VER, NEXT = "2026.09.4", "2026.09.5"


@pytest.fixture(autouse=True)
def isolated_graphban_home(tmp_path, monkeypatch):
    """Keep `server_config` off this machine's `~/.graphban`.

    A box that has run `gban setup` has a real URL and key. `publish` then
    records the cut against that server, and the suite's resolver refuses the
    live host (GRPH-2387). CI has no such home, so the same tests stay green
    there. Tests that mean to stub the record pass `record=` themselves.
    """
    home = tmp_path / "graphban-home"
    home.mkdir()
    monkeypatch.setenv("GRAPHBAN_HOME", str(home))
    for var in ("GRAPHBAN_URL", "GRAPHBAN_API_KEY", "GRAPHBAN_PROJECT"):
        monkeypatch.delenv(var, raising=False)


def _git(repo: pathlib.Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def make_src(tmp_path: pathlib.Path, *, version: str = VER) -> pathlib.Path:
    src = tmp_path / "src"
    (src / "backend" / "app").mkdir(parents=True)
    (src / "web").mkdir()
    (src / "fleet").mkdir()
    (src / "backend" / "app" / "version.py").write_text(
        f'__version__ = "{version}"\n', encoding="utf-8")
    (src / "backend" / "pyproject.toml").write_text(
        f'[project]\nname = "graphban-api"\nversion = "{version}"\n',
        encoding="utf-8")
    (src / "web" / "package.json").write_text(
        f'{{\n  "name": "graphban-web",\n  "version": "{version}"\n}}\n',
        encoding="utf-8")
    # A second package sorts before graphban-api on purpose: a stamp anchored on a bare
    # `version = "…"` would rewrite that one instead, and this tree would not notice (GRPH-1933).
    (src / "backend" / "uv.lock").write_text(
        'version = 1\n'
        '\n'
        '[[package]]\n'
        'name = "alembic"\n'
        'version = "1.13.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        '\n'
        '[[package]]\n'
        'name = "graphban-api"\n'
        f'version = "{version}"\n'
        'source = { editable = "." }\n',
        encoding="utf-8")
    (src / "fleet" / "pyproject.toml").write_text(
        '[project]\nname = "graphban-fleet"\nversion = "0.1.0"\n',
        encoding="utf-8")
    return src


def make_git_src(tmp_path: pathlib.Path, *, version: str = VER) -> pathlib.Path:
    src = make_src(tmp_path, version=version)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True,
                   capture_output=True)
    _git(src, "init")
    _git(src, "config", "user.email", "rel@test")
    _git(src, "config", "user.name", "rel")
    _git(src, "config", "commit.gpgsign", "false")
    _git(src, "checkout", "-b", "main")
    _git(src, "add", "-A")
    _git(src, "commit", "-m", f"stamp {version}")
    _git(src, "remote", "add", "origin", str(origin))
    _git(src, "push", "-u", "origin", "main")
    return src


class FakeGH:
    def __init__(self, releases: dict | None = None):
        self.releases = dict(releases or {})
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(list(args))
        argv = list(args)
        if argv[:2] == ["release", "view"]:
            tag = argv[2]
            body = self.releases.get(tag)
            if body is None:
                return subprocess.CompletedProcess(argv, 1, "", "not found")
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(body), "")
        if argv[:2] == ["release", "create"]:
            tag = argv[2]
            files = _create_files(argv)
            # What `gh release create` records. Drop `--prerelease` and the view comes
            # back as a final release, which publish must refuse.
            self.releases[tag] = {
                "tagName": tag,
                "isDraft": "--draft" in argv or "--draft=true" in argv,
                "isPrerelease": "--prerelease" in argv and "--prerelease=false" not in argv,
                "assets": [{"name": pathlib.Path(f).name} for f in files],
            }
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["release", "upload"]:
            tag = argv[2]
            name = pathlib.Path(argv[3]).name
            rels = self.releases.setdefault(tag, {
                "tagName": tag, "isDraft": False, "isPrerelease": False,
                "assets": [],
            })
            rels["assets"] = [a for a in rels["assets"] if a["name"] != name]
            rels["assets"].append({"name": name})
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 1, "", "unexpected")


def _create_files(argv: list[str]) -> list[str]:
    """Positional files after `release create TAG`, skipping flag values.

    `--title 2026.09.4` is the same string as TAG; taking every non-flag token
    would record the title as an asset and hide a missing tarball.
    """
    files: list[str] = []
    skip = False
    takes = {"--title", "--target", "--notes"}
    for a in argv[3:]:
        if skip:
            skip = False
            continue
        if a in takes:
            skip = True
            continue
        if a.startswith("-"):
            continue
        files.append(a)
    return files


# ---- next / stamp ----------------------------------------------------------------

def test_next_same_month_increments_n():
    assert rel.next_calver(VER, dt.date(2026, 9, 2), set()) == NEXT


def test_next_new_month_resets_n():
    assert rel.next_calver(VER, dt.date(2026, 10, 1), set()) == "2026.10.1"


def test_next_skips_a_tag_that_already_exists():
    assert rel.next_calver(VER, dt.date(2026, 9, 2), {NEXT}) == "2026.09.6"


def test_next_placeholder_starts_this_month():
    assert rel.next_calver("0.1.0", dt.date(2026, 9, 2), set()) == "2026.09.1"


def test_stamp_writes_the_version_files_and_not_fleet(tmp_path):
    src = make_src(tmp_path)
    written = rel.stamp(src, NEXT)
    assert [p.as_posix() for p in written] == [
        "backend/app/version.py",
        "backend/pyproject.toml",
        "backend/uv.lock",
        "web/package.json",
    ]
    assert rel.read_stamped(src) == NEXT
    assert f'version = "{NEXT}"' in (src / "backend/pyproject.toml").read_text()
    assert f'"version": "{NEXT}"' in (src / "web/package.json").read_text()
    # GRPH-1933: the lock carries a copy of the same scalar, and stamping pyproject alone
    # is what left `uv lock --check` red on main.
    lock = (src / "backend/uv.lock").read_text(encoding="utf-8")
    assert f'name = "graphban-api"\nversion = "{NEXT}"' in lock
    assert 'name = "alembic"\nversion = "1.13.0"' in lock, "stamped a dependency, not the project"
    fleet = (src / "fleet/pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.1.0"' in fleet
    assert NEXT not in fleet


def test_stamp_refuses_a_tree_with_no_lock(tmp_path):
    """A missing lock means the scalar cannot be kept in step. That is a refusal, not a
    silent skip: an absence must not read as a stamped tree."""
    src = make_src(tmp_path)
    (src / "backend/uv.lock").unlink()
    with pytest.raises(ValueError, match="uv.lock is missing"):
        rel.stamp(src, NEXT)
    assert rel.read_stamped(src) == VER, "wrote the other files before refusing"


def test_stamp_refuses_placeholder(tmp_path):
    src = make_src(tmp_path)
    with pytest.raises(ValueError, match="placeholder"):
        rel.stamp(src, "0.1.0")
    assert rel.read_stamped(src) == VER


def test_stamp_refuses_v_prefix(tmp_path, capsys):
    src = make_src(tmp_path)
    rc = rel.cmd_stamp(src, "v2026.09.5", today=dt.date(2026, 9, 2))
    assert rc == 1
    assert "no v prefix" in capsys.readouterr().err
    assert rel.read_stamped(src) == VER


def test_stamp_refuses_not_after_current(tmp_path):
    src = make_src(tmp_path)
    with pytest.raises(ValueError, match="not after"):
        rel.stamp(src, VER)
    with pytest.raises(ValueError, match="not after"):
        rel.stamp(src, "2026.08.9")


def test_cmd_stamp_prints_publish_next_step(tmp_path, capsys):
    src = make_src(tmp_path)
    assert rel.cmd_stamp(src, None, today=dt.date(2026, 9, 2)) == 0
    out = capsys.readouterr().out
    assert NEXT in out
    assert "python3 scripts/graphban_release.py publish" in out
    assert "Fleet stays 0.1.0" in out


# ---- publish is the CALL ---------------------------------------------------------

def test_THE_CALL_publish_packs_the_ref_not_cwd_and_attaches_the_tarball(tmp_path):
    """Drop `--target sha` or pack HEAD, and a dirty worktree becomes the cut.

    Drop the tarball from `gh release create` and GitHub ships a source zip
    Updates Install cannot apply — that was 2026.09.1.
    """
    src = make_git_src(tmp_path)
    sha = subprocess.run(
        ["git", "-C", str(src), "rev-parse", "origin/main"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    (src / "backend" / "app" / "dirty.py").write_text("uncommitted\n", encoding="utf-8")
    seen: list[tuple[str, pathlib.Path, bool]] = []
    out = tmp_path / "dist"

    def pack(ref, dest, api_only=False):
        seen.append((ref, dest, api_only))
        dest.mkdir(parents=True, exist_ok=True)
        (dest / rel.asset_name(VER)).write_bytes(b"tarball")
        return 0

    gh = FakeGH()
    recorded: list[tuple[str, str]] = []

    def record(version, commit, commits, *, published_at):
        recorded.append((version, commit))
        return None

    rc = rel.cmd_publish(
        src, None, ref="origin/main", out=out, fetch=False, api_only=False,
        dry_run=False, pack=pack, gh_run=gh, record=record,
    )
    assert rc == 0
    assert recorded == [(VER, sha)]
    assert seen, "pack was not called"
    assert seen[0][0] == sha
    assert seen[0][0] != "HEAD"
    create = [c for c in gh.calls if c[:2] == ["release", "create"]]
    assert create, f"no gh release create: {gh.calls}"
    argv = create[0]
    assert rel.asset_name(VER) in " ".join(argv)
    assert "--target" in argv
    assert sha in argv
    assert "--prerelease" in argv
    assert "--latest=false" in argv
    assert "--latest" not in argv
    assert "--draft" not in argv
    assert VER in gh.releases
    assert gh.releases[VER]["isPrerelease"] is True
    assert gh.releases[VER]["isDraft"] is False
    assert rel.asset_name(VER) in rel.release_assets(gh.releases[VER])


def test_publish_refuses_when_ref_is_not_stamped_that_version(tmp_path, capsys):
    src = make_git_src(tmp_path, version=VER)
    rc = rel.cmd_publish(
        src, NEXT, ref="origin/main", out=tmp_path / "dist", fetch=False,
        api_only=True, dry_run=True, pack=lambda *a, **k: 1, gh_run=FakeGH(),
    )
    assert rc == 1
    assert "not 2026.09.5" in capsys.readouterr().err


def test_publish_refuses_a_release_that_already_has_the_tarball(tmp_path, capsys):
    src = make_git_src(tmp_path)
    gh = FakeGH({VER: {
        "tagName": VER, "isDraft": False, "isPrerelease": False,
        "assets": [{"name": rel.asset_name(VER)}],
    }})
    packed = []
    rc = rel.cmd_publish(
        src, None, ref="origin/main", out=tmp_path / "dist", fetch=False,
        api_only=True, dry_run=False,
        pack=lambda *a, **k: packed.append(1) or 0,
        gh_run=gh,
    )
    assert rc == 1
    assert packed == []
    assert "already has" in capsys.readouterr().err


def test_publish_uploads_when_the_release_exists_without_the_tarball(tmp_path):
    """2026.09.1 was a tag whose GitHub Release had no packed asset.

    Resume stays on Beta: the existing release is a pre-release. A final one is
    not this path.
    """
    src = make_git_src(tmp_path)
    gh = FakeGH({VER: {
        "tagName": VER, "isDraft": False, "isPrerelease": True,
        "assets": [{"name": "source.zip"}],
    }})
    out = tmp_path / "dist"

    def pack(ref, dest, api_only=False):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / rel.asset_name(VER)).write_bytes(b"tarball")
        return 0

    rc = rel.cmd_publish(
        src, None, ref="origin/main", out=out, fetch=False, api_only=True,
        dry_run=False, pack=pack, gh_run=gh,
    )
    assert rc == 0
    uploads = [c for c in gh.calls if c[:2] == ["release", "upload"]]
    assert uploads
    assert rel.asset_name(VER) in rel.release_assets(gh.releases[VER])
    creates = [c for c in gh.calls if c[:2] == ["release", "create"]]
    assert creates == []


def test_THE_CALL_publish_refuses_a_release_that_is_not_a_prerelease(tmp_path, capsys):
    """Drop the channel check, and an existing Stable release gets the tarball.

    `/releases/latest` would then advertise the cut. The fake is a final release
    with no asset — the old resume path.
    """
    src = make_git_src(tmp_path)
    gh = FakeGH({VER: {
        "tagName": VER, "isDraft": False, "isPrerelease": False,
        "assets": [{"name": "source.zip"}],
    }})
    packed = []
    rc = rel.cmd_publish(
        src, None, ref="origin/main", out=tmp_path / "dist", fetch=False,
        api_only=True, dry_run=False,
        pack=lambda *a, **k: packed.append(1) or 0,
        gh_run=gh,
    )
    assert rc == 1
    assert packed == []
    err = capsys.readouterr().err
    assert "not a Beta pre-release" in err
    assert "Stable" in err
    assert not any(c[:2] == ["release", "upload"] for c in gh.calls)
    assert not any(c[:2] == ["release", "create"] for c in gh.calls)


def test_THE_CALL_a_missing_prerelease_mark_is_not_beta(tmp_path, capsys):
    """Pop `isPrerelease`. `if body.get("isPrerelease") is not False` treats a
    missing mark as Beta and publishes. Absence is not a pre-release.
    """
    src = make_git_src(tmp_path)

    class QuietGH(FakeGH):
        def __call__(self, args):
            proc = FakeGH.__call__(self, args)
            if args[:2] == ["release", "view"] and proc.returncode == 0:
                body = json.loads(proc.stdout)
                body.pop("isPrerelease", None)
                return subprocess.CompletedProcess(args, 0, json.dumps(body), "")
            return proc

    gh = QuietGH()
    rc = rel.cmd_publish(
        src, None, ref="origin/main", out=tmp_path / "dist", fetch=False,
        api_only=True, dry_run=False,
        pack=lambda ref, dest, api_only=False: (
            dest.mkdir(parents=True, exist_ok=True),
            (dest / rel.asset_name(VER)).write_bytes(b"tarball"),
            0,
        )[-1],
        gh_run=gh,
    )
    assert rc == 1
    assert "did not say" in capsys.readouterr().err


def test_publish_dry_run_names_a_pre_release_and_not_latest(tmp_path, capsys):
    src = make_git_src(tmp_path)
    rc = rel.cmd_publish(
        src, None, ref="origin/main", out=tmp_path / "dist", fetch=False,
        api_only=True, dry_run=True, pack=lambda *a, **k: 1, gh_run=FakeGH(),
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "--prerelease" in out and "--latest=false" in out
    assert "would not mark it latest" in out
    assert "--latest " not in out


def test_publish_does_not_create_a_github_release_when_pack_fails(tmp_path, capsys):
    src = make_git_src(tmp_path)
    gh = FakeGH()
    rc = rel.cmd_publish(
        src, None, ref="origin/main", out=tmp_path / "dist", fetch=False,
        api_only=True, dry_run=False,
        pack=lambda *a, **k: 1,
        gh_run=gh,
    )
    assert rc == 1
    assert gh.calls[:1][0][:2] == ["release", "view"]
    assert not any(c[:2] == ["release", "create"] for c in gh.calls)
    assert "source zip is not a substitute" in capsys.readouterr().err


def test_previous_tag_is_the_latest_earlier_calver():
    tags = {"2026.09.5", "2026.09.6", "2026.09.7", "not-a-cut"}
    assert rel.previous_tag("2026.09.8", tags) == "2026.09.7"
    assert rel.previous_tag("2026.09.1", tags) is None
    assert rel.previous_tag("2026.09.8", set()) is None


def test_parse_change_note_uses_the_pr_title_and_skips_the_stamp():
    got = rel.parse_change_note(
        "Merge pull request #576 from asc-me/feat/observe-live-page",
        "live: Observe Live page — humans, leases, recorded PRs (GRPH-673)\n",
    )
    assert got == ("576", "live: Observe Live page — humans, leases, recorded PRs (GRPH-673)")
    assert rel.parse_change_note(
        "Merge pull request #583 from asc-me/chore/stamp-2026.09.8",
        "stamp: 2026.09.8\n",
    ) is None
    assert rel.parse_change_note(
        "Merge pull request #583 from asc-me/chore/stamp-2026.09.8",
        "Stamp product version 2026.09.8\n",
    ) is None


def test_parse_change_note_reads_a_squash_subject_not_its_pr_body(tmp_path):
    """GRPH-891. The title is the SUBJECT on a squash; the body is the PR description.

    Reading the body's first line here — which is what the merge-only parser did for
    every shape — puts the opening sentence of a PR description in the changelog.
    """
    got = rel.parse_change_note(
        "GRPH-886: until seeds the glob after review (#801)",
        "This PR fixes the divvy so that a member in review occupies its glob.\n",
    )
    assert got == ("801", "GRPH-886: until seeds the glob after review")

    # A squash with no PR number at all is still a landing, and still has a title.
    assert rel.parse_change_note("until --base PRs target the integration branch", "") == (
        "", "until --base PRs target the integration branch")

    # The stamp is this cut, whichever way it landed.
    assert rel.parse_change_note("Stamp product version 2026.09.27 (#798)", "") is None


def test_notes_name_an_empty_interval_and_a_missing_previous():
    first = rel.notes_for(VER, "abc1234", previous=None, changes=[])
    assert "first named cut" in first
    assert "- #" not in first
    empty = rel.notes_for(NEXT, "abc1234", previous=VER, changes=[])
    assert f"Nothing landed on first-parent between `{VER}`" in empty
    unmeasured = rel.notes_for(NEXT, "abc1234", previous=VER, changes=None)
    assert "unmeasured" in unmeasured
    assert "not empty" in unmeasured


def test_notes_list_merges_since_the_previous_cut():
    body = rel.notes_for(
        NEXT, "abc1234", previous=VER,
        changes=[("576", "live: Observe Live page"), ("580", "docs: PRD-33")],
    )
    assert f"**Since {VER}**" in body
    assert "- #576 live: Observe Live page" in body
    assert "- #580 docs: PRD-33" in body
    assert "abc1234" in body
    assert rel.asset_name(NEXT) in body


def _merge_pr(src: pathlib.Path, *, branch: str, number: str, title: str,
              filename: str) -> None:
    _git(src, "checkout", "-b", branch)
    (src / "backend" / "app" / filename).write_text(f"{title}\n", encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "commit", "-m", title)
    _git(src, "checkout", "main")
    _git(src, "merge", "--no-ff", branch,
         "-m", f"Merge pull request #{number} from asc-me/{branch}",
         "-m", title)


def _direct_commit(src: pathlib.Path, *, title: str, filename: str) -> None:
    """No PR number at all. Rare, but `6f288d81` on this repo's `main` is one."""
    (src / "backend" / "app" / filename).write_text(f"{title}\n", encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "commit", "-m", title)


def _squash_pr(src: pathlib.Path, *, branch: str, number: str, title: str,
               filename: str, body: str = "") -> None:
    """How this repository has landed work since 2026-09-10 (GRPH-891).

    `git merge --squash` is what GitHub's squash button does: ONE non-merge commit on
    `main`, subject `<PR title> (#NNN)`, body the PR description. `--merges` cannot see it.
    """
    _git(src, "checkout", "-b", branch)
    (src / "backend" / "app" / filename).write_text(f"{title}\n", encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "commit", "-m", f"wip on {branch}")
    _git(src, "checkout", "main")
    _git(src, "merge", "--squash", branch)
    args = ["commit", "-m", f"{title} (#{number})"]
    if body:
        args += ["-m", body]
    _git(src, *args)


def test_list_changes_reads_merges_and_squashes_in_one_interval(tmp_path):
    """GRPH-891. An interval spanning 2026-09-10 contains both shapes; so does this one."""
    src = make_git_src(tmp_path, version=VER)
    _git(src, "tag", "-a", VER, "-m", VER)
    _merge_pr(src, branch="feat/live", number="576",
              title="live: Observe Live page", filename="live.py")
    _squash_pr(src, branch="feat/other", number="580", title="docs: PRD-33",
               filename="prd.md", body="Rewrites the PRD-33 section on live feeds.")
    _direct_commit(src, title="until --base PRs target the integration branch",
                   filename="base.py")
    _merge_pr(src, branch="chore/stamp-2026.09.5", number="583",
              title="stamp: 2026.09.5", filename="stamp.txt")
    _squash_pr(src, branch="chore/stamp-2026.09.6", number="584",
               title="Stamp product version 2026.09.6", filename="stamp6.txt")
    got = rel.list_changes(src, VER, "HEAD")
    assert got == [
        ("576", "live: Observe Live page"),
        ("580", "docs: PRD-33"),
        ("", "until --base PRs target the integration branch"),
    ]


def test_list_changes_does_not_list_the_commits_inside_a_merged_branch(tmp_path):
    """Dropping `--merges` must not cost `--first-parent`: one entry per landing."""
    src = make_git_src(tmp_path, version=VER)
    _git(src, "tag", "-a", VER, "-m", VER)
    _git(src, "checkout", "-b", "feat/three")
    for n in ("one", "two", "three"):
        (src / "backend" / "app" / f"{n}.py").write_text(f"{n}\n", encoding="utf-8")
        _git(src, "add", "-A")
        _git(src, "commit", "-m", f"step {n}")
    _git(src, "checkout", "main")
    _git(src, "merge", "--no-ff", "feat/three",
         "-m", "Merge pull request #590 from asc-me/feat/three",
         "-m", "feat: the three steps")
    assert rel.list_changes(src, VER, "HEAD") == [("590", "feat: the three steps")]


def test_THE_CALL_publish_notes_are_the_changes_since_the_last_tag(tmp_path):
    """A boilerplate body with no change list is the old notes_for — sabotage that.

    GRPH-891: the landing here is a SQUASH, which is the shape that shipped six blank
    changelogs. Restore `--merges` in `list_changes` and this is the test that fails.
    """
    src = make_git_src(tmp_path, version=VER)
    _git(src, "tag", "-a", VER, "-m", VER)
    _git(src, "push", "origin", VER)
    _squash_pr(src, branch="feat/live", number="576",
               title="live: Observe Live page", filename="live.py",
               body="Adds the Observe Live page and its feed.")
    rel.stamp(src, NEXT)
    _git(src, "add", "-A")
    _git(src, "commit", "-m", f"Stamp product version {NEXT} (#583)")
    _git(src, "push", "origin", "main")

    out = tmp_path / "dist"

    def pack(ref, dest, api_only=False):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / rel.asset_name(NEXT)).write_bytes(b"tarball")
        return 0

    gh = FakeGH()
    rc = rel.cmd_publish(
        src, NEXT, ref="origin/main", out=out, fetch=False, api_only=True,
        dry_run=False, pack=pack, gh_run=gh,
    )
    assert rc == 0
    create = [c for c in gh.calls if c[:2] == ["release", "create"]]
    assert create
    argv = create[0]
    assert "--notes" in argv
    notes = argv[argv.index("--notes") + 1]
    assert f"**Since {VER}**" in notes
    assert "#576 live: Observe Live page" in notes
    assert "first named cut" not in notes
    # The stamp PR is this cut, not a change in it — and it squashes like everything else.
    assert "Stamp product version" not in notes


def test_dry_run_does_not_pack_or_publish(tmp_path):
    src = make_git_src(tmp_path)
    packed = []
    gh = FakeGH()
    rc = rel.cmd_publish(
        src, None, ref="origin/main", out=tmp_path / "dist", fetch=False,
        api_only=True, dry_run=True,
        pack=lambda *a, **k: packed.append(1) or 0,
        gh_run=gh,
    )
    assert rc == 0
    assert packed == []
    assert not any(c[:2] == ["release", "create"] for c in gh.calls)


# ---- the runbook is the CALL for an agent ---------------------------------------

def test_script_is_executable():
    script = REPO / "scripts" / "graphban_release.py"
    assert script.is_file()
    assert script.stat().st_mode & 0o111, "graphban_release.py is not executable"


def test_THE_CALL_ci_runs_backend_when_scripts_change():
    wf = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "- 'scripts/**'" in wf


def test_runbook_names_the_two_commands_and_the_traps():
    text = (REPO / "docs" / "release.md").read_text(encoding="utf-8")
    assert "python3 scripts/graphban_release.py stamp" in text
    assert "python3 scripts/graphban_release.py publish" in text
    assert "python3 scripts/graphban_release.py notes" in text
    assert "first-parent" in text
    assert "source zip" in text.lower()
    assert "Settings" in text and "Install" in text
    assert "fleet" in text.lower()
    assert "0.1.0" in text
    assert "does not apply" in text.lower() or "Do not apply" in text
    assert "graphban_compose_host.py" in text
    assert "linger" in text


def test_agents_map_routes_here():
    agents = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    assert "docs/release.md" in agents


def test_native_install_defers_packing_to_the_script():
    """A hardcoded `gh release upload 2026.09.N` is why every stamp rewrote this file."""
    text = (REPO / "docs" / "native-install.md").read_text(encoding="utf-8")
    assert "graphban_release.py publish" in text
    assert "gh release upload 2026.09." not in text


def test_compose_helper_unit_does_not_mention_the_docker_socket():
    unit = (REPO / "scripts" / "graphban-compose-host.service").read_text(
        encoding="utf-8")
    assert "graphban_compose_host.py" in unit
    assert " listen " in unit or " listen\\" in unit or "listen " in unit
    assert "docker.sock" not in unit
    assert "The Docker socket" not in unit
    assert "%h/graphban-src" in unit
    assert "%h/agentledger" in unit


# ---- the stamp message quotes a version it actually read (GRPH-801) ---------------------

def test_the_stamp_message_reads_the_fleet_version_rather_than_asserting_one(tmp_path):
    """It said "Fleet stays 0.1.0" as a literal, and that stopped being true the day fleet was
    cut to 0.2.0 — a generated line asserting a version nobody had looked at, which would have
    gone out on every stamp from then on saying something false and plausible.

    The support matrix has a test for exactly this defect. The commit message had none.
    """
    (tmp_path / "fleet").mkdir()
    (tmp_path / "fleet" / "pyproject.toml").write_text('[project]\nversion = "9.9.9"\n')

    assert rel.fleet_version(tmp_path) == "9.9.9"
    assert "Fleet stays 9.9.9." in rel.commit_message("2026.09.17", "2026.09.16", "9.9.9")


def test_it_says_the_true_thing_when_it_cannot_read_the_version(tmp_path):
    """A message that GUESSED would be the thing this stopped doing. Without a readable
    pyproject it states the durable fact instead — fleet is versioned separately — which
    cannot go stale."""
    assert rel.fleet_version(tmp_path) == ""

    said = rel.commit_message("2026.09.17", "2026.09.16", "")
    assert "versioned separately" in said
    assert "0.1.0" not in said and "stays" not in said


def test_the_real_repository_agrees_with_its_own_pyproject():
    """The control. The two assertions above would both pass against a helper that read the
    wrong file, so this one reads the repository's actual fleet version and expects the
    message to quote it."""
    import pathlib
    import re

    repo = pathlib.Path(__file__).resolve().parents[2]
    declared = re.search(r'^version\s*=\s*"([^"]+)"',
                         (repo / "fleet" / "pyproject.toml").read_text(), re.M).group(1)

    assert rel.fleet_version(repo) == declared
    assert declared in rel.commit_message("2026.09.17", "2026.09.16",
                                              rel.fleet_version(repo))


# ---- GRPH-2623: a patch is the next suffix of origin/stable ---------------------------

PATCH = "2026.09.4.1"


def _push_stable(src: pathlib.Path) -> None:
    _git(src, "push", "origin", "HEAD:stable")
    _git(src, "fetch", "origin", "stable")


def test_next_ignores_a_patch_suffix_and_a_patch_sorts_after_its_base():
    assert rel.next_calver("2026.12.49.1", dt.date(2026, 12, 20), set()) == "2026.12.50"
    assert rel.next_box_patch("2026.12.49", set()) == "2026.12.49.1"
    assert rel.next_box_patch("2026.12.49.1", set()) == "2026.12.49.2"
    assert rel.next_box_patch("2026.12.49", {"2026.12.49.1", "2026.12.50"}) == "2026.12.49.2"
    assert rel.parse_box_version("2026.12.49.0") is None
    assert rel.previous_tag("2026.09.4.1", {"2026.09.4", "2026.09.5"}) == "2026.09.4"
    assert rel.previous_tag("2026.09.4.2", {"2026.09.4", "2026.09.4.1"}) == "2026.09.4.1"
    assert rel.next_package_patch("0.18.76", set(), "fleet") == "0.18.76.post1"
    assert rel.next_package_patch("0.18.76", {"fleet-v0.18.76.post1"}, "fleet") == "0.18.76.post2"
    assert rel.next_package_patch("0.18.76.post1", set(), "fleet") == "0.18.76.post2"


def test_stamp_of_a_patch_is_after_the_base_and_points_at_stable(tmp_path, capsys):
    src = make_src(tmp_path)
    assert rel.cmd_stamp(src, PATCH, today=dt.date(2026, 9, 2)) == 0
    out = capsys.readouterr().out
    assert rel.read_stamped(src) == PATCH
    assert "PR into stable" in out
    assert f"publish {PATCH} --ref origin/stable" in out
    assert f"Stamp patch {PATCH}" in out
    assert 'version = "0.1.0"' in (src / "fleet/pyproject.toml").read_text()
    with pytest.raises(ValueError, match="not CalVer"):
        rel.stamp(src, "2026.09.4.0")
    with pytest.raises(ValueError, match="not after"):
        rel.stamp(src, VER)


def test_patch_refuses_when_origin_stable_is_absent(tmp_path, capsys):
    """A missing branch is not a cut from main and not a cut from cwd."""
    src = make_git_src(tmp_path)
    rc = rel.cmd_patch(src, "box", stamp_files=False, fetch=False)
    assert rc == 1
    assert "origin/stable is not in this clone" in capsys.readouterr().err
    assert rel.read_stamped(src) == VER
    rc = rel.cmd_patch(src, "box", stamp_files=True, fetch=True)
    err = capsys.readouterr().err
    assert rc == 1
    assert "could not fetch origin/stable" in err
    assert rel.read_stamped(src) == VER


def test_THE_CALL_patch_prints_the_next_suffix_and_skips_one_that_exists(tmp_path, capsys):
    """Drop include_patches and the existing .1 is invisible, so this prints .1 again."""
    src = make_git_src(tmp_path)
    _push_stable(src)
    assert rel.cmd_patch(src, "box", stamp_files=False, fetch=False) == 0
    assert capsys.readouterr().out.strip() == PATCH
    _git(src, "tag", PATCH)
    assert rel.cmd_patch(src, "box", stamp_files=False, fetch=False) == 0
    assert capsys.readouterr().out.strip() == "2026.09.4.2"


def test_patch_stamp_refuses_a_tree_that_is_not_stable(tmp_path, capsys):
    src = make_git_src(tmp_path)
    _push_stable(src)
    (src / "backend/app/version.py").write_text('__version__ = "2026.09.9"\n', encoding="utf-8")
    rc = rel.cmd_patch(src, "box", stamp_files=True, fetch=False)
    assert rc == 1
    assert "Check out stable" in capsys.readouterr().err
    assert 'version = "2026.09.4"' in (src / "backend/pyproject.toml").read_text()


def test_patch_fleet_stamps_the_post_and_not_released_with(tmp_path, capsys):
    src = make_git_src(tmp_path)
    (src / "fleet/uv.lock").write_text(
        '[[package]]\nname = "graphban-fleet"\nversion = "0.1.0"\n', encoding="utf-8")
    (src / "fleet/src/gbfleet").mkdir(parents=True)
    (src / "fleet/src/gbfleet/server_compat.py").write_text(
        'RELEASED_WITH = "2026.09.4"\n', encoding="utf-8")
    (src / "docs").mkdir()
    (src / "docs/fleet-adapters.md").write_text(
        "| `gbagent` | `gbagent 0.1.0` | **exactly `0.1.0`** |\n", encoding="utf-8")
    (src / "cli").mkdir()
    (src / "cli/pyproject.toml").write_text(
        '[project]\nname = "graphban-cli"\nversion = "0.8.44"\n', encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "commit", "-m", "package files")
    _push_stable(src)
    assert rel.cmd_patch(src, "fleet", stamp_files=False, fetch=False) == 0
    assert capsys.readouterr().out.strip() == "0.1.0.post1"
    assert rel.cmd_patch(src, "cli", stamp_files=False, fetch=False) == 0
    assert capsys.readouterr().out.strip() == "0.8.44.post1"
    assert rel.cmd_patch(src, "fleet", stamp_files=True, fetch=False) == 0
    out = capsys.readouterr().out
    assert "stamped fleet 0.1.0.post1" in out
    assert "0.1.0.post1.dev1" in out
    assert "promote fleet-v0.1.0.post1" in out
    assert "PR into stable" in out
    assert 'version = "0.1.0.post1"' in (src / "fleet/pyproject.toml").read_text()
    lock = (src / "fleet/uv.lock").read_text()
    assert 'name = "graphban-fleet"\nversion = "0.1.0.post1"' in lock
    assert 'RELEASED_WITH = "2026.09.4"' in (
        src / "fleet/src/gbfleet/server_compat.py").read_text()
    matrix = (src / "docs/fleet-adapters.md").read_text()
    assert "0.1.0.post1" in matrix
    assert "0.1.0" not in matrix.replace("0.1.0.post1", "")
    assert 'version = "0.8.44"' in (src / "cli/pyproject.toml").read_text()


def test_publish_of_a_patch_from_main_is_refused(tmp_path, capsys):
    src = make_git_src(tmp_path)
    packed = []
    rc = rel.cmd_publish(
        src, PATCH, ref="origin/main", out=tmp_path / "dist", fetch=False,
        api_only=True, dry_run=True, pack=lambda *a, **k: packed.append(1) or 0,
        gh_run=FakeGH(),
    )
    assert rc == 1
    assert "--ref origin/stable" in capsys.readouterr().err
    assert packed == []


def test_THE_CALL_publish_of_a_patch_from_stable_is_a_prerelease(tmp_path):
    """Drop `--prerelease` and the patch lands on `/releases/latest` during its soak."""
    src = make_git_src(tmp_path)
    _push_stable(src)
    assert rel.cmd_patch(src, "box", stamp_files=True, fetch=False) == 0
    _git(src, "add", "-A")
    _git(src, "commit", "-m", f"Stamp patch {PATCH}")
    _push_stable(src)
    out = tmp_path / "dist"

    def pack(ref, dest, api_only=False):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / rel.asset_name(PATCH)).write_bytes(b"tarball")
        return 0

    gh = FakeGH()
    rc = rel.cmd_publish(
        src, PATCH, ref="origin/stable", out=out, fetch=False, api_only=True,
        dry_run=False, pack=pack, gh_run=gh,
    )
    assert rc == 0
    create = [c for c in gh.calls if c[:2] == ["release", "create"]]
    assert create, gh.calls
    argv = create[0]
    assert "--prerelease" in argv and "--latest=false" in argv
    assert rel.asset_name(PATCH) in " ".join(argv)
    assert gh.releases[PATCH]["isPrerelease"] is True


def test_runbook_names_the_patch_cut():
    text = (REPO / "docs" / "release.md").read_text(encoding="utf-8")
    assert "python3 scripts/graphban_release.py patch" in text
    assert "publish 2026.12.49.1 --ref origin/stable" in text
    assert "fleet-v0.18.76.post1" in text
    assert "release.patch_soak_hours" in text
