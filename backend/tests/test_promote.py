"""`promote` refuses a Beta cut that has not soaked, and names the check (GRPH-2627).

Three checks, before any edit, upload or `stable` move: the soak for this kind of
cut, one clean drain cycle of that exact version on a Beta host, and no open item
tagged `blocker:<version>`. `--override` skips the first two and never the third.
The reason and the person are written on the release.

These tests drive `cmd_promote` with a fake git, a fake `gh` and injected ledger
reads, so a green run did not publish anything.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import graphban_release as rel  # noqa: E402

SHA = "a" * 40
BOX = "2026.12.49"
FLEET = "fleet-v0.18.76"
DIGEST = "sha256:4c6dae91fe4fe54af6ba19ab144497a953b987a7dd2e305803bc9e2e7d52d9f8"
PUBLISHED = "2026-12-16T00:00:00Z"
T_PUBLISHED = dt.datetime(2026, 12, 16, tzinfo=dt.timezone.utc).timestamp()
HOUR = 3600.0
RULES = (REPO / "scripts/release_rules.json").read_text(encoding="utf-8")


def _proc(stdout="", stderr="", code=0):
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=stdout, stderr=stderr)


class Git:
    def __init__(self, *, on_main=0, rules=RULES, tag=BOX, compat=None, stable="",
                 stable_ancestor=0, cherry="", cherry_code=0, fetch_stable_code=0,
                 stable_ls_code=0):
        self.on_main = on_main
        # `RELEASED_WITH` in SERVER_COMPAT at the cut's commit; None: no such file.
        self.compat = compat
        self.rules = rules
        self.tag = tag
        self.tag_time = str(int(T_PUBLISHED))
        self.push_code = 0
        # "" is no branch. "same" is already the cut. Anything else is that tip.
        self.stable = stable
        self.stable_ancestor = stable_ancestor
        self.cherry = cherry
        self.cherry_code = cherry_code
        self.fetch_stable_code = fetch_stable_code
        self.stable_ls_code = stable_ls_code
        self.calls: list[tuple] = []

    def stable_tip(self) -> str:
        if self.stable == "same":
            return SHA
        return self.stable

    def __call__(self, repo, *args, check=False):
        self.calls.append(args)
        if args[0] == "ls-remote":
            if "refs/heads/stable" in args:
                if self.stable_ls_code:
                    return _proc(code=self.stable_ls_code, stderr="ls-remote failed")
                tip = self.stable_tip()
                if not tip:
                    return _proc("")
                return _proc(f"{tip}\trefs/heads/stable\n")
            return _proc(f"{SHA}\trefs/tags/{self.tag}\n")
        if args[0] == "show" and args[1].endswith(":" + rel.SERVER_COMPAT.as_posix()):
            if self.compat is None:
                return _proc(code=128, stderr="no such path")
            return _proc(f'RELEASED_WITH = "{self.compat}"\n')
        if args[0] == "show":
            return _proc(self.rules)
        if args[0] == "fetch":
            if "refs/heads/stable:refs/remotes/origin/stable" in args:
                return _proc(code=self.fetch_stable_code,
                             stderr="fetch failed" if self.fetch_stable_code else "")
            return _proc(code=1, stderr=f"unexpected git {args}")
        if args[0] == "merge-base":
            if "origin/main" in args:
                return _proc(code=self.on_main)
            return _proc(code=self.stable_ancestor)
        if args[0] == "cherry":
            return _proc(self.cherry, code=self.cherry_code,
                         stderr="cherry failed" if self.cherry_code else "")
        if args[0] == "for-each-ref":
            return _proc(self.tag_time + "\n")
        if args[0] == "push":
            return _proc(code=self.push_code, stderr="rejected" if self.push_code else "")
        return _proc(code=1, stderr=f"unexpected git {args}")

    def pushed_stable(self) -> bool:
        return ("push", "origin", f"{SHA}:refs/heads/stable") in self.calls

    def reset_stable(self) -> bool:
        tip = self.stable_tip()
        return ("push", f"--force-with-lease=refs/heads/stable:{tip}",
                "origin", f"{SHA}:refs/heads/stable") in self.calls


class GH:
    """One box release. After `edit`, the pre-release mark drops and the checksum stays.

    `change_digest` is what the tarball measures as after the edit. A promote that
    does not read it back returns 0, and the checksum test fails.
    """

    def __init__(self, *, prerelease=True, draft=False, created=PUBLISHED, body="Beta notes",
                 digest=DIGEST, change_digest=None, listed=True, latest_after=True,
                 tag=BOX, boxes=None):
        self.prerelease = prerelease
        # Other box releases by CalVer: {calver: is_prerelease}. A fleet's RELEASED_WITH.
        self.boxes = dict(boxes or {})
        self.draft = draft
        self.created_at = created
        self.body = body
        self.digest = digest
        self.change_digest = change_digest
        self.listed = listed
        self.latest_after = latest_after
        self.tag = tag
        self.edited_flag = False
        self.view_code = 0
        self.edit_code = 0
        self.create_code = 0
        self.calls: list[list] = []

    def __call__(self, args):
        self.calls.append(list(args))
        if args[:2] == ["release", "view"] and args[2] in self.boxes:
            return _proc(json.dumps({"tagName": args[2], "isDraft": False,
                                     "isPrerelease": self.boxes[args[2]]}))
        if args[:2] == ["release", "view"]:
            digest = self.digest
            if self.edited_flag and self.change_digest is not None:
                digest = self.change_digest
            assets = [{"name": f"graphban-{self.tag}.tar.gz", "digest": digest}] if digest else []
            view = {"tagName": self.tag, "isDraft": self.draft and not self.edited_flag,
                    "isPrerelease": self.prerelease and not self.edited_flag,
                    "createdAt": self.created_at, "body": self.body, "assets": assets}
            return _proc(json.dumps(view), code=self.view_code)
        if args[:2] == ["release", "edit"]:
            self.edited_flag = True
            return _proc(code=self.edit_code, stderr="edit failed" if self.edit_code else "")
        if args[:2] == ["release", "list"]:
            rows = []
            if self.listed:
                rows.append({"tagName": self.tag,
                             "isLatest": bool(self.latest_after and self.edited_flag),
                             "isPrerelease": self.prerelease and not self.edited_flag})
            return _proc(json.dumps(rows))
        if args[:2] == ["release", "create"]:
            return _proc(code=self.create_code, stderr="create failed" if self.create_code else "")
        return _proc(code=1, stderr=f"unexpected gh {args}")

    def edited(self) -> list | None:
        return next((c for c in self.calls if c[:2] == ["release", "edit"]), None)

    def created(self) -> list | None:
        return next((c for c in self.calls if c[:2] == ["release", "create"]), None)


def _cycles(*rows, governed=True):
    def read():
        return {"governed": governed, "cycles": list(rows)}
    return read


def _none():
    return lambda tags: []


def _blocker(*ids):
    return lambda tags: [{"id": item} for item in ids]


def _beta(**kw):
    row = {"channel": "beta", "box_version": BOX, "fleet_version": "", "cli_version": "",
           "stalled": False, "host": "box-a"}
    row.update(kw)
    return row


def _promote(git, gh, *, version=BOX, now=T_PUBLISHED + 25 * HOUR, override="",
             cycles=None, blockers=None, dry_run=False, holder="ada@box",
             publish_final=None):
    if cycles is None:
        cycles = _cycles(_beta())
    if blockers is None:
        blockers = _none()
    return rel.cmd_promote(
        REPO, version, override=override, dry_run=dry_run, fetch=False, now=now,
        git_run=git, gh_run=gh, cycles=cycles, blockers=blockers, holder=holder,
        publish_final=publish_final)


def test_a_patch_stamp_message_is_what_commit_message_writes():
    text = rel.commit_message("2026.12.49.1", "2026.12.49", "0.18.19")
    untouched = rel.commit_message("2026.12.49.1", "the previous cut", "")
    assert rel._is_patch_stamp_message(text)
    assert rel._is_patch_stamp_message(untouched)
    assert rel._is_patch_stamp_message(text.strip())
    assert not rel._is_patch_stamp_message(rel.commit_message("2026.12.50", "2026.12.49", ""))
    assert not rel._is_patch_stamp_message(text.replace("Patch 1 of", "Patch 9 of", 1))
    assert not rel._is_patch_stamp_message("Stamp patch 2026.12.49.1")


def test_promote_target_names_the_version_a_cycle_ran():
    assert rel.promote_target("2026.12.49") == ("box", "2026.12.49", "2026.12.49")
    assert rel.promote_target(FLEET) == ("fleet", FLEET, "0.18.76rc1")
    assert rel.promote_target("cli-v1.2.3") == ("cli", "cli-v1.2.3", "1.2.3rc1")
    with pytest.raises(ValueError, match="not a box cut"):
        rel.promote_target("0.18.76rc1")
    tags = rel.blocker_tags(FLEET, "0.18.76rc1", "fleet")
    assert tags == [f"blocker:{FLEET}", "blocker:0.18.76rc1", "blocker:0.18.76"]
    assert rel.promote_target("2026.12.49.1") == ("box", "2026.12.49.1", "2026.12.49.1")
    assert rel.promote_target("fleet-v0.18.76.post1") == (
        "fleet", "fleet-v0.18.76.post1", "0.18.76.post1.dev1")
    assert rel.promote_target("cli-v1.2.3.post2") == (
        "cli", "cli-v1.2.3.post2", "1.2.3.post2.dev1")
    assert rel.homebrew_follows("cli-v1.2.3.post1") is True
    post_tags = rel.blocker_tags("fleet-v0.18.76.post1", "0.18.76.post1.dev1", "fleet")
    assert post_tags == [
        "blocker:fleet-v0.18.76.post1",
        "blocker:0.18.76.post1.dev1",
        "blocker:0.18.76.post1",
    ]


def test_a_rules_file_without_hours_uses_the_defaults_and_a_bool_is_not_hours():
    four = json.dumps({rel.RULE_SCANS_CLEAN: True, rel.RULE_ITEMS_DONE: True,
                       rel.RULE_TAG_FREE: True, rel.RULE_LOCK: True})

    def show(text):
        return lambda repo, *args, check=False: _proc(text)

    rules, _where = rel.release_rules(REPO, SHA, git_run=show(four))
    assert rules[rel.RULE_BETA_SOAK] == 24 and rules[rel.RULE_PATCH_SOAK] == 2
    bad, why = rel.release_rules(
        REPO, SHA, git_run=show(json.dumps({rel.RULE_BETA_SOAK: True})))
    assert bad is None and "positive whole number of hours" in why
    zero, why0 = rel.release_rules(
        REPO, SHA, git_run=show(json.dumps({rel.RULE_PATCH_SOAK: 0})))
    assert zero is None and "positive whole number of hours" in why0


def test_promote_refuses_a_cut_younger_than_its_soak(capsys):
    git, gh = Git(), GH()
    rc = _promote(git, gh, now=T_PUBLISHED + 3 * HOUR)
    err = capsys.readouterr().err
    assert rc == 1
    assert "shorter than release.beta_soak_hours (24h)" in err
    assert "3.0h" in err
    assert gh.edited() is None and not git.pushed_stable()


def test_promote_refuses_when_no_beta_host_has_run_this_exact_cut(capsys):
    git, gh = Git(), GH()
    other = _beta(box_version="2026.12.48")
    stable = _beta(channel="stable")
    empty_channel = _beta(channel="")
    rc = _promote(git, gh, cycles=_cycles(other, stable, empty_channel))
    err = capsys.readouterr().err
    assert rc == 1
    assert f"cycle: no Beta host has run {BOX}" in err
    assert "no clean" not in err
    assert gh.edited() is None


def test_a_stalled_beta_cycle_is_not_a_clean_one(capsys):
    git, gh = Git(), GH()
    rc = _promote(git, gh, cycles=_cycles(_beta(stalled=True), _beta(channel="stable")))
    err = capsys.readouterr().err
    assert rc == 1
    assert f"cycle: no clean drain cycle of {BOX} on a Beta host" in err
    assert "no Beta host has run" not in err
    assert gh.edited() is None


def test_unreadable_cycles_are_not_read_as_no_host(capsys):
    git, gh = Git(), GH()
    rc = _promote(git, gh, cycles=_cycles(governed=False))
    err = capsys.readouterr().err
    assert rc == 1 and "drain cycles were not read" in err
    assert "no Beta host" not in err

    def unread():
        raise rel.KindsUnreadable("no API key")

    rc2 = _promote(git, gh, cycles=unread)
    err2 = capsys.readouterr().err
    assert rc2 == 1 and "the ledger could not be read" in err2
    assert "no Beta host" not in err2
    assert gh.edited() is None


def test_override_skips_soak_and_cycle_and_still_refuses_an_open_blocker(capsys):
    git, gh = Git(), GH()
    rc = _promote(git, gh, now=T_PUBLISHED + 1 * HOUR, override="operator saw the box",
                  cycles=_cycles(), blockers=_blocker("GRPH-9"))
    err = capsys.readouterr().err
    assert rc == 1
    assert "blocker: open blocker item(s) for 2026.12.49: GRPH-9" in err
    assert "soak:" not in err and "cycle:" not in err
    assert gh.edited() is None and not any(c[0] == "push" for c in git.calls)


def test_a_blank_override_needs_a_reason_and_does_not_skip_the_soak(capsys):
    git, gh = Git(), GH()
    rc = _promote(git, gh, now=T_PUBLISHED + 3 * HOUR, override="   ")
    err = capsys.readouterr().err
    assert rc == 1
    assert "override needs a reason" in err
    assert "shorter than release.beta_soak_hours" in err
    assert gh.edited() is None


def test_override_records_the_reason_and_who_promoted(capsys):
    git, gh = Git(), GH()
    rc = _promote(git, gh, now=T_PUBLISHED + 1 * HOUR, override="the clock was wrong",
                  cycles=_cycles())
    out = capsys.readouterr().out
    assert rc == 0, out
    edited = gh.edited()
    assert edited is not None
    assert "--prerelease=false" in edited and "--latest=true" in edited
    notes = edited[edited.index("--notes") + 1]
    assert "Promoted by ada@box at 2026-12-16T01:00:00Z." in notes
    assert "Override: the clock was wrong" in notes
    assert "Beta notes" in notes
    assert git.pushed_stable()
    assert "would " not in out


def test_a_patch_uses_the_shorter_soak_and_does_not_move_stable(capsys):
    git, gh = Git(on_main=1), GH()
    young = _promote(git, gh, now=T_PUBLISHED + 1 * HOUR)
    err = capsys.readouterr().err
    assert young == 1
    assert "shorter than release.patch_soak_hours (2h)" in err
    assert "beta_soak_hours" not in err
    assert gh.edited() is None

    git2, gh2 = Git(on_main=1), GH()
    rc = _promote(git2, gh2, now=T_PUBLISHED + 3 * HOUR)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "soak 2h met" in out
    assert gh2.edited() is not None
    assert not any(c[0] == "push" for c in git2.calls)


def test_a_cut_from_main_moves_stable_to_that_commit(capsys):
    git, gh = Git(on_main=0), GH()
    rc = _promote(git, gh)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "soak 24h met" in out
    assert ("push", "origin", f"{SHA}:refs/heads/stable") in git.calls
    assert "moved stable" in out
    assert "unchanged" in out
    assert gh.edited() is not None


def test_stable_already_at_the_cut_is_not_pushed_again(capsys):
    git, gh = Git(on_main=0, stable="same"), GH()
    rc = _promote(git, gh)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert f"stable already at {SHA[:12]}" in out
    assert not any(c[0] == "push" for c in git.calls)
    assert gh.edited() is not None


def test_stable_with_no_patches_of_its_own_fast_forwards(capsys):
    git, gh = Git(on_main=0, stable="b" * 40, stable_ancestor=0), GH()
    rc = _promote(git, gh)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert git.pushed_stable() and not git.reset_stable()
    assert "moved stable" in out
    assert not any(c[0] == "cherry" for c in git.calls)


def test_stable_resets_once_its_patches_are_on_main(capsys):
    patch = "c" * 40
    git, gh = Git(on_main=0, stable="b" * 40, stable_ancestor=1,
                  cherry=f"- {patch}\n"), GH()
    rc = _promote(git, gh)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert git.reset_stable() and not git.pushed_stable()
    assert "reset stable" in out and "its patches are in the cut" in out
    assert ("cherry", SHA, "b" * 40) in git.calls


def test_promote_does_not_reset_stable_when_a_patch_is_not_on_main(capsys):
    """The cut is already promoted. The ref stays: resetting would drop the fix.

    The cherry upstream is the promoted commit, not origin/main. A backport of a
    fix that landed on main after this cut is `+` against the cut.
    """
    patch = "d" * 40
    git, gh = Git(on_main=0, stable="b" * 40, stable_ancestor=1,
                  cherry=f"- {'c' * 40}\n+ {patch}\n"), GH()
    rc = _promote(git, gh)
    err = capsys.readouterr().err
    assert rc == 1
    assert gh.edited() is not None
    assert f"stable has {patch[:12]} which is not in {SHA[:12]}" in err
    assert "not resetting" in err
    assert ("cherry", SHA, "b" * 40) in git.calls
    assert not any(c[0] == "push" for c in git.calls)


def test_an_unreadable_patch_check_does_not_reset_stable(capsys):
    git, gh = Git(on_main=0, stable="b" * 40, stable_ancestor=1, cherry_code=2), GH()
    rc = _promote(git, gh)
    err = capsys.readouterr().err
    assert rc == 1
    assert "not resetting" in err
    assert "not on main" not in err
    assert not any(c[0] == "push" for c in git.calls)


def test_an_unreadable_stable_tip_does_not_move_it(capsys):
    git, gh = Git(on_main=0, stable_ls_code=2), GH()
    rc = _promote(git, gh)
    err = capsys.readouterr().err
    assert rc == 1
    assert "could not read origin/stable" in err
    assert not any(c[0] == "push" for c in git.calls)


def test_promote_refuses_when_the_checksum_changes(capsys):
    """The gated edit is `cmd_promote`. Skipping the after-check returns 0 and moves stable."""
    git, gh = Git(), GH(change_digest="sha256:" + "f" * 64)
    rc = _promote(git, gh)
    err = capsys.readouterr().err
    assert rc == 1
    assert DIGEST in err and "rebuilds nothing" in err
    assert gh.edited() is not None
    assert not git.pushed_stable()


def test_promote_refuses_an_unmeasured_tarball(capsys):
    git, gh = Git(), GH(digest="")
    rc = _promote(git, gh)
    err = capsys.readouterr().err
    assert rc == 1
    assert "unmeasured" in err
    assert gh.edited() is None
    assert not git.pushed_stable()


def test_a_stable_move_that_fails_is_said_after_the_cut_is_promoted(capsys):
    git, gh = Git(on_main=0), GH()
    git.push_code = 1
    rc = _promote(git, gh)
    captured = capsys.readouterr()
    assert rc == 1
    assert gh.edited() is not None
    assert "promoted" in captured.out
    assert "stable did not move" in captured.err


def test_dry_run_does_not_edit_or_push(capsys):
    git, gh = Git(on_main=0), GH()
    rc = _promote(git, gh, dry_run=True)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert gh.edited() is None
    assert not any(c[0] == "push" for c in git.calls)
    assert f"would clear the pre-release mark on {BOX}" in out
    assert "would move stable" in out
    assert "Promoted by ada@box" in out


def test_a_release_that_is_not_beta_is_refused_before_any_ledger_read(capsys):
    git, gh = Git(), GH(prerelease=False, draft=False)

    def unread():
        raise AssertionError("cycles were read for a release that is not Beta")

    rc = _promote(git, gh, cycles=unread)
    err = capsys.readouterr().err
    assert rc == 1 and "is not a Beta pre-release" in err
    assert gh.edited() is None


def test_an_unreadable_ancestry_does_not_take_the_patch_soak(capsys):
    git, gh = Git(on_main=2), GH()
    rc = _promote(git, gh, now=T_PUBLISHED + 3 * HOUR)
    err = capsys.readouterr().err
    assert rc == 1
    assert f"cannot tell whether {BOX} is a cut from main" in err
    assert "soak:" not in err
    assert gh.edited() is None


def test_an_open_blocker_refuses_a_soaked_cut_with_a_clean_cycle(capsys):
    git, gh = Git(), GH()
    rc = _promote(git, gh, blockers=_blocker("GRPH-1", "GRPH-2"))
    err = capsys.readouterr().err
    assert rc == 1
    assert "GRPH-1" in err and "GRPH-2" in err and "blocker:" in err
    assert gh.edited() is None


def test_fleet_promote_publishes_the_final_version_from_the_same_commit(capsys):
    git, gh = Git(on_main=1, tag=FLEET), GH()
    seen = {}

    def upload(repo, sha, kind, final):
        seen["call"] = (sha, kind, final)
        return 0

    ran = _beta(fleet_version="0.18.76rc1", box_version="2026.12.1")
    rc = _promote(git, gh, version=FLEET, cycles=_cycles(ran), publish_final=upload)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert seen["call"] == (SHA, "fleet", "0.18.76")
    created = gh.created()
    assert created is not None and FLEET in created
    notes = created[created.index("--notes") + 1]
    assert "Promoted by ada@box" in notes
    assert not any(c[0] == "push" for c in git.calls)
    assert gh.edited() is None


def test_a_fleet_cycle_of_the_final_number_does_not_count(capsys):
    git, gh = Git(on_main=1, tag=FLEET), GH()

    def upload(*_a, **_k):
        raise AssertionError("published without a cycle of the pre-release")

    final_only = _beta(fleet_version="0.18.76", box_version="")
    rc = _promote(git, gh, version=FLEET, cycles=_cycles(final_only), publish_final=upload)
    err = capsys.readouterr().err
    assert rc == 1
    assert f"cycle: no Beta host has run {FLEET}" in err


def test_a_failed_final_publish_does_not_write_the_promotion_record(capsys):
    git, gh = Git(on_main=1, tag=FLEET), GH()

    def upload(*_a, **_k):
        return 7

    ran = _beta(fleet_version="0.18.76rc1")
    rc = _promote(git, gh, version=FLEET, cycles=_cycles(ran), publish_final=upload)
    capsys.readouterr()
    assert rc == 7
    assert gh.created() is None and gh.edited() is None


def test_a_bool_soak_refuses_before_the_release_is_edited(capsys):
    rules = json.dumps({rel.RULE_BETA_SOAK: True, rel.RULE_PATCH_SOAK: 2,
                        rel.RULE_SCANS_CLEAN: True, rel.RULE_ITEMS_DONE: True,
                        rel.RULE_TAG_FREE: True, rel.RULE_LOCK: True})
    git, gh = Git(rules=rules), GH()
    rc = _promote(git, gh)
    err = capsys.readouterr().err
    assert rc == 1 and "positive whole number of hours" in err
    assert gh.edited() is None


PATCH = "2026.12.49.1"
FLEET_POST = "fleet-v0.18.76.post1"
FLEET_CANARY = "0.18.76.post1.dev1"


def test_a_named_patch_uses_the_short_soak_even_when_the_commit_is_on_main(capsys):
    """Sabotage: in promotion_failures, ignore the suffix and use ancestry only.
    This commit is on main, so the refusal then names beta_soak_hours (24h)."""
    git, gh = Git(on_main=0), GH(tag=PATCH)
    young = _promote(git, gh, version=PATCH, now=T_PUBLISHED + 1 * HOUR,
                     cycles=_cycles(_beta(box_version=PATCH)))
    err = capsys.readouterr().err
    assert young == 1
    assert "shorter than release.patch_soak_hours (2h)" in err
    assert "beta_soak_hours" not in err
    assert gh.edited() is None and not git.pushed_stable()

    git2, gh2 = Git(on_main=0), GH(tag=PATCH)
    rc = _promote(git2, gh2, version=PATCH, now=T_PUBLISHED + 3 * HOUR,
                  cycles=_cycles(_beta(box_version=PATCH)))
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "soak 2h met" in out
    assert f"clean cycle of {PATCH}" in out
    assert gh2.edited() is not None
    assert not git2.pushed_stable()


def test_a_named_patch_keeps_the_short_soak_when_ancestry_cannot_be_read(capsys):
    git, gh = Git(on_main=2), GH(tag=PATCH)
    rc = _promote(git, gh, version=PATCH, now=T_PUBLISHED + 3 * HOUR,
                  cycles=_cycles(_beta(box_version=PATCH)))
    captured = capsys.readouterr()
    assert rc == 0, captured.out + captured.err
    assert "soak 2h met" in captured.out
    assert "cannot tell" not in captured.err
    assert not git.pushed_stable()


def test_fleet_patch_promotes_the_post_after_the_canary_cycle(capsys):
    """A cycle of the post itself is the final number. It does not count."""
    git, gh = Git(on_main=0, tag=FLEET_POST), GH()
    seen = {}

    def upload(repo, sha, kind, final):
        seen["call"] = (sha, kind, final)
        return 0

    young = _promote(git, gh, version=FLEET_POST, now=T_PUBLISHED + 1 * HOUR,
                     cycles=_cycles(_beta(fleet_version=FLEET_CANARY, box_version="")),
                     publish_final=upload)
    err = capsys.readouterr().err
    assert young == 1
    assert "shorter than release.patch_soak_hours (2h)" in err
    assert "call" not in seen and not git.pushed_stable()

    git2, gh2 = Git(on_main=0, tag=FLEET_POST), GH()
    rc = _promote(git2, gh2, version=FLEET_POST, now=T_PUBLISHED + 3 * HOUR,
                  cycles=_cycles(_beta(fleet_version=FLEET_CANARY, box_version="")),
                  publish_final=upload)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert seen["call"] == (SHA, "fleet", "0.18.76.post1")
    assert "soak 2h met" in out
    assert not git2.pushed_stable()

    def refuse(*_a, **_k):
        raise AssertionError("published without a cycle of the canary")

    git3, gh3 = Git(on_main=0, tag=FLEET_POST), GH()
    post_only = _beta(fleet_version="0.18.76.post1", box_version="")
    rc3 = _promote(git3, gh3, version=FLEET_POST, now=T_PUBLISHED + 3 * HOUR,
                   cycles=_cycles(post_only), publish_final=refuse)
    err3 = capsys.readouterr().err
    assert rc3 == 1
    assert f"cycle: no Beta host has run {FLEET_POST}" in err3


BETA_BOX = "2026.12.52"
FLEET_RC = "fleet-v0.18.78"


def _fleet_cycle():
    return _cycles(_beta(fleet_version="0.18.78rc1", box_version=BETA_BOX))


def test_a_fleet_whose_released_with_box_is_still_beta_is_refused(capsys):
    """GRPH-2664. Sabotage: drop the box_order_failure call in cmd_promote; this
    publishes the fleet and the test fails."""
    git = Git(on_main=1, tag=FLEET_RC, compat=BETA_BOX)
    gh = GH(boxes={BETA_BOX: True})

    def upload(*_a, **_k):
        raise AssertionError("published a fleet whose box is still Beta")

    rc = _promote(git, gh, version=FLEET_RC, cycles=_fleet_cycle(), publish_final=upload)
    err = capsys.readouterr().err
    assert rc == 1
    assert f"needs box {BETA_BOX} (its RELEASED_WITH), which is not on Stable" in err
    assert f"Promote {BETA_BOX} first" in err
    assert gh.created() is None and not git.pushed_stable()


def test_override_does_not_skip_the_box_order(capsys):
    git = Git(on_main=1, tag=FLEET_RC, compat=BETA_BOX)
    gh = GH(boxes={BETA_BOX: True})

    def upload(*_a, **_k):
        raise AssertionError("override published a fleet whose box is still Beta")

    rc = _promote(git, gh, version=FLEET_RC, override="operator saw it", cycles=_cycles(),
                  publish_final=upload)
    err = capsys.readouterr().err
    assert rc == 1
    assert f"needs box {BETA_BOX}" in err
    assert "soak:" not in err and "cycle:" not in err


def test_the_same_fleet_after_its_box_is_promoted_is_accepted(capsys):
    git = Git(on_main=1, tag=FLEET_RC, compat=BETA_BOX)
    gh = GH(boxes={BETA_BOX: False})
    seen = {}

    def upload(repo, sha, kind, final):
        seen["call"] = (sha, kind, final)
        return 0

    rc = _promote(git, gh, version=FLEET_RC, cycles=_fleet_cycle(), publish_final=upload)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert seen["call"] == (SHA, "fleet", "0.18.78")
    assert "RELEASED_WITH names is on Stable" in out


def test_a_cli_cut_is_held_to_the_same_box_order(capsys):
    git = Git(on_main=1, tag="cli-v1.2.3", compat=BETA_BOX)
    gh = GH(boxes={BETA_BOX: True})
    rc = _promote(git, gh, version="cli-v1.2.3",
                  cycles=_cycles(_beta(cli_version="1.2.3rc1")),
                  publish_final=lambda *_a, **_k: 0)
    err = capsys.readouterr().err
    assert rc == 1 and f"needs box {BETA_BOX}" in err


def test_an_unreadable_released_with_or_box_release_refuses(capsys):
    git = Git(on_main=1, tag=FLEET_RC, compat="not-a-calver")
    rc = _promote(git, GH(), version=FLEET_RC, cycles=_fleet_cycle(),
                  publish_final=lambda *_a, **_k: 0)
    err = capsys.readouterr().err
    assert rc == 1 and "no readable RELEASED_WITH" in err

    git2 = Git(on_main=1, tag=FLEET_RC, compat=BETA_BOX)
    gh2 = GH()
    gh2.boxes = {}
    gh2.view_code = 1
    rc2 = _promote(git2, gh2, version=FLEET_RC, cycles=_fleet_cycle(),
                   publish_final=lambda *_a, **_k: 0)
    err2 = capsys.readouterr().err
    assert rc2 == 1 and f"did not say whether {BETA_BOX} is on Stable" in err2


class TwoTags(Git):
    """One remote with both the box tag and the fleet tag on the same commit."""

    def __call__(self, repo, *args, check=False):
        if args[0] == "ls-remote":
            self.calls.append(args)
            name = args[-1].rsplit("/", 1)[-1]
            return _proc(f"{SHA}\trefs/tags/{name}\n")
        return super().__call__(repo, *args, check=check)


def test_box_and_fleet_in_one_call_promote_the_box_first(capsys):
    assert rel.promote_order([FLEET_RC, BETA_BOX, "cli-v1.2.3"]) == [
        BETA_BOX, FLEET_RC, "cli-v1.2.3"]
    git = TwoTags(on_main=1, compat=BETA_BOX)
    gh = GH(tag=BETA_BOX)
    uploads: list[str] = []
    rc = rel.cmd_promote_many(
        REPO, [FLEET_RC, BETA_BOX], override="", dry_run=False, fetch=False,
        now=T_PUBLISHED + 25 * HOUR, git_run=git, gh_run=gh,
        cycles=_cycles(_beta(box_version=BETA_BOX),
                       _beta(fleet_version="0.18.78rc1", box_version=BETA_BOX)),
        blockers=_none(), holder="ada@box",
        publish_final=lambda repo, sha, kind, final: uploads.append(final) or 0)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert out.index(f"promoted {BETA_BOX}") < out.index(f"promote {FLEET_RC}:")
    assert gh.edited() is not None and uploads == ["0.18.78"]


def test_a_box_promoted_earlier_in_the_call_counts_without_reading_it_again(capsys):
    git = Git(on_main=1, tag=FLEET_RC, compat=BETA_BOX)
    gh = GH(boxes={BETA_BOX: True})
    rc = rel.cmd_promote(
        REPO, FLEET_RC, fetch=False, now=T_PUBLISHED + 25 * HOUR, git_run=git, gh_run=gh,
        cycles=_fleet_cycle(), blockers=_none(), holder="ada@box",
        publish_final=lambda *_a, **_k: 0, promoted_boxes=frozenset({BETA_BOX}))
    out = capsys.readouterr().out
    assert rc == 0, out
    assert not any(c[:3] == ["release", "view", BETA_BOX] for c in gh.calls)


def test_a_refused_box_in_one_call_stops_before_the_fleet(capsys):
    git = Git(on_main=1, tag=BETA_BOX)
    gh = GH(tag=BETA_BOX)

    def upload(*_a, **_k):
        raise AssertionError("published the fleet after its box was refused")

    rc = rel.cmd_promote_many(
        REPO, [FLEET_RC, BETA_BOX], override="", dry_run=False, fetch=False,
        now=T_PUBLISHED + 1 * HOUR, git_run=git, gh_run=gh,
        cycles=_cycles(_beta(box_version=BETA_BOX)), blockers=_none(), holder="ada@box",
        publish_final=upload)
    err = capsys.readouterr().err
    assert rc == 1 and f"{BETA_BOX} has been on Beta for 1.0h, shorter than" in err


def _run_git(argv, *, check=True, env=None):
    """Run real git; a failure says what git said, not only that it failed.

    GRPH-2919: these five tests failed together in CI's backend-postgres leg on a
    branch that did not touch them, and `check=True` raised CalledProcessError,
    whose message carries the command and exit code but not stderr. The host was
    in a global OOM at the time, which git reports on stderr ("Cannot allocate
    memory", "Out of memory, malloc failed"). A test name alone could not say so.
    """
    proc = subprocess.run(argv, capture_output=True, text=True, env=env)
    if check and proc.returncode != 0:
        raise AssertionError(
            f"{' '.join(map(str, argv))} exited {proc.returncode}\n"
            f"stderr: {(proc.stderr or '').strip()}\nstdout: {(proc.stdout or '').strip()}")
    return proc


def _git(repo, *args, check=True, env=None):
    return _run_git(["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
                    check=check, env=env)


def _init(path, *, bare=False):
    return _run_git(["git", "init", *(["--bare"] if bare else []), "-b", "main", str(path)])


def test_a_real_git_failure_names_what_git_said(tmp_path):
    """GRPH-2919: a CI failure of the real-git tests has to carry git's stderr."""
    missing = tmp_path / "not-a-repo"
    with pytest.raises(AssertionError) as caught:
        _git(missing, "rev-parse", "HEAD")
    message = str(caught.value)
    assert "rev-parse HEAD exited" in message
    assert str(missing) in message.split("stderr:", 1)[1], message


def _write_version_files(work: pathlib.Path, version: str) -> None:
    """Version files with one scalar each, in the shape `stamp()` rewrites."""
    bodies = {
        rel.VERSION_PY: f'__version__ = "{version}"\n',
        rel.PYPROJECT: f'[project]\nname = "graphban-api"\nversion = "{version}"\n',
        rel.UV_LOCK: f'[[package]]\nname = "graphban-api"\nversion = "{version}"\n',
        rel.PACKAGE_JSON: f'{{"name": "web", "version": "{version}"}}\n',
    }
    for rel_path, body in bodies.items():
        path = work / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")


def _remote_repo(tmp_path: pathlib.Path) -> pathlib.Path:
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    _init(bare, bare=True)
    _init(work)
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "t")
    _git(work, "remote", "add", "origin", str(bare))
    return work


