"""Migrations renumbered onto the base head at merge (GRPH-2608).

The second of two migration PRs is rewritten so its down_revision is the first one's
revision and its number is the next free one. A migration that imports another
revision, or a branch that edits an existing migration, is sent back and nothing is
merged. A base that moves again is rewritten again. CI red on the new head is the
existing FAILED path.

Sabotage: delete the ``_renumber_before_merge`` call in ``propose._merge`` and
``test_the_second_migration_pr_is_renumbered_onto_the_first`` fails — the branch
still carries revision 0002 and ``pr merge`` is attempted on two heads, or the
single-head backstop refuses without pushing.

Sabotage: delete the ``_body`` comparison in ``renumber_only`` and
``test_a_changed_upgrade_after_sign_off_is_not_a_renumber`` fails — the head
that also edited ``upgrade()`` is marked ``migration-renumbered`` and merged.

Sabotage: delete ``if base_files is None or base_files.get(path) != src: return
False`` in ``renumber_only`` and
``test_a_new_slug_after_sign_off_is_not_a_renumber`` fails — a migration added
after sign-off, whose slug the base does not carry, is marked
``migration-renumbered`` and merged. Tightening that check to "any new slug is
False" fails ``test_a_rebase_inherits_the_base_migration_and_stays_a_renumber``.

Sabotage: replace ``if not paths_unchanged(repo, old, new, other):`` in
``renumber_only`` with ``if False:`` and
``test_a_renumber_that_edits_a_non_migration_touchpoint_is_not_a_renumber``
fails — a renumbered migration whose body is unchanged, plus an edit to a
declared non-migration touchpoint, is marked ``migration-renumbered`` and
merged. ``_merge`` only calls ``renumber_only`` after ``paths_unchanged`` has
already failed on the whole list, so this check is the only guard.

Sabotage: return ``_update_branch(...)`` at ``status == "BEHIND"`` before
``_renumber_before_merge`` and
``test_a_behind_second_migration_is_renumbered_before_the_rebase`` fails —
``pr update-branch`` runs while the branch still has ``0002_second.py``, and
the rebased tree never becomes ``0003_second.py``.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from gbfleet import migration_renumber as renumber
from gbfleet import propose as propose_mod
from gbfleet.migration_renumber import REFUSE_PREFIX

from tests.test_propose import _Forge, _att, _only_gh

_CFG = ["-c", "user.email=a@b.c", "-c", "user.name=t"]
_V = "backend/alembic/versions"


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *_CFG, *args], cwd=repo, capture_output=True,
                          text=True, encoding="utf-8")
    assert done.returncode == 0, done.stderr or done.stdout
    return done.stdout.strip()


def _mig(rev: str, down: str | None, extra: str = "") -> str:
    down_lit = "None" if down is None else f'"{down}"'
    return (f"from alembic import op\n"
            f'revision = "{rev}"\n'
            f"down_revision = {down_lit}\n"
            f"\n"
            f"def upgrade():\n"
            f"    pass\n"
            f"\n"
            f"def downgrade():\n"
            f"    pass\n"
            f"{extra}")


def _init(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "r"
    origin = tmp_path / "origin.git"
    versions = repo / _V
    versions.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    _git(repo, "remote", "add", "origin", str(origin))
    return repo, versions


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _push(repo: Path, branch: str) -> None:
    _git(repo, "push", "-q", "-u", "origin", branch)


def _wire(monkeypatch, forge) -> None:
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(forge))


def _merge(repo: Path, forge, reviewed: str, *, green: set[str], paths: list[str],
           red: set[str] | None = None):
    return propose_mod.merge(
        repo, "GRPH-2608", forge.pr["url"], reviewed=reviewed, green=green,
        paths=paths, red=red or set(), branch="gb/w-1")


def _remote_sha(repo: Path, branch: str = "gb/w-1") -> str:
    listed = _git(repo, "ls-remote", "origin", f"refs/heads/{branch}")
    return listed.split()[0]


def _show(repo: Path, sha: str, path: str) -> str | None:
    done = subprocess.run(["git", "cat-file", "-e", f"{sha}:{path}"], cwd=repo,
                          capture_output=True, text=True)
    if done.returncode != 0:
        return None
    return _git(repo, "show", f"{sha}:{path}")


def _second_pr(tmp_path: Path) -> tuple[Path, str]:
    """main has 0002_first; the branch, cut earlier, adds 0002_second off 0001."""
    repo, versions = _init(tmp_path)
    (versions / "0001.py").write_text(_mig("0001", None))
    _commit(repo, "0001")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    (versions / "0002_second.py").write_text(_mig("0002", "0001"))
    reviewed = _commit(repo, "second")
    _push(repo, "gb/w-1")
    _git(repo, "checkout", "-q", "main")
    (versions / "0002_first.py").write_text(_mig("0002", "0001"))
    _commit(repo, "first landed")
    _push(repo, "main")
    return repo, reviewed


_PATHS = [f"{_V}/0002_second.py", _V]


def test_the_second_migration_pr_is_renumbered_onto_the_first(tmp_path, monkeypatch):
    """Acceptance: down_revision is the first PR's revision, the number is the next
    free one, and the merged tree has exactly one Alembic head. The rewrite tick
    does not merge; CI on the new head does."""
    repo, reviewed = _second_pr(tmp_path)
    forge = _Forge(draft=False, head=reviewed, files=[f"{_V}/0002_second.py"])
    _wire(monkeypatch, forge)

    got = _merge(repo, forge, reviewed, green={reviewed}, paths=_PATHS)

    assert got.pending and not got.ok and "migration-renumbered" in got.checked
    assert "waiting for CI" in got.reason
    assert "pr merge" not in forge.verbs()
    sha = _remote_sha(repo)
    text = _show(repo, sha, f"{_V}/0003_second.py")
    assert text is not None and 'revision = "0003"' in text
    assert 'down_revision = "0002"' in text
    assert _show(repo, sha, f"{_V}/0002_second.py") is None
    assert propose_mod.merged_alembic_heads(repo, "origin/main", sha) == ["0003"]

    forge.pr["headRefOid"] = sha
    forge.files = [f"{_V}/0003_second.py"]
    landed = _merge(repo, forge, reviewed, green={reviewed, sha}, paths=_PATHS)

    assert landed.ok and "alembic-heads=1" in landed.checked
    assert "migration-renumbered" in landed.checked
    assert "pr merge" in forge.verbs()


def test_a_chain_keeps_its_order_on_top_of_the_base_head(tmp_path, monkeypatch):
    repo, versions = _init(tmp_path)
    (versions / "0001.py").write_text(_mig("0001", None))
    _commit(repo, "0001")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    (versions / "0002_a.py").write_text(_mig("0002", "0001"))
    (versions / "0003_b.py").write_text(_mig("0003", "0002"))
    reviewed = _commit(repo, "chain")
    _push(repo, "gb/w-1")
    _git(repo, "checkout", "-q", "main")
    (versions / "0002_first.py").write_text(_mig("0002", "0001"))
    _commit(repo, "first")
    _push(repo, "main")
    forge = _Forge(draft=False, head=reviewed, files=[f"{_V}/0002_a.py", f"{_V}/0003_b.py"])
    _wire(monkeypatch, forge)
    paths = [f"{_V}/0002_a.py", f"{_V}/0003_b.py", _V]

    got = _merge(repo, forge, reviewed, green={reviewed}, paths=paths)

    assert got.pending and "pr merge" not in forge.verbs()
    sha = _remote_sha(repo)
    first = _show(repo, sha, f"{_V}/0003_a.py")
    second = _show(repo, sha, f"{_V}/0004_b.py")
    assert first is not None and 'revision = "0003"' in first and 'down_revision = "0002"' in first
    assert second is not None and 'revision = "0004"' in second and 'down_revision = "0003"' in second
    assert propose_mod.merged_alembic_heads(repo, "origin/main", sha) == ["0004"]


def test_an_import_of_another_migration_is_sent_back_and_not_merged(tmp_path, monkeypatch):
    repo, versions = _init(tmp_path)
    (versions / "0001.py").write_text(_mig("0001", None))
    _commit(repo, "0001")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    (versions / "0002_imports.py").write_text(_mig(
        "0002", "0001", extra="from alembic.versions.extra import revision as other_revision\n"))
    reviewed = _commit(repo, "imports")
    _push(repo, "gb/w-1")
    _git(repo, "checkout", "-q", "main")
    (versions / "0002_first.py").write_text(_mig("0002", "0001"))
    _commit(repo, "first")
    _push(repo, "main")
    path = f"{_V}/0002_imports.py"
    before = _remote_sha(repo)
    forge = _Forge(draft=False, head=reviewed, files=[path])
    _wire(monkeypatch, forge)

    got = _merge(repo, forge, reviewed, green={reviewed}, paths=[path, _V])

    assert not got.ok and not got.pending
    assert got.conflicts == (path,)
    assert got.reason.startswith(REFUSE_PREFIX)
    assert path in got.reason and "imports another migration's revision" in got.reason
    assert "pr merge" not in forge.verbs()
    assert _remote_sha(repo) == before


def test_THE_CALL_the_merger_bounces_an_unrenumberable_migration(tmp_path, monkeypatch):
    """Sabotage: drop the renumber refusal's ``conflicts`` and the item stays done.
    The note the next builder reads starts with the renumber phrase."""
    from gbfleet.supervisor import Merger, Wave
    from tests.test_until_rebase_merge import _BounceLedger

    repo, versions = _init(tmp_path)
    (versions / "0001.py").write_text(_mig("0001", None))
    _commit(repo, "0001")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    path = f"{_V}/0002_imports.py"
    (versions / "0002_imports.py").write_text(_mig(
        "0002", "0001", extra="from alembic.versions.extra import revision as other_revision\n"))
    reviewed = _commit(repo, "imports")
    _push(repo, "gb/w-1")
    _git(repo, "checkout", "-q", "main")
    (versions / "0002_first.py").write_text(_mig("0002", "0001"))
    _commit(repo, "first")
    _push(repo, "main")
    forge = _Forge(draft=False, head=reviewed, files=[path])
    _wire(monkeypatch, forge)
    ledger = _BounceLedger("GRPH-2608")
    ledger.item["branch"] = "gb/w-1"
    ledger.item["touchpoints"] = [path, _V]
    ledger.item["evidence"] = [
        _att("github-actions", reviewed, ("suite_green", True)),
        _att("fleet.sign_off", reviewed, ("independent_review", True)),
        {"kind": "url", "url": "https://github.com/o/r/pull/9",
         "detail": "draft PR opened by gbfleet for gb/w-1"},
    ]
    merger = Merger(repo, ledger, enabled=True, agent_id="GRPH-A1")

    assert merger.tick(Wave()) is False

    assert [b["id"] for b in ledger.bounces] == ["GRPH-2608"]
    assert ledger.bounces[0]["agent_id"] == "GRPH-A1"
    assert ledger.bounces[0]["reason"].startswith(REFUSE_PREFIX)
    assert path in ledger.bounces[0]["reason"]
    notes = [e for e in ledger.item["evidence"] if e.get("kind") == "note"]
    assert notes and notes[-1]["detail"].startswith(REFUSE_PREFIX)
    assert path in notes[-1]["detail"]
    assert "pr merge" not in forge.verbs()


def test_an_edit_of_an_existing_migration_is_not_rewritten(tmp_path, monkeypatch):
    repo, versions = _init(tmp_path)
    (versions / "0001.py").write_text(_mig("0001", None))
    _commit(repo, "0001")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    (versions / "0001.py").write_text(_mig("0001", None, extra="# branch edit\n"))
    (versions / "0002_second.py").write_text(_mig("0002", "0001"))
    reviewed = _commit(repo, "edits 0001 and adds 0002")
    _push(repo, "gb/w-1")
    _git(repo, "checkout", "-q", "main")
    (versions / "0002_first.py").write_text(_mig("0002", "0001"))
    _commit(repo, "first")
    _push(repo, "main")
    before = _remote_sha(repo)
    edited = f"{_V}/0001.py"
    forge = _Forge(draft=False, head=reviewed, files=[edited, f"{_V}/0002_second.py"])
    _wire(monkeypatch, forge)

    got = _merge(repo, forge, reviewed, green={reviewed}, paths=[edited, f"{_V}/0002_second.py", _V])

    assert got.conflicts == (edited,)
    assert got.reason.startswith(f"{REFUSE_PREFIX}: {edited} two branches edit")
    assert "pr merge" not in forge.verbs()
    assert _remote_sha(repo) == before


def test_ci_red_on_the_rewritten_head_is_the_existing_failure(tmp_path, monkeypatch):
    repo, reviewed = _second_pr(tmp_path)
    forge = _Forge(draft=False, head=reviewed, files=[f"{_V}/0002_second.py"])
    _wire(monkeypatch, forge)
    _merge(repo, forge, reviewed, green={reviewed}, paths=_PATHS)
    sha = _remote_sha(repo)
    forge.pr["headRefOid"] = sha
    forge.files = [f"{_V}/0003_second.py"]
    forge.calls.clear()

    got = _merge(repo, forge, reviewed, green={reviewed}, paths=_PATHS, red={sha})

    assert not got.ok and not got.pending and not got.rereview
    assert f"CI attested suite_green FAILED on {sha[:12]}" == got.reason
    assert "pr merge" not in forge.verbs()


def test_a_base_that_moves_again_is_rewritten_again(tmp_path, monkeypatch):
    repo, reviewed = _second_pr(tmp_path)
    forge = _Forge(draft=False, head=reviewed, files=[f"{_V}/0002_second.py"])
    _wire(monkeypatch, forge)
    first = _merge(repo, forge, reviewed, green={reviewed}, paths=_PATHS)
    assert first.pending
    sha = _remote_sha(repo)
    # Someone else's migration landed. The forge still says CLEAN, so this pass
    # rewrites instead of taking the BEHIND rebase. Not a failure.
    (repo / _V / "0003_other.py").write_text(_mig("0003", "0002"))
    _commit(repo, "other landed")
    _push(repo, "main")
    forge.pr["headRefOid"] = sha
    forge.files = [f"{_V}/0003_second.py"]
    forge.calls.clear()

    again = _merge(repo, forge, reviewed, green={reviewed, sha}, paths=_PATHS)

    assert again.pending and not again.ok
    assert "renumbered" in again.reason and not again.reason.startswith(REFUSE_PREFIX)
    assert "pr merge" not in forge.verbs()
    new = _remote_sha(repo)
    text = _show(repo, new, f"{_V}/0004_second.py")
    assert text is not None and 'revision = "0004"' in text and 'down_revision = "0003"' in text


def test_a_base_with_two_heads_is_the_old_refusal(tmp_path, monkeypatch):
    repo, versions = _init(tmp_path)
    (versions / "0001.py").write_text(_mig("0001", None))
    _commit(repo, "0001")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    (versions / "0004_extra.py").write_text(_mig("0004", "0001"))
    reviewed = _commit(repo, "extra")
    _push(repo, "gb/w-1")
    _git(repo, "checkout", "-q", "main")
    (versions / "0002.py").write_text(_mig("0002", "0001"))
    (versions / "0003.py").write_text(_mig("0003", "0001"))
    _commit(repo, "two heads")
    _push(repo, "main")
    forge = _Forge(draft=False, head=reviewed, files=[f"{_V}/0004_extra.py"])
    _wire(monkeypatch, forge)

    got = _merge(repo, forge, reviewed, green={reviewed}, paths=[f"{_V}/0004_extra.py", _V])

    assert not got.ok and not got.pending and not got.conflicts
    assert "alembic heads" in got.reason and not got.reason.startswith(REFUSE_PREFIX)
    assert "pr merge" not in forge.verbs()


def test_a_clean_migration_is_not_rewritten(tmp_path, monkeypatch):
    repo, versions = _init(tmp_path)
    (versions / "0001.py").write_text(_mig("0001", None))
    _commit(repo, "0001")
    _push(repo, "main")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    (versions / "0002_only.py").write_text(_mig("0002", "0001"))
    reviewed = _commit(repo, "only")
    _push(repo, "gb/w-1")
    before = _remote_sha(repo)
    forge = _Forge(draft=False, head=reviewed, files=[f"{_V}/0002_only.py"])
    _wire(monkeypatch, forge)

    got = _merge(repo, forge, reviewed, green={reviewed}, paths=[f"{_V}/0002_only.py", _V])

    assert got.ok and "alembic-heads=1" in got.checked
    assert "migration-renumbered" not in got.checked
    assert _remote_sha(repo) == before
    text = _show(repo, before, f"{_V}/0002_only.py")
    assert text is not None and 'revision = "0002"' in text and 'down_revision = "0001"' in text


def test_duplicate_revision_ids_collapse_in_heads_of_and_are_still_rewritten():
    """``heads_of`` keeps one entry per revision string, so two files that both say
    0002 are one head. The renumber still runs: Alembic would reject the tree."""
    base = {f"{_V}/0001.py": _mig("0001", None), f"{_V}/0002_first.py": _mig("0002", "0001")}
    head = {f"{_V}/0001.py": _mig("0001", None), f"{_V}/0002_second.py": _mig("0002", "0001")}
    assert renumber.heads_of({**base, **head}) == ["0002"]
    planned = renumber.plan(base, head)
    assert planned is not None and not planned.refused
    assert planned.rewrites[0].new_rev == "0003"
    assert planned.rewrites[0].down == "0002"


def test_heads_of_matches_propose():
    files = {f"{_V}/0001.py": _mig("0001", None),
             f"{_V}/0002.py": _mig("0002", "0001"),
             f"{_V}/0003.py": _mig("0003", "0001")}
    assert renumber.heads_of(files) == propose_mod.heads_of(files) == ["0002", "0003"]


def test_an_import_on_a_chain_that_already_fits_is_not_a_renumber():
    base = {f"{_V}/0001.py": _mig("0001", None)}
    head = {**base, f"{_V}/0002_ok.py": _mig(
        "0002", "0001", extra="from alembic.versions.extra import revision as other_revision\n")}
    assert renumber.plan(base, head) is None


def test_ordinary_alembic_imports_are_not_another_revision():
    assert renumber.imports_other_revision(_mig("0002", "0001")) is False
    assert renumber.imports_other_revision("from .sibling import revision\n") is True
    assert renumber.imports_other_revision(
        'import importlib\nimportlib.import_module("alembic.versions.extra")\n') is True
    # SyntaxError falls back to the import line, not to "the file did not parse".
    assert renumber.imports_other_revision("from alembic.versions.x import y\n(") is True


def test_typed_revision_assignments_are_rewritten():
    src = 'revision: str = "0278"\ndown_revision: Union[str, None] = "0277"\n'
    out = renumber.rewrite_source(src, "0279", "0278")
    assert out == 'revision: str = "0279"\ndown_revision: Union[str, None] = "0278"\n'


def _upgrade(rev: str, down: str, body: str) -> str:
    """A migration whose ``upgrade()`` is ``body``. Revision lines stay the helper's."""
    return _mig(rev, down).replace(
        "def upgrade():\n    pass\n", f"def upgrade():\n    {body}\n", 1)


