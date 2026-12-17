"""Channels (GRPH-2620): Stable is a promoted Beta, and the bytes do not change.

A Beta box cut is a GitHub pre-release. Promoting it clears that mark and marks the
same release latest. The tarball checksum is the same, because promotion does not
pack and does not upload. A Beta fleet or CLI cut is ``X.Y.ZrcN``. The final version
is that pre-release's commit. The gban Homebrew formula follows a Stable CLI cut only.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import graphban_release as rel  # noqa: E402

BOX = "2026.12.49"
DIGEST = "sha256:4c6dae91fe4fe54af6ba19ab144497a953b987a7dd2e305803bc9e2e7d52d9f8"


def _git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def _repo(tmp_path: pathlib.Path) -> pathlib.Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "f").write_text("a\n")
    _git(repo, "add", "f")
    _git(repo, "commit", "-q", "-m", "a")
    return repo


def _commit(repo: pathlib.Path, text: str) -> str:
    (repo / "f").write_text(text)
    _git(repo, "add", "f")
    _git(repo, "commit", "-q", "-m", text)
    return _git(repo, "rev-parse", "HEAD")


class PromoteGH:
    """`gh` for one box release. `edit` flips the flags and does not take a tarball."""

    def __init__(self, *, prerelease=True, draft=False, digest=DIGEST, change_digest=None,
                 listed=True, latest_after=True):
        self.prerelease = prerelease
        self.draft = draft
        self.digest = digest
        self.change_digest = change_digest
        self.listed = listed
        self.latest_after = latest_after
        self.edited = False
        self.calls: list[list[str]] = []

    def __call__(self, args):
        self.calls.append(list(args))
        if args[:2] == ["release", "view"]:
            digest = self.change_digest if self.edited and self.change_digest else self.digest
            assets = []
            if digest is not None:
                assets = [{"name": rel.asset_name(BOX), "digest": digest}]
            body = {"tagName": BOX, "isDraft": self.draft, "isPrerelease": self.prerelease,
                    "assets": assets}
            return subprocess.CompletedProcess(args, 0, json.dumps(body), "")
        if args[:2] == ["release", "edit"]:
            self.edited = True
            self.prerelease = False
            self.draft = False
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:2] == ["release", "list"]:
            rows = []
            if self.listed:
                rows.append({"tagName": BOX, "isLatest": self.latest_after and self.edited,
                             "isPrerelease": self.prerelease})
            return subprocess.CompletedProcess(args, 0, json.dumps(rows), "")
        return subprocess.CompletedProcess(args, 1, "", "unexpected")

    def edited_with(self) -> list[str] | None:
        return next((c for c in self.calls if c[:2] == ["release", "edit"]), None)


def _promote(monkeypatch, tmp_path, gh: PromoteGH):
    """The helper `promote` calls after the soak. `main(["promote-box"])` refuses."""
    monkeypatch.chdir(_repo(tmp_path))
    return rel.cmd_promote_box(BOX, gh_run=gh)


def test_promote_box_refuses_an_unsoaked_cut(tmp_path, monkeypatch, capsys):
    """The subcommand is the bypass. Wiring it back to the helper promotes with no soak."""
    gh = PromoteGH()
    monkeypatch.chdir(_repo(tmp_path))
    monkeypatch.setattr(rel, "gh", gh)
    assert rel.main(["promote-box", BOX]) == 1
    err = capsys.readouterr().err
    assert "soak" in err
    assert f"`promote {BOX}`" in err
    assert "not promoting" in err
    assert gh.edited_with() is None


def test_promote_box_keeps_the_tarball_checksum(tmp_path, monkeypatch, capsys):
    """`promote` calls this helper. A helper that edits without reading the checksum passes none of this."""
    gh = PromoteGH()
    assert _promote(monkeypatch, tmp_path, gh) == 0
    assert gh.edited_with() == ["release", "edit", BOX, "--prerelease=false", "--latest=true"]
    assert not any("upload" in c or any(str(a).endswith(".tar.gz") for a in c) for c in gh.calls)
    out = capsys.readouterr().out
    assert DIGEST in out
    assert "unchanged" in out


def test_promote_box_refuses_a_changed_checksum(tmp_path, monkeypatch, capsys):
    gh = PromoteGH(change_digest="sha256:ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff")
    assert _promote(monkeypatch, tmp_path, gh) == 1
    err = capsys.readouterr().err
    assert DIGEST in err and "rebuilds nothing" in err


def test_promote_box_refuses_an_unmeasured_tarball(tmp_path, monkeypatch, capsys):
    gh = PromoteGH(digest="")
    assert _promote(monkeypatch, tmp_path, gh) == 1
    assert gh.edited_with() is None
    assert "unmeasured" in capsys.readouterr().err


def test_promote_box_does_not_edit_a_release_that_is_not_beta(tmp_path, monkeypatch, capsys):
    gh = PromoteGH(prerelease=False)
    assert _promote(monkeypatch, tmp_path, gh) == 1
    assert gh.edited_with() is None
    assert "not a Beta" in capsys.readouterr().err


def test_promote_box_does_not_edit_a_draft(tmp_path, monkeypatch):
    gh = PromoteGH(draft=True)
    assert _promote(monkeypatch, tmp_path, gh) == 1
    assert gh.edited_with() is None


def test_promote_box_refuses_when_the_release_is_not_marked_latest(tmp_path, monkeypatch, capsys):
    gh = PromoteGH(latest_after=False)
    assert _promote(monkeypatch, tmp_path, gh) == 1
    assert "not the latest" in capsys.readouterr().err


def test_promote_box_refuses_when_the_tag_is_absent_from_the_release_list(tmp_path, monkeypatch,
                                                                          capsys):
    """Missing from the list is unknown, not latest."""
    gh = PromoteGH(listed=False)
    assert _promote(monkeypatch, tmp_path, gh) == 1
    assert "not the latest" in capsys.readouterr().err


def test_promote_box_refuses_a_name_that_is_not_a_box_cut(capsys):
    def boom(args):
        raise AssertionError(args)

    assert rel.cmd_promote_box("fleet-v0.18.76", gh_run=boom) == 1
    assert "not a box cut" in capsys.readouterr().err


@pytest.mark.parametrize("package", ["fleet", "cli"])
def test_a_final_version_is_the_same_commit_as_its_prerelease(tmp_path, monkeypatch, capsys,
                                                              package):
    repo = _repo(tmp_path)
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", f"{package}-v0.18.76rc1")
    _git(repo, "tag", f"{package}-v0.18.76")
    monkeypatch.chdir(repo)
    assert rel.main(["check-promotion", f"{package}-v0.18.76", "--ref", f"{package}-v0.18.76"]) == 0
    out = capsys.readouterr().out
    assert f"same commit as {package}-v0.18.76rc1" in out
    assert sha[:12] in out


@pytest.mark.parametrize("package", ["fleet", "cli"])
def test_a_final_version_on_a_different_commit_is_refused(tmp_path, monkeypatch, capsys, package):
    repo = _repo(tmp_path)
    _git(repo, "tag", f"{package}-v0.18.76rc1")
    _commit(repo, "b\n")
    _git(repo, "tag", f"{package}-v0.18.76")
    monkeypatch.chdir(repo)
    assert rel.main(["check-promotion", f"{package}-v0.18.76", "--ref", "HEAD"]) == 1
    err = capsys.readouterr().err
    assert f"{package}-v0.18.76rc1" in err
    assert "pre-release's commit" in err


def test_promotion_follows_the_newest_prerelease(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    first = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "fleet-v0.18.76rc1")
    _commit(repo, "b\n")
    _git(repo, "tag", "fleet-v0.18.76rc2")
    _git(repo, "tag", "fleet-v0.18.76", first)
    monkeypatch.chdir(repo)
    assert rel.main(["check-promotion", "fleet-v0.18.76", "--ref", "fleet-v0.18.76"]) == 1
    assert "fleet-v0.18.76rc2" in capsys.readouterr().err

    _git(repo, "tag", "-d", "fleet-v0.18.76")
    _git(repo, "tag", "fleet-v0.18.76")
    assert rel.main(["check-promotion", "fleet-v0.18.76", "--ref", "HEAD"]) == 0
    assert "same commit as fleet-v0.18.76rc2" in capsys.readouterr().out


def test_a_final_with_no_prerelease_is_not_a_promotion(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    _git(repo, "tag", "cli-v0.18.76")
    monkeypatch.chdir(repo)
    assert rel.main(["check-promotion", "cli-v0.18.76"]) == 0
    out = capsys.readouterr().out
    assert "not a promotion" in out
    assert "same commit" not in out


def test_a_beta_tag_names_the_final_its_commit_would_publish(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    _git(repo, "tag", "cli-v0.18.76rc1")
    monkeypatch.chdir(repo)
    assert rel.main(["check-promotion", "cli-v0.18.76rc1"]) == 0
    out = capsys.readouterr().out
    assert "Beta pre-release of 0.18.76" in out
    assert "cli-v0.18.76" in out


@pytest.mark.parametrize("tag,follows,words", [
    ("cli-v0.18.76", "true", "formula follows this version"),
    ("cli-v0.18.76rc1", "false", "not updated"),
    ("fleet-v0.18.76", "false", "Stable CLI cut only"),
    ("fleet-v0.18.76rc2", "false", "Stable CLI cut only"),
])
def test_homebrew_follows_stable_cli_only(tmp_path, monkeypatch, capsys, tag, follows, words):
    """Sabotage: `homebrew_follows` returning True for every tag makes the Beta row pass."""
    monkeypatch.chdir(_repo(tmp_path))
    assert rel.main(["homebrew-channel", tag]) == 0
    out = capsys.readouterr().out
    assert f"homebrew_follows={follows}" in out
    assert words in out


def test_homebrew_refuses_a_tag_that_is_not_a_package(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(_repo(tmp_path))
    assert rel.main(["homebrew-channel", "2026.12.49"]) == 1
    assert "homebrew_follows=false" in capsys.readouterr().out


def _steps(workflow: str) -> list[dict]:
    import yaml
    text = (REPO / ".github/workflows" / workflow).read_text(encoding="utf-8")
    return yaml.safe_load(text)["jobs"]["publish"]["steps"]


@pytest.mark.parametrize("workflow", ["release-fleet.yml", "release-cli.yml"])
def test_package_workflows_check_the_commit_before_building(workflow):
    """The workflow is the call. Drop the step and a final tag publishes from any commit."""
    steps = _steps(workflow)
    runs = [str(s.get("run") or "") for s in steps]
    check = next((i for i, r in enumerate(runs) if "check-promotion" in r), None)
    assert check is not None, workflow
    assert runs[check].strip() == (
        'python3 scripts/graphban_release.py check-promotion '
        '"$GITHUB_REF_NAME" --ref "$GITHUB_SHA"')
    build = next(i for i, r in enumerate(runs) if r.startswith("uv build"))
    publish = next(i for i, s in enumerate(steps)
                   if str(s.get("uses") or "").startswith("pypa/gh-action-pypi-publish"))
    assert check < build < publish
    for step in steps:
        run = str(step.get("run") or "")
        if "brew " in run:
            assert "homebrew_follows=true" in run, step


def test_the_cli_workflow_asks_whether_homebrew_follows_before_publishing():
    steps = _steps("release-cli.yml")
    runs = [str(s.get("run") or "") for s in steps]
    brew = next((i for i, r in enumerate(runs) if "homebrew-channel" in r), None)
    assert brew is not None
    assert runs[brew].strip() == (
        'python3 scripts/graphban_release.py homebrew-channel "$GITHUB_REF_NAME"')
    publish = next(i for i, s in enumerate(steps)
                   if str(s.get("uses") or "").startswith("pypa/gh-action-pypi-publish"))
    assert brew < publish
    fleet_runs = [str(s.get("run") or "") for s in _steps("release-fleet.yml")]
    assert not any("homebrew-channel" in r for r in fleet_runs)


def test_the_cli_workflow_names_the_homebrew_tap_it_does_not_bump():
    """The step only prints. The formula bump is a commit in the tap, not a brew command."""
    text = (REPO / ".github/workflows" / "release-cli.yml").read_text(encoding="utf-8")
    assert "asc-me/homebrew-tap" in text
    assert "Formula/gban.rb" in text
    assert "docs/releasing.md" in text
    runs = [str(s.get("run") or "") for s in _steps("release-cli.yml")]
    assert any("homebrew-channel" in r for r in runs)
    assert not any(r.strip().startswith("brew ") for r in runs)


def test_check_major_bump_accepts_an_rc_tag(tmp_path, monkeypatch, capsys):
    """The bounce: `check-major-bump cli-v0.18.76rc1` exited 1, 'not a package tag'."""
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo)
    assert rel.main(["check-major-bump", "cli-v0.18.76rc1", "--ref", "HEAD"]) == 0
    err = capsys.readouterr().err
    assert "not a package tag" not in err

    _git(repo, "tag", "cli-v0.18.75")
    assert rel.main(["check-major-bump", "cli-v0.18.76rc1", "--ref", "HEAD"]) == 0
    assert "not a major bump" in capsys.readouterr().out


def test_rc_to_final_is_not_a_major_bump(tmp_path, monkeypatch, capsys):
    """The rc of a new major is held to its notes. The final on that line is not, again."""
    repo = _repo(tmp_path)
    _git(repo, "tag", "cli-v0.9.0")
    monkeypatch.chdir(repo)
    assert rel.main(["check-major-bump", "cli-v1.0.0rc1"]) == 1
    assert "the 1.0 cut" in capsys.readouterr().err

    notes = repo / "docs" / "release-notes" / "cli-v1.0.0rc1.md"
    notes.parent.mkdir(parents=True)
    notes.write_text("See docs/stability.md\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "notes")
    assert rel.main(["check-major-bump", "cli-v1.0.0rc1"]) == 0
    capsys.readouterr()

    _git(repo, "tag", "cli-v1.0.0rc1")
    assert rel.main(["check-major-bump", "cli-v1.0.0"]) == 0
    out = capsys.readouterr().out
    assert "not a major bump over cli-v1.0.0rc1" in out
    assert "1.0 cut" not in out


_PACKAGES = {
    "fleet": ("graphban-fleet", "fleet", "release-fleet.yml"),
    "cli": ("graphban-cli", "cli", "release-cli.yml"),
}


def _package_repo(tmp_path: pathlib.Path, package: str, version: str) -> pathlib.Path:
    project, leaf, _workflow = _PACKAGES[package]
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / leaf).mkdir()
    (repo / leaf / "pyproject.toml").write_text(
        f'[project]\nname = "{project}"\nversion = "{version}"\n', encoding="utf-8")
    (repo / leaf / "uv.lock").write_text(
        f'[[package]]\nname = "{project}"\nversion = "{version}"\n', encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "package")
    return repo


def _py_version(repo: pathlib.Path, package: str) -> str:
    leaf = _PACKAGES[package][1]
    text = (repo / leaf / "pyproject.toml").read_text(encoding="utf-8")
    return text.split('version = "', 1)[1].split('"', 1)[0]


def _runs_before_build(workflow: str) -> list[str]:
    runs = []
    for step in _steps(workflow):
        run = str(step.get("run") or "").strip()
        if not run:
            continue
        if run.startswith("uv build") or "twine" in run:
            break
        runs.append(run)
    return runs


def _run_workflow(repo: pathlib.Path, package: str, tag: str) -> subprocess.CompletedProcess:
    """The workflow's own commands, in order, with the tag push's environment.

    Stops before `uv build`. The script is the one in this tree, copied in so the
    commands resolve the way the workflow writes them.
    """
    _workflow = _PACKAGES[package][2]
    script = repo / "scripts" / "graphban_release.py"
    script.parent.mkdir(exist_ok=True)
    script.write_text((REPO / "scripts" / "graphban_release.py").read_text(encoding="utf-8"),
                      encoding="utf-8")
    sha = _git(repo, "rev-parse", "HEAD")
    env = os.environ.copy()
    env.update(TAG=tag, GITHUB_REF_NAME=tag, GITHUB_SHA=sha)
    out, err = [], []
    code = 0
    for run in _runs_before_build(_workflow):
        proc = subprocess.run(["bash", "-c", run], cwd=repo, env=env,
                              capture_output=True, text=True)
        out.append(proc.stdout)
        err.append(proc.stderr)
        code = proc.returncode
        if code != 0:
            break
    return subprocess.CompletedProcess(args=[], returncode=code,
                                       stdout="".join(out), stderr="".join(err))


@pytest.mark.parametrize("package", ["fleet", "cli"])
def test_the_workflow_publishes_an_rc_and_the_final_from_that_commit(tmp_path, package):
    """An rc tag gets through every step the workflow runs before `uv build`, and the
    final tag on that commit builds `X.Y.Z` from the rc version still in the commit."""
    repo = _package_repo(tmp_path, package, "0.18.76rc1")
    _git(repo, "tag", f"{package}-v0.18.76rc1")
    rc = _run_workflow(repo, package, f"{package}-v0.18.76rc1")
    assert rc.returncode == 0, rc.stderr
    assert _py_version(repo, package) == "0.18.76rc1"
    assert "not the final version" in rc.stdout
    assert "not a package tag" not in rc.stderr

    _git(repo, "tag", f"{package}-v0.18.76")
    final = _run_workflow(repo, package, f"{package}-v0.18.76")
    assert final.returncode == 0, final.stderr
    assert "version set from the tag" in final.stdout
    assert _py_version(repo, package) == "0.18.76"
    lock = (repo / _PACKAGES[package][1] / "uv.lock").read_text(encoding="utf-8")
    assert 'version = "0.18.76"' in lock
    assert "0.18.76rc1" not in lock


@pytest.mark.parametrize("package", ["fleet", "cli"])
def test_the_workflow_refuses_a_final_on_another_commit(tmp_path, package):
    """A commit that only changes the version is still not the pre-release's commit."""
    repo = _package_repo(tmp_path, package, "0.18.76rc1")
    _git(repo, "tag", f"{package}-v0.18.76rc1")
    leaf = _PACKAGES[package][1]
    project = _PACKAGES[package][0]
    (repo / leaf / "pyproject.toml").write_text(
        f'[project]\nname = "{project}"\nversion = "0.18.76"\n', encoding="utf-8")
    (repo / leaf / "uv.lock").write_text(
        f'[[package]]\nname = "{project}"\nversion = "0.18.76"\n', encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "version bump only")
    _git(repo, "tag", f"{package}-v0.18.76")
    final = _run_workflow(repo, package, f"{package}-v0.18.76")
    assert final.returncode != 0
    assert "pre-release's commit" in final.stderr
    assert _py_version(repo, package) == "0.18.76"


@pytest.mark.parametrize("package", ["fleet", "cli"])
def test_a_final_tag_with_no_prerelease_still_publishes_the_rc(tmp_path, package):
    """No Beta tag: the cut is the Beta. The workflow rewrites X.Y.Z to X.Y.Zrc1."""
    repo = _package_repo(tmp_path, package, "0.18.76")
    _git(repo, "tag", f"{package}-v0.18.76")
    published = _run_workflow(repo, package, f"{package}-v0.18.76")
    assert published.returncode == 0, published.stderr
    assert _py_version(repo, package) == "0.18.76rc1"
    assert "not the final version" in published.stdout