def _tip(repo, ref):
    proc = _git(repo, "ls-remote", "origin", ref, check=False)
    assert proc.returncode == 0, proc.stderr
    line = (proc.stdout or "").strip()
    return line.split()[0] if line else ""


def test_moving_stable_on_a_real_repo_fast_forwards_and_refuses_a_patch_main_lacks(tmp_path, capsys):
    """The fake answers whatever it was told. This one runs git: create, fast-forward,
    refuse a patch the cut does not contain, then reset once that patch is in the
    promoted commit."""
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    _init(bare, bare=True)
    _init(work)
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "t")
    (work / "f").write_text("a\n", encoding="utf-8")
    _git(work, "add", "f")
    _git(work, "commit", "-m", "a")
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    _git(work, "fetch", "origin", "refs/heads/main:refs/remotes/origin/main")
    sha_a = _git(work, "rev-parse", "HEAD").stdout.strip()

    assert rel._move_stable(work, sha_a, dry_run=False, git_run=rel.git) == 0
    assert _tip(work, "refs/heads/stable") == sha_a
    assert "moved stable" in capsys.readouterr().out

    (work / "f").write_text("b\n", encoding="utf-8")
    _git(work, "commit", "-am", "b")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    _git(work, "fetch", "origin", "refs/heads/main:refs/remotes/origin/main")
    sha_b = _git(work, "rev-parse", "HEAD").stdout.strip()
    assert rel._move_stable(work, sha_b, dry_run=False, git_run=rel.git) == 0
    assert _tip(work, "refs/heads/stable") == sha_b
    assert "moved stable" in capsys.readouterr().out

    _git(work, "fetch", "origin", "refs/heads/stable:refs/remotes/origin/stable")
    _git(work, "checkout", "-B", "stable", "origin/stable")
    (work / "f").write_text("patch\n", encoding="utf-8")
    _git(work, "commit", "-am", "patch only on stable")
    _git(work, "push", "origin", "HEAD:refs/heads/stable")
    patch = _git(work, "rev-parse", "HEAD").stdout.strip()

    _git(work, "checkout", "main")
    (work / "g").write_text("c\n", encoding="utf-8")
    _git(work, "add", "g")
    _git(work, "commit", "-m", "c")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    _git(work, "fetch", "origin", "refs/heads/main:refs/remotes/origin/main")
    sha_c = _git(work, "rev-parse", "HEAD").stdout.strip()

    refused = rel._move_stable(work, sha_c, dry_run=False, git_run=rel.git)
    err = capsys.readouterr().err
    assert refused == 1
    assert patch[:12] in err and f"not in {sha_c[:12]}" in err
    assert _tip(work, "refs/heads/stable") == patch

    # The promoted commit has to contain the patch. Cherry-picking it onto main
    # after sha_c does not put it inside sha_c; that refusal is the next test.
    _git(work, "cherry-pick", patch)
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    sha_with = _git(work, "rev-parse", "HEAD").stdout.strip()
    reset = rel._move_stable(work, sha_with, dry_run=False, git_run=rel.git)
    out = capsys.readouterr().out
    assert reset == 0, out
    assert "reset stable" in out
    assert _tip(work, "refs/heads/stable") == sha_with

    again = rel._move_stable(work, sha_with, dry_run=False, git_run=rel.git)
    assert again == 0
    assert f"stable already at {sha_with[:12]}" in capsys.readouterr().out
    assert _tip(work, "refs/heads/stable") == sha_with