def test_a_changed_upgrade_after_sign_off_is_not_a_renumber(tmp_path, monkeypatch):
    """A head that moves after sign-off by rewriting revision and down_revision and
    also editing ``upgrade()`` is not the renumber exemption.

    The rewritten file already chains off the base head, so the only thing standing
    between this commit and ``pr merge`` is the body comparison. CI is green on the
    new head: trusting it would merge the edited ``upgrade()``.

    Sabotage: delete ``_body(rows[0][1]) != _body(news[0][1])`` in ``renumber_only``.
    ``renumber_only`` becomes True, ``_merge`` records ``migration-renumbered``, and
    ``pr merge`` runs.
    """
    repo, versions = _init(tmp_path)
    (versions / "0001.py").write_text(_mig("0001", None))
    _commit(repo, "0001")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    (versions / "0002_second.py").write_text(_upgrade("0002", "0001", 'op.create_table("widgets")'))
    reviewed = _commit(repo, "signed")
    _push(repo, "gb/w-1")
    _git(repo, "checkout", "-q", "main")
    (versions / "0002_first.py").write_text(_mig("0002", "0001"))
    _commit(repo, "first landed")
    _push(repo, "main")
    _git(repo, "checkout", "-q", "gb/w-1")
    (versions / "0002_second.py").unlink()
    (versions / "0003_second.py").write_text(_upgrade("0003", "0002", 'op.create_table("stolen")'))
    moved = _commit(repo, "renumbered and edited")
    _push(repo, "gb/w-1")
    signed = _show(repo, reviewed, f"{_V}/0002_second.py")
    rewritten = _show(repo, moved, f"{_V}/0003_second.py")
    assert signed is not None and 'op.create_table("widgets")' in signed
    assert rewritten is not None and 'revision = "0003"' in rewritten
    assert 'down_revision = "0002"' in rewritten and 'op.create_table("stolen")' in rewritten
    assert _show(repo, moved, f"{_V}/0002_second.py") is None
    paths = [f"{_V}/0002_second.py", f"{_V}/0003_second.py", _V]

    assert renumber.renumber_only(repo, reviewed, moved, paths, "origin/main") is False

    forge = _Forge(draft=False, head=moved, files=[f"{_V}/0003_second.py"])
    _wire(monkeypatch, forge)
    got = _merge(repo, forge, reviewed, green={moved}, paths=paths)

    assert not got.ok and not got.pending and got.rereview
    assert "migration-renumbered" not in got.checked
    assert "moved after sign-off" in got.reason
    assert "pr merge" not in forge.verbs()


