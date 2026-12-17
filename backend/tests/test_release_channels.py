"""Channels (GRPH-2620): Stable is a promoted Beta, and the bytes do not change.

A Beta box cut is a GitHub pre-release. Promoting it clears that mark and marks the
same release latest. The tarball checksum is the same, because promotion does not
pack and does not upload. A Beta fleet or CLI cut is ``X.Y.ZrcN``. The final version
is that pre-release's commit. The gban Homebrew formula follows a Stable CLI cut only.
"""
from __future__ import annotations

import json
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
    monkeypatch.chdir(_repo(tmp_path))
    monkeypatch.setattr(rel, "gh", gh)
    return rel.main(["promote-box", BOX])


def test_promote_box_keeps_the_tarball_checksum(tmp_path, monkeypatch, capsys):
    """The call is `main`: a dispatch that returns 0 without editing passes none of this."""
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


def test_promote_box_refuses_a_name_that_is_not_a_box_cut(tmp_path, monkeypatch):
    monkeypatch.chdir(_repo(tmp_path))

    def boom(args):
        raise AssertionError(args)

    monkeypatch.setattr(rel, "gh", boom)
    assert rel.main(["promote-box", "fleet-v0.18.76"]) == 1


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