def test_a_fix_that_lands_on_main_after_the_cut_is_not_dropped(tmp_path, capsys):
    """Cut, then a fix merges to main and is backported onto stable.

    Promoting the earlier cut must refuse. Current main contains the fix, and
    the cut does not, so a reset would move stable backwards off the backport.
    `git cherry origin/main` would allow that reset; `git cherry <cut>` must not.
    """
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    _init(bare, bare=True)
    _init(work)
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "t")
    (work / "base").write_text("base\n", encoding="utf-8")
    _git(work, "add", "base")
    _git(work, "commit", "-m", "base")
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    sha_base = _git(work, "rev-parse", "HEAD").stdout.strip()
    assert rel._move_stable(work, sha_base, dry_run=False, git_run=rel.git) == 0
    capsys.readouterr()

    (work / "cut").write_text("cut\n", encoding="utf-8")
    _git(work, "add", "cut")
    _git(work, "commit", "-m", "the soaking cut")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    sha_cut = _git(work, "rev-parse", "HEAD").stdout.strip()

    (work / "fix").write_text("fix\n", encoding="utf-8")
    _git(work, "add", "fix")
    _git(work, "commit", "-m", "fix merged after the cut")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    sha_fix = _git(work, "rev-parse", "HEAD").stdout.strip()
    _git(work, "fetch", "origin", "refs/heads/main:refs/remotes/origin/main")
    _git(work, "fetch", "origin", "refs/heads/stable:refs/remotes/origin/stable")
    _git(work, "checkout", "-B", "stable", "origin/stable")
    _git(work, "cherry-pick", sha_fix)
    _git(work, "push", "origin", "HEAD:refs/heads/stable")
    backport = _git(work, "rev-parse", "HEAD").stdout.strip()

    # The setup the bug hides in: the backport's patch is on current main, and
    # it is not in the cut. If these two disagree, the fixture is not the case.
    on_main = _git(work, "cherry", "origin/main", backport)
    in_cut = _git(work, "cherry", sha_cut, backport)
    assert on_main.stdout.strip().startswith("-"), on_main.stdout
    assert in_cut.stdout.strip().startswith("+"), in_cut.stdout

    refused = rel._move_stable(work, sha_cut, dry_run=False, git_run=rel.git)
    err = capsys.readouterr().err
    assert refused == 1
    assert backport[:12] in err and f"not in {sha_cut[:12]}" in err
    assert _tip(work, "refs/heads/stable") == backport


