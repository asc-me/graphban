"""GRPH-2553: a second `service install` does not replace another project's drain.

Two projects on one host need two clones (the supervisor lock is per git common dir), and
both would reach for the default name. Installing `drain` for the second clone used to
replace the first project's unit and its env file — the credential — without a word.

Sabotage: make `install_clash` return "" unconditionally. The refusal test sees the first
unit's `--repo` change and its env file overwritten; the default-name test sees the second
plan named `drain`.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gbfleet import service  # noqa: E402
from gbfleet.cli import main  # noqa: E402
from gbfleet.service import Refused  # noqa: E402

BINARY = "/opt/fake/bin/gbfleet"
KEY_A = "gbk_first_project_key"
KEY_B = "gbk_second_project_key"
KINDS = ["systemd", "launchd", "schtasks"]


def _args(repo: Path, project: str = "p") -> list[str]:
    return ["--repo", str(repo), "--server", "http://gb.invalid", "--project", project,
            "--adapter", "claude"]


@pytest.fixture
def quiet_supervisor(monkeypatch):
    """`install` loads and reads status; none of it may reach a real supervisor."""
    monkeypatch.setattr(service, "_run", lambda cmd, timeout=20.0: (0, ""))
    monkeypatch.setattr(service, "_launchd_gui_domain", lambda: "gui/501")
    monkeypatch.setattr(service, "linger", lambda: True)
    monkeypatch.setattr(service, "SETTLE", 0)
    monkeypatch.setattr(service, "HEALTH_POLL", 0)
    monkeypatch.setattr(service, "HEALTH_WINDOW", 0)


def _install(repo: Path, kind: str, key: str, project: str = "p", **kw):
    plan = service.make_plan(_args(repo, project), kind=kind, binary=BINARY, **kw)
    service.install(plan, key)
    return plan


def _repo_of(name: str, kind: str) -> str | None:
    args = service.until_args_of(name, kind)
    assert args is not None
    return service.value_of(args, "--repo")


@pytest.mark.parametrize("kind", KINDS)
def test_a_named_install_for_another_repo_is_refused_and_leaves_the_first(
        git_repo: Path, other_repo: Path, kind, quiet_supervisor):
    first = _install(git_repo, kind, KEY_A, name="drain")
    unit_before = first.unit_path.read_bytes()
    env_before = first.env_path.read_bytes()

    with pytest.raises(Refused) as exc:
        _install(other_repo, kind, KEY_B, name="drain")

    assert str(first.unit_path) in str(exc.value), "the refusal names the existing unit"
    assert _repo_of("drain", kind) == str(git_repo.resolve())
    assert first.unit_path.read_bytes() == unit_before
    assert first.env_path.read_bytes() == env_before


@pytest.mark.parametrize("kind", KINDS)
def test_a_named_install_for_another_project_is_refused(git_repo: Path, kind,
                                                        quiet_supervisor):
    first = _install(git_repo, kind, KEY_A, name="drain")
    with pytest.raises(Refused, match="--project"):
        _install(git_repo, kind, KEY_B, project="other", name="drain")
    assert KEY_A in first.env_path.read_text()


@pytest.mark.parametrize("kind", KINDS)
def test_the_default_name_for_another_repo_takes_a_free_name(
        git_repo: Path, other_repo: Path, kind, quiet_supervisor):
    _install(git_repo, kind, KEY_A, name="drain")

    second = _install(other_repo, kind, KEY_B, name=None)

    assert second.name != "drain"
    assert second.renamed
    assert _repo_of("drain", kind) == str(git_repo.resolve()), "the first unit's repo changed"
    assert _repo_of(second.name, kind) == str(other_repo.resolve())
    assert KEY_A in service.env_path_for("drain").read_text()


@pytest.mark.parametrize("kind", KINDS)
def test_the_same_repo_and_project_is_a_reinstall(git_repo: Path, kind, quiet_supervisor):
    _install(git_repo, kind, KEY_A, name="drain")
    again = _install(git_repo, kind, KEY_B, name="drain")
    assert again.name == "drain"
    assert KEY_B in again.env_path.read_text()
    # The default name lands on the same unit too: it is that repo's own drain.
    default = _install(git_repo, kind, KEY_B, name=None)
    assert default.name == "drain" and not default.renamed


def test_the_cli_prints_the_name_it_used(git_repo: Path, other_repo: Path, monkeypatch,
                                         capsys, quiet_supervisor):
    monkeypatch.setattr(service, "host", lambda: service.Host("systemd"))
    monkeypatch.setattr(service, "_this_gbfleet", lambda: BINARY)
    monkeypatch.setenv(service.API_KEY_ENV, KEY_A)
    assert main(["service", "install", "--", *_args(git_repo)]) in (0, 1)
    capsys.readouterr()
    monkeypatch.setenv(service.API_KEY_ENV, KEY_B)
    main(["service", "install", "--", *_args(other_repo)])
    out = capsys.readouterr().out
    assert "name  drain-2" in out
    assert _repo_of("drain", "systemd") == str(git_repo.resolve())

    code = main(["service", "install", "--name", "drain", "--", *_args(other_repo)])
    err = capsys.readouterr().err
    assert code == 2
    assert "already installed" in err
    assert _repo_of("drain", "systemd") == str(git_repo.resolve())