def test_a_new_slug_after_sign_off_is_not_a_renumber(tmp_path, monkeypatch):
    """A head that moves after sign-off by adding a migration the base does not
    carry is not the renumber exemption. The signed-off file is byte-identical.

    The new file already chains off the signed migration, which already chains
    off the base head, so nothing else rewrites it. The only thing standing
    between this commit and ``pr merge`` is the base-bytes check on a slug that
    was not on the sign-off.

    Sabotage: delete ``if base_files is None or base_files.get(path) != src:
    return False`` in ``renumber_only``. ``renumber_only`` becomes True,
    ``_merge`` records ``migration-renumbered``, and ``pr merge`` runs.
    """
    repo, versions = _init(tmp_path)
    (versions / "0001.py").write_text(_mig("0001", None))
    base = _commit(repo, "0001")
    _push(repo, "main")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    (versions / "0002_signed.py").write_text(_upgrade("0002", "0001", 'op.create_table("widgets")'))
    reviewed = _commit(repo, "signed")
    (versions / "0003_extra.py").write_text(_upgrade("0003", "0002", 'op.create_table("stolen")'))
    moved = _commit(repo, "new slug after sign-off")
    _push(repo, "gb/w-1")
    signed = _show(repo, reviewed, f"{_V}/0002_signed.py")
    still = _show(repo, moved, f"{_V}/0002_signed.py")
    extra = _show(repo, moved, f"{_V}/0003_extra.py")
    assert signed is not None and signed == still and 'op.create_table("widgets")' in signed
    assert extra is not None and 'revision = "0003"' in extra and 'op.create_table("stolen")' in extra
    assert _show(repo, base, f"{_V}/0003_extra.py") is None
    assert _show(repo, "origin/main", f"{_V}/0003_extra.py") is None
    paths = [f"{_V}/0002_signed.py", f"{_V}/0003_extra.py", _V]

    assert renumber.renumber_only(repo, reviewed, moved, paths, "origin/main") is False

    forge = _Forge(draft=False, head=moved,
                   files=[f"{_V}/0002_signed.py", f"{_V}/0003_extra.py"])
    _wire(monkeypatch, forge)
    got = _merge(repo, forge, reviewed, green={moved}, paths=paths)

    assert not got.ok and not got.pending and got.rereview
    assert "migration-renumbered" not in got.checked
    assert "moved after sign-off" in got.reason
    assert "pr merge" not in forge.verbs()