def test_a_backport_and_a_stamp_on_stable_still_resets(tmp_path, capsys):
    """Cut, patch the stable line, then promote the next cut.

    Base .49, then on main a fix and a stamp of .50 (the cut). Stable
    cherry-picks the fix and stamps .49.1. `git cherry` marks the fix `-` and
    the stamp `+`, because main never has .49.1. The reset still happens: that
    commit only re-stamps the version files. A fix the cut lacks still refuses,
    in the test above this one.
    """
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    _init(bare, bare=True)
    _init(work)
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "t")
    _write_version_files(work, "2026.12.49")
    _git(work, "add", *[path.as_posix() for path in rel.STAMP_PATHS])
    _git(work, "commit", "-m", "base .49")
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    sha_base = _git(work, "rev-parse", "HEAD").stdout.strip()
    assert rel._move_stable(work, sha_base, dry_run=False, git_run=rel.git) == 0
    capsys.readouterr()

    (work / "fix").write_text("fix\n", encoding="utf-8")
    _git(work, "add", "fix")
    _git(work, "commit", "-m", "fix")
    sha_fix = _git(work, "rev-parse", "HEAD").stdout.strip()
    rel.stamp(work, "2026.12.50")
    _git(work, "add", *[path.as_posix() for path in rel.STAMP_PATHS])
    _git(work, "commit", "-m", "stamp .50")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    sha_cut = _git(work, "rev-parse", "HEAD").stdout.strip()

    _git(work, "fetch", "origin", "refs/heads/stable:refs/remotes/origin/stable")
    _git(work, "checkout", "-B", "stable", "origin/stable")
    # A frozen committer date would replay the fix as the same object, which is
    # already in the cut. The backport on stable is a new commit with the same patch.
    picked = os.environ.copy()
    picked["GIT_AUTHOR_DATE"] = "2020-01-01T00:00:00 +0000"
    picked["GIT_COMMITTER_DATE"] = "2020-01-02T00:00:00 +0000"
    _git(work, "cherry-pick", sha_fix, env=picked)
    backport = _git(work, "rev-parse", "HEAD").stdout.strip()
    assert backport != sha_fix
    rel.stamp(work, "2026.12.49.1")
    message = rel.commit_message("2026.12.49.1", "2026.12.49", "")
    (work / "stamp-msg").write_text(message, encoding="utf-8")
    _git(work, "add", *[path.as_posix() for path in rel.STAMP_PATHS])
    _git(work, "commit", "-F", "stamp-msg")
    _git(work, "push", "origin", "HEAD:refs/heads/stable")
    stamp = _git(work, "rev-parse", "HEAD").stdout.strip()

    listed = _git(work, "cherry", "-v", sha_cut, stamp)
    marks = {}
    for line in listed.stdout.splitlines():
        mark, _, rest = line.strip().partition(" ")
        if rest:
            marks[rest.split()[0]] = mark
    assert marks.get(backport) == "-", listed.stdout
    assert marks.get(stamp) == "+", listed.stdout

    reset = rel._move_stable(work, sha_cut, dry_run=False, git_run=rel.git)
    captured = capsys.readouterr()
    assert reset == 0, captured.out + captured.err
    assert "reset stable" in captured.out
    assert _tip(work, "refs/heads/stable") == sha_cut


