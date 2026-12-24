"""`gban prd export --corpus` freezes one approved baseline (GRPH-2768).

One GET of `/api/prds/{id}/baseline`, then one file. A null baseline, a bad id,
a version the header cannot record, or an empty body writes nothing.
"""
from __future__ import annotations

import subprocess

import pytest
from gban import cli as cli_mod
from gban import config, playbooks, prd
from gban.cli import main
from gban.client import EXIT_REFUSED


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "home"))
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV, "GBFLEET_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    config.save_settings(url="http://gb.invalid", project="core")
    config.save_session("refresh-token", user="alex@example.com")


def _git(path):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


class Rec:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        return self.reply


def test_export_writes_the_header_and_the_whole_body(tmp_path, home, monkeypatch, capsys):
    repo = _git(tmp_path / "r")
    body = "## Problem\n\nThe whole baseline, not a slice.\n"
    rec = Rec({"version": "v1.2", "body": body, "is_baseline": True})
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": rec)
    code = main(["prd", "export", "GRPH-P138", "--corpus", "--repo", str(repo)])
    assert code == 0
    assert rec.calls == [("GET", "/api/prds/GRPH-P138/baseline", None)]
    path = repo / "backend" / "tests" / "fixtures" / "prds" / "GRPH-P138.md"
    assert path.read_text(encoding="utf-8") == (
        "<!-- graphban-corpus GRPH-P138 baseline v1.2 -->\n\n" + body)
    assert "backend/tests/fixtures/prds/GRPH-P138.md" in capsys.readouterr().out


def test_the_printed_path_uses_forward_slashes_when_the_path_string_does_not(
    tmp_path, home, monkeypatch, capsys
):
    """The print is what Windows CI reads. `str(Path)` there is backslashes; the
    message has to call `as_posix`, or this assertion is the failure from run 51341930810."""
    repo = _git(tmp_path / "r")

    class _Win:
        def relative_to(self, other):
            return self

        def as_posix(self):
            return "backend/tests/fixtures/prds/GRPH-P138.md"

        def __str__(self):
            return "backend\\tests\\fixtures\\prds\\GRPH-P138.md"

    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": Rec({}))
    monkeypatch.setattr(prd, "export_corpus", lambda client, repo, prd_id: _Win())
    code = main(["prd", "export", "GRPH-P138", "--corpus", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "backend/tests/fixtures/prds/GRPH-P138.md" in out
    assert "\\" not in out


def test_a_large_body_is_written_whole(tmp_path, home, monkeypatch):
    """A corpus PRD has no size limit. Chunking it would be a different document."""
    repo = _git(tmp_path / "r")
    body = ("paragraph\n\n" * 4000) + "tail-marker-unique\n"
    rec = Rec({"version": "v1.0", "body": body})
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": rec)
    assert main(["prd", "export", "GRPH-P104", "--corpus", "--repo", str(repo)]) == 0
    text = (repo / "backend/tests/fixtures/prds/GRPH-P104.md").read_text(encoding="utf-8")
    assert text.startswith("<!-- graphban-corpus GRPH-P104 baseline v1.0 -->\n\n")
    assert text.endswith("tail-marker-unique\n")
    assert text.count("paragraph") == 4000


def test_a_null_baseline_writes_nothing(tmp_path, home, monkeypatch, capsys):
    repo = _git(tmp_path / "r")
    rec = Rec(None)
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": rec)
    code = main(["prd", "export", "GRPH-P127", "--corpus", "--repo", str(repo)])
    assert code == EXIT_REFUSED
    assert rec.calls == [("GET", "/api/prds/GRPH-P127/baseline", None)]
    assert not (repo / "backend").exists()
    assert "no approved baseline" in capsys.readouterr().err


def test_a_bad_id_makes_no_request_and_writes_nothing(tmp_path, home, monkeypatch, capsys):
    repo = _git(tmp_path / "r")
    rec = Rec({"version": "v1.0", "body": "x\n"})
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": rec)
    code = main(["prd", "export", "not-a-prd", "--corpus", "--repo", str(repo)])
    assert code == EXIT_REFUSED and rec.calls == []
    assert not (repo / "backend").exists()
    assert "not a PRD id" in capsys.readouterr().err


def test_an_empty_body_writes_nothing(tmp_path, home, monkeypatch, capsys):
    repo = _git(tmp_path / "r")
    rec = Rec({"version": "v1.0", "body": "  \n"})
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": rec)
    code = main(["prd", "export", "GRPH-P134", "--corpus", "--repo", str(repo)])
    assert code == EXIT_REFUSED
    assert not (repo / "backend").exists()
    assert "no body" in capsys.readouterr().err


def test_a_version_the_header_cannot_record_writes_nothing(tmp_path, home, monkeypatch, capsys):
    repo = _git(tmp_path / "r")
    rec = Rec({"version": "1.2", "body": "## Problem\n\nx\n"})
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": rec)
    code = main(["prd", "export", "GRPH-P122", "--corpus", "--repo", str(repo)])
    assert code == EXIT_REFUSED
    assert not (repo / "backend").exists()
    assert "not a version" in capsys.readouterr().err


def test_corpus_is_required():
    with pytest.raises(SystemExit):
        main(["prd", "export", "GRPH-P138"])


def test_a_directory_that_is_not_a_checkout_is_refused(tmp_path, home, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)  # the poll reads the cwd, not --repo
    plain = tmp_path / "plain"
    plain.mkdir()
    code = main(["prd", "export", "GRPH-P138", "--corpus", "--repo", str(plain)])
    assert code == EXIT_REFUSED
    assert "not a git checkout" in capsys.readouterr().err
    assert not (plain / "backend").exists()


def test_git_init_with_no_commit_is_enough_to_write(tmp_path, home, monkeypatch):
    """`checkout` is `rev-parse --show-toplevel`. A commit is not what makes a checkout."""
    repo = _git(tmp_path / "r")
    rec = Rec({"version": "v3", "body": "body\n"})
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": rec)
    assert main(["prd", "export", "GRPH-P114", "--corpus", "--repo", str(repo)]) == 0
    written = repo / "backend/tests/fixtures/prds/GRPH-P114.md"
    assert written.is_file()
    assert prd.header_line("GRPH-P114", "v3") == "<!-- graphban-corpus GRPH-P114 baseline v3 -->"


def test_export_on_a_clean_repository_creates_only_the_corpus_file(tmp_path, home, monkeypatch):
    """GRPH-2829: the poll every command rides wrote the pack and its receipt beside the
    corpus file. The server here publishes a pack, so a poll that runs does write."""
    repo = _git(tmp_path / "r")
    monkeypatch.chdir(repo)

    class Server:
        def __init__(self, *a, **kw):
            pass

        def call(self, method, path, body=None):
            if path == "/health":
                return {"git_sha": "unknown"}
            if path == "/api/playbooks":
                return {"git_sha": "unknown", "files": [{
                    "path": ".claude/skills/graphban-work/SKILL.md",
                    "kind": "skill", "body": "pack\n"}]}
            return {"version": "v1.0", "body": "body\n"}

    monkeypatch.setattr(playbooks, "Client", Server)
    monkeypatch.setattr(playbooks, "credentialed", lambda url, project="": Server())
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": Server())
    assert main(["prd", "export", "GRPH-P141", "--corpus"]) == 0
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=all"],
        check=True, capture_output=True, text=True).stdout
    assert status == "?? backend/tests/fixtures/prds/GRPH-P141.md\n"