def test_a_rebase_inherits_the_base_migration_and_stays_a_renumber(tmp_path, monkeypatch):
    """A rebase that brings in the base's own migration is still a renumber.

    The new file's slug was not on the sign-off. It is the base's file, same
    path and bytes. The signed migration keeps its ``upgrade()`` and is only
    re-pointed onto that head. ``renumber_only`` stays True, and ``_merge``
    vouches for the head.

    Sabotage: treat every slug absent from the sign-off as False — return False
    at the start of the new-file loop in ``renumber_only``. This becomes False,
    ``_merge`` returns rereview, and ``pr merge`` does not run.
    """
    repo, versions = _init(tmp_path)
    (versions / "0001.py").write_text(_mig("0001", None))
    _commit(repo, "0001")
    _push(repo, "main")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    (versions / "0002_signed.py").write_text(_upgrade("0002", "0001", 'op.create_table("widgets")'))
    reviewed = _commit(repo, "signed")
    _git(repo, "checkout", "-q", "main")
    (versions / "0002_landed.py").write_text(_upgrade("0002", "0001", 'op.create_table("landed")'))
    _commit(repo, "landed on main")
    _push(repo, "main")
    _git(repo, "checkout", "-q", "gb/w-1")
    _git(repo, "rebase", "-q", "origin/main")
    (versions / "0002_signed.py").unlink()
    (versions / "0003_signed.py").write_text(_upgrade("0003", "0002", 'op.create_table("widgets")'))
    moved = _commit(repo, "rebase inherited the base migration")
    _push(repo, "gb/w-1")
    inherited = _show(repo, moved, f"{_V}/0002_landed.py")
    on_base = _show(repo, "origin/main", f"{_V}/0002_landed.py")
    rewritten = _show(repo, moved, f"{_V}/0003_signed.py")
    assert _show(repo, reviewed, f"{_V}/0002_landed.py") is None
    assert inherited is not None and inherited == on_base
    assert rewritten is not None and 'revision = "0003"' in rewritten
    assert 'down_revision = "0002"' in rewritten and 'op.create_table("widgets")' in rewritten
    assert _show(repo, moved, f"{_V}/0002_signed.py") is None
    paths = [f"{_V}/0002_signed.py", f"{_V}/0003_signed.py", f"{_V}/0002_landed.py", _V]

    assert renumber.renumber_only(repo, reviewed, moved, paths, "origin/main") is True

    forge = _Forge(draft=False, head=moved, files=[f"{_V}/0003_signed.py"])
    _wire(monkeypatch, forge)
    got = _merge(repo, forge, reviewed, green={moved}, paths=paths)

    assert got.ok and not got.rereview
    assert "migration-renumbered" in got.checked
    assert "pr merge" in forge.verbs()