def test_a_dependency_bump_on_stable_is_not_a_restamp(tmp_path, capsys):
    """A dependency bump that only edits a stamp path is a fix.

    The cut is main plus one unrelated commit. Stable is the base plus
    `security: bump x to 1.1`, which edits `backend/pyproject.toml` and does
    not change the product version. Those paths are what `stamp()` writes, and
    the reset used to drop the bump.
    """
    work = _remote_repo(tmp_path)
    _write_version_files(work, "2026.12.49")
    _git(work, "add", *[path.as_posix() for path in rel.STAMP_PATHS])
    _git(work, "commit", "-m", "base .49")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    sha_base = _git(work, "rev-parse", "HEAD").stdout.strip()
    assert rel._move_stable(work, sha_base, dry_run=False, git_run=rel.git) == 0
    capsys.readouterr()

    (work / "unrelated").write_text("unrelated\n", encoding="utf-8")
    _git(work, "add", "unrelated")
    _git(work, "commit", "-m", "unrelated")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    sha_cut = _git(work, "rev-parse", "HEAD").stdout.strip()

    _git(work, "fetch", "origin", "refs/heads/stable:refs/remotes/origin/stable")
    _git(work, "checkout", "-B", "stable", "origin/stable")
    pyproject = work / rel.PYPROJECT
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8") + 'dependencies = ["x==1.1"]\n',
        encoding="utf-8")
    _git(work, "commit", "-am", "security: bump x to 1.1")
    _git(work, "push", "origin", "HEAD:refs/heads/stable")
    bump = _git(work, "rev-parse", "HEAD").stdout.strip()

    missing, unread = rel._patches_not_in_cut(work, bump, sha_cut, rel.git)
    assert unread == "", unread
    assert missing == [bump]

    refused = rel._move_stable(work, sha_cut, dry_run=False, git_run=rel.git)
    err = capsys.readouterr().err
    assert refused == 1
    assert bump[:12] in err and f"not in {sha_cut[:12]}" in err
    assert _tip(work, "refs/heads/stable") == bump


def test_a_stamp_message_alone_does_not_drop_a_fix(tmp_path, capsys):
    """The patch `commit_message` does not make a commit a re-stamp.

    The commit uses that message and adds a fix file. Resetting would drop
    the fix. The message used to be enough on its own.
    """
    work = _remote_repo(tmp_path)
    _write_version_files(work, "2026.12.49")
    _git(work, "add", *[path.as_posix() for path in rel.STAMP_PATHS])
    _git(work, "commit", "-m", "base .49")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    sha_base = _git(work, "rev-parse", "HEAD").stdout.strip()
    assert rel._move_stable(work, sha_base, dry_run=False, git_run=rel.git) == 0
    capsys.readouterr()

    (work / "unrelated").write_text("unrelated\n", encoding="utf-8")
    _git(work, "add", "unrelated")
    _git(work, "commit", "-m", "unrelated")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    sha_cut = _git(work, "rev-parse", "HEAD").stdout.strip()

    _git(work, "fetch", "origin", "refs/heads/stable:refs/remotes/origin/stable")
    _git(work, "checkout", "-B", "stable", "origin/stable")
    (work / "fix").write_text("fix\n", encoding="utf-8")
    message = rel.commit_message("2026.12.49.1", "2026.12.49", "")
    (work / "stamp-msg").write_text(message, encoding="utf-8")
    _git(work, "add", "fix")
    _git(work, "commit", "-F", "stamp-msg")
    _git(work, "push", "origin", "HEAD:refs/heads/stable")
    fix = _git(work, "rev-parse", "HEAD").stdout.strip()
    assert rel._is_patch_stamp_message(message)

    missing, unread = rel._patches_not_in_cut(work, fix, sha_cut, rel.git)
    assert unread == "", unread
    assert missing == [fix]

    refused = rel._move_stable(work, sha_cut, dry_run=False, git_run=rel.git)
    err = capsys.readouterr().err
    assert refused == 1
    assert fix[:12] in err and f"not in {sha_cut[:12]}" in err
    assert _tip(work, "refs/heads/stable") == fix