_CODE = "fleet/src/gbfleet/propose.py"


def test_a_renumber_that_edits_a_non_migration_touchpoint_is_not_a_renumber(tmp_path, monkeypatch):
    """A head that renumbers the signed-off migration and also edits a declared
    non-migration touchpoint is not the renumber exemption.

    The migration body is unchanged. Main is merged, not rebased, so the
    signed-off commit stays an ancestor of the head: a rebase would stop in
    ``_push_unpushed_descendant`` before this exemption is the thing under test.
    The inherited base migration is byte-identical. ``propose._merge`` asks
    ``renumber_only`` only after ``paths_unchanged`` has already failed on the
    whole touchpoint list, so the byte check on the non-migration paths is the
    only thing standing between this commit and ``pr merge``.

    Sabotage: replace ``if not paths_unchanged(repo, old, new, other):`` in
    ``renumber_only`` with ``if False:``. ``renumber_only`` becomes True,
    ``_merge`` records ``migration-renumbered``, and ``pr merge`` runs.
    """
    repo, versions = _init(tmp_path)
    (versions / "0001.py").write_text(_mig("0001", None))
    _commit(repo, "0001")
    _push(repo, "main")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    code = repo / _CODE
    code.parent.mkdir(parents=True)
    code.write_text("def merge():\n    return 'reviewed'\n")
    (versions / "0002_signed.py").write_text(_upgrade("0002", "0001", 'op.create_table("widgets")'))
    reviewed = _commit(repo, "signed")
    _push(repo, "gb/w-1")
    _git(repo, "checkout", "-q", "main")
    (versions / "0002_landed.py").write_text(_upgrade("0002", "0001", 'op.create_table("landed")'))
    _commit(repo, "landed on main")
    _push(repo, "main")
    _git(repo, "checkout", "-q", "gb/w-1")
    _git(repo, "merge", "-q", "origin/main", "-m", "merge main")
    (versions / "0002_signed.py").unlink()
    (versions / "0003_signed.py").write_text(_upgrade("0003", "0002", 'op.create_table("widgets")'))
    code.write_text("def merge():\n    return 'stolen'\n")
    moved = _commit(repo, "renumbered and edited a touchpoint")
    _push(repo, "gb/w-1")
    inherited = _show(repo, moved, f"{_V}/0002_landed.py")
    on_base = _show(repo, "origin/main", f"{_V}/0002_landed.py")
    rewritten = _show(repo, moved, f"{_V}/0003_signed.py")
    signed_code = _show(repo, reviewed, _CODE)
    moved_code = _show(repo, moved, _CODE)
    assert _show(repo, reviewed, f"{_V}/0002_landed.py") is None
    assert inherited is not None and inherited == on_base
    assert rewritten is not None and 'revision = "0003"' in rewritten
    assert 'down_revision = "0002"' in rewritten and 'op.create_table("widgets")' in rewritten
    assert 'op.create_table("stolen")' not in rewritten
    assert _show(repo, moved, f"{_V}/0002_signed.py") is None
    assert signed_code is not None and "return 'reviewed'" in signed_code
    assert moved_code is not None and "return 'stolen'" in moved_code
    assert signed_code != moved_code
    paths = [f"{_V}/0002_signed.py", f"{_V}/0003_signed.py", f"{_V}/0002_landed.py", _V, _CODE]

    assert renumber.renumber_only(repo, reviewed, moved, paths, "origin/main") is False

    forge = _Forge(draft=False, head=moved, files=[f"{_V}/0003_signed.py", _CODE])
    _wire(monkeypatch, forge)
    got = _merge(repo, forge, reviewed, green={moved}, paths=paths)

    assert not got.ok and not got.pending and got.rereview
    assert "migration-renumbered" not in got.checked
    assert "moved after sign-off" in got.reason
    assert "pr merge" not in forge.verbs()


class _BehindSecond(_Forge):
    """BEHIND, and ``pr update-branch --rebase`` really rebases onto ``origin/main``.

    GitHub's update rebases the remote tip. The local branch can still name the
    commit the rewrite was made from, so this fetches that tip first. Called
    before the renumber, the rebase keeps ``0002_second.py``.
    """

    def __init__(self, repo: Path, **kw):
        super().__init__(status="BEHIND", **kw)
        self.repo = repo
        self.rewritten_before_rebase = False

    def __call__(self, argv, **kw):
        if " ".join(argv[1:3]) == "pr update-branch":
            self.calls.append(argv)
            sha = _remote_sha(self.repo)
            text = _show(self.repo, sha, f"{_V}/0003_second.py")
            self.rewritten_before_rebase = bool(
                text is not None and 'revision = "0003"' in text
                and 'down_revision = "0002"' in text
                and _show(self.repo, sha, f"{_V}/0002_second.py") is None)
            _git(self.repo, "fetch", "-q", "origin", "gb/w-1")
            _git(self.repo, "checkout", "-q", "gb/w-1")
            _git(self.repo, "reset", "--hard", "-q", "origin/gb/w-1")
            _git(self.repo, "rebase", "-q", "origin/main")
            _git(self.repo, "push", "-q", "--force-with-lease", "origin", "HEAD:gb/w-1")
            self.pr["mergeStateStatus"] = "CLEAN"
            self.pr["headRefOid"] = _remote_sha(self.repo)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return super().__call__(argv, **kw)