def _stable_at_base_with_cut(tmp_path, capsys):
    """Stable sits on base .49. The cut is that base plus one unrelated commit."""
    work = _remote_repo(tmp_path)
    _write_version_files(work, "2026.12.49")
    _git(work, "add", *[path.as_posix() for path in rel.STAMP_PATHS])
    _git(work, "commit", "-m", "base .49")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    sha_base = _git(work, "rev-parse", "HEAD").stdout.strip()
    assert rel._move_stable(work, sha_base, dry_run=False, git_run=rel.git) == 0
    capsys.readouterr()

    (work / "unrelated").write_text("unrelated\n", encoding="utf-8")
    _git(work, "add", "unrelated")
    _git(work, "commit", "-m", "unrelated")
    _git(work, "push", "origin", "HEAD:refs/heads/main")
    sha_cut = _git(work, "rev-parse", "HEAD").stdout.strip()

    _git(work, "fetch", "origin", "refs/heads/stable:refs/remotes/origin/stable")
    _git(work, "checkout", "-B", "stable", "origin/stable")
    return work, sha_cut


def _assert_stamp_bytes(work: pathlib.Path, commit: str, version: str) -> None:
    """The commit's version files are exactly `stamp()`'s substitutions."""
    for rel_path in rel.STAMP_PATHS:
        spec = rel_path.as_posix()
        before = _git(work, "show", f"{commit}^:{spec}").stdout
        after = _git(work, "show", f"{commit}:{spec}").stdout
        assert rel._text_after_stamp(rel_path, before, version) == after, spec