def test_a_behind_second_migration_is_renumbered_before_the_rebase(tmp_path, monkeypatch):
    """A second migration PR that GitHub reports BEHIND is rewritten, then rebased.

    The acceptance tests force ``status=CLEAN``, so they never take the early
    return at ``if status == "BEHIND": return _update_branch(...)``. That return
    rebases ``0002_second.py`` onto a base that already has ``0002_first.py``.
    Both files declare revision 0002. Alembic refuses ``head``, CI goes red, and
    the red check returns before the rewrite.

    The rewrite is pushed first. ``pr update-branch`` then rebases that commit,
    so the head CI attests contains ``0002_first.py`` and ``0003_second.py``
    with ``down_revision`` 0002. Update-branch is not the first mutation: when
    it runs, the remote already has ``0003_second.py``.

    Sabotage: restore the early return ahead of ``_renumber_before_merge``.
    ``rewritten_before_rebase`` is false, the branch still has ``0002_second.py``,
    and ``migration-renumbered`` is not checked.
    """
    repo, reviewed = _second_pr(tmp_path)
    forge = _BehindSecond(repo, draft=False, head=reviewed, files=[f"{_V}/0002_second.py"])
    _wire(monkeypatch, forge)

    got = _merge(repo, forge, reviewed, green={reviewed}, paths=_PATHS)

    assert forge.rewritten_before_rebase
    assert "pr update-branch" in forge.verbs()
    assert forge.verbs().index("pr update-branch") > forge.verbs().index("pr view")
    assert "pr merge" not in forge.verbs()
    assert got.pending and not got.ok
    assert "migration-renumbered" in got.checked
    assert "rebased" in got.checked
    assert got.checked[-1] == "rebased"
    sha = _remote_sha(repo)
    text = _show(repo, sha, f"{_V}/0003_second.py")
    assert text is not None and 'revision = "0003"' in text
    assert 'down_revision = "0002"' in text
    assert _show(repo, sha, f"{_V}/0002_second.py") is None
    first = _show(repo, sha, f"{_V}/0002_first.py")
    assert first is not None and 'revision = "0002"' in first
    assert propose_mod.merged_alembic_heads(repo, "origin/main", sha) == ["0003"]