def _refuse_reset(work, commit: str, sha_cut: str, capsys) -> None:
    missing, unread = rel._patches_not_in_cut(work, commit, sha_cut, rel.git)
    assert unread == "", unread
    assert missing == [commit]
    assert rel._is_version_restamp(work, commit, rel.git) is False

    refused = rel._move_stable(work, sha_cut, dry_run=False, git_run=rel.git)
    err = capsys.readouterr().err
    assert refused == 1
    assert commit[:12] in err and f"not in {sha_cut[:12]}" in err
    assert _tip(work, "refs/heads/stable") == commit


def test_a_patch_stamp_that_also_bumps_a_dependency_is_not_dropped(tmp_path, capsys):
    """A .49.1 stamp that also edits a dependency is a fix.

    Stable is the cut's base plus one commit. That commit runs `stamp()` to
    2026.12.49.1 and appends a dependency line in `backend/pyproject.toml`.
    The version is a later patch and every path is one `stamp()` writes, so
    the version check and the path check both pass. The dependency line is
    the only byte `stamp()` would not have written. Dropping `rewritten !=
    after` resets stable past the bump.
    """
    work, sha_cut = _stable_at_base_with_cut(tmp_path, capsys)
    rel.stamp(work, "2026.12.49.1")
    pyproject = work / rel.PYPROJECT
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8") + 'dependencies = ["x==1.1"]\n',
        encoding="utf-8")
    _git(work, "commit", "-am", "stamp .49.1 and bump x to 1.1")
    _git(work, "push", "origin", "HEAD:refs/heads/stable")
    commit = _git(work, "rev-parse", "HEAD").stdout.strip()

    shown = _git(work, "show", f"{commit}:{rel.PYPROJECT.as_posix()}").stdout
    assert 'dependencies = ["x==1.1"]' in shown
    assert 'version = "2026.12.49.1"' in shown
    _refuse_reset(work, commit, sha_cut, capsys)


def test_a_pure_stamp_of_a_non_patch_version_is_not_dropped(tmp_path, capsys):
    """A pure stamp of 2026.12.50 is not a patch re-stamp.

    The bytes are exactly what `stamp()` writes, and the version is after
    the parent's. Patch 0 is a main cut, not the `.N.P` commit the reset may
    drop. Removing `parsed[3] < 1` treats it as a re-stamp and resets past it.
    """
    work, sha_cut = _stable_at_base_with_cut(tmp_path, capsys)
    rel.stamp(work, "2026.12.50")
    _git(work, "commit", "-am", "stamp .50")
    _git(work, "push", "origin", "HEAD:refs/heads/stable")
    commit = _git(work, "rev-parse", "HEAD").stdout.strip()
    _assert_stamp_bytes(work, commit, "2026.12.50")
    _refuse_reset(work, commit, sha_cut, capsys)


def test_a_pure_stamp_of_an_older_patch_is_not_dropped(tmp_path, capsys):
    """A stamp-shaped commit that moves the version backwards is not a re-stamp.

    The bytes match `stamp()`'s substitutions for 2026.12.48.1, and the suffix
    is a patch, so `parsed[3] < 1` does not catch it. It is older than
    2026.12.49. Removing `parsed <= previous` treats it as a re-stamp.
    `stamp()` itself refuses this version; the commit is those substitutions.
    """
    work, sha_cut = _stable_at_base_with_cut(tmp_path, capsys)
    version = "2026.12.48.1"
    for rel_path, pattern, repl, _label in rel._stamp_edits(version):
        text = (work / rel_path).read_text(encoding="utf-8")
        new, count = pattern.subn(repl, text, count=1)
        assert count == 1, rel_path
        (work / rel_path).write_text(new, encoding="utf-8")
    _git(work, "commit", "-am", "stamp .48.1")
    _git(work, "push", "origin", "HEAD:refs/heads/stable")
    commit = _git(work, "rev-parse", "HEAD").stdout.strip()
    _assert_stamp_bytes(work, commit, version)
    _refuse_reset(work, commit, sha_cut, capsys)
