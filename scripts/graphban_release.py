#!/usr/bin/env python3
"""Stamp, pack, and publish a Graphban CalVer cut.

A release is a named `YYYY.MM.N` on main, an annotated tag of that name, and a
GitHub Release whose asset is `graphban-<tag>.tar.gz`. GitHub's source zip is
not a release. `publish` creates that Release as a pre-release and passes
`--latest=false`, so `/releases/latest` (what a Stable box reads) does not move.
Settings → Updates reads `/releases/latest` and Install applies that tag —
compose via the host helper, native via `graphban_host.py upgrade`.

A `fleet-vX.Y.ZrcN` or `cli-vX.Y.ZrcN` tag publishes that pre-release. The final
tag on the same commit publishes `X.Y.Z`: `beta-pypi` sets the version from the
tag before `uv build`, because the commit still carries `X.Y.ZrcN`. A final tag
with no Beta pre-release is not a promotion — `beta-pypi` rewrites it to
`X.Y.Zrc1` and the final is not uploaded.

    python3 scripts/graphban_release.py next
    python3 scripts/graphban_release.py stamp          # writes the three version files
    python3 scripts/graphban_release.py notes          # what landed since the previous CalVer
    python3 scripts/graphban_release.py publish        # after the stamp is on origin/main
    python3 scripts/graphban_release.py patch          # next box patch of origin/stable
    python3 scripts/graphban_release.py patch --stamp  # write YYYY.MM.N.P on a stable checkout
    python3 scripts/graphban_release.py patch fleet    # next fleet post: 0.18.76.post1
    python3 scripts/graphban_release.py publish 2026.12.49.1 --ref origin/stable
    python3 scripts/graphban_release.py promote 2026.12.50   # after the soak, a person
    python3 scripts/graphban_release.py promote 2026.12.49.1 # a patch, after patch_soak_hours
    python3 scripts/graphban_release.py promote fleet-v0.18.76.post1
    python3 scripts/graphban_release.py promote 2026.12.52 fleet-v0.18.78  # box first
    python3 scripts/graphban_release.py check-major-bump fleet-v2.0.0   # release-*.yml run this
    python3 scripts/graphban_release.py check-fleet-tag fleet-v0.18.78rc1 --pr 3430  # or the branch
    python3 scripts/graphban_release.py beta-pypi fleet-v0.18.76         # no pre-release: X.Y.Z -> rc1
    python3 scripts/graphban_release.py beta-pypi fleet-v0.18.76         # promotion: rcN -> X.Y.Z
    python3 scripts/graphban_release.py fleet-bump 0.18.75   # fleet version + RELEASED_WITH
    python3 scripts/graphban_release.py fleet-bump 0.18.76rc1  # a Beta cut carries the rc
    python3 scripts/graphban_release.py cli-bump 0.8.45rc1   # cli/pyproject.toml + cli/uv.lock
    python3 scripts/graphban_release.py v1-ready       # do the 1.0 exit criteria hold today?
    python3 scripts/graphban_release.py check-promotion fleet-v0.18.76 --ref HEAD
    python3 scripts/graphban_release.py check-tag-version fleet-v0.18.76rc1 --pyproject fleet/pyproject.toml
    python3 scripts/graphban_release.py homebrew-channel cli-v0.18.76
    python3 scripts/graphban_release.py promote-box 2026.12.49   # refused; run promote

Does not merge to main, does not apply to a box (Install is the operator gate),
and `stamp` does not touch fleet: that package has its own version and its own command,
`fleet-bump`, which also moves the box CalVer a gbfleet refuses to run below (GRPH-2526).

Channels (GRPH-2620): a Beta box cut is a GitHub pre-release. `promote` clears
that mark and marks the same release latest, after the soak, a clean cycle and
the blocker check. It does not pack and does not upload; the tarball checksum
must exist before the edit and match after it, and a release with no checksum
is not promoted. `promote-box` refuses and names `promote <version>`: it does
not check the soak, so it is not a second way through. A Beta fleet or CLI cut
is the tag `X.Y.ZrcN` with that version in
pyproject. Promoting it tags the final `X.Y.Z` on that same commit; the build
sets the version from the tag, so pyproject can stay `X.Y.ZrcN`. `check-promotion`
refuses a final tag that is not that pre-release's commit. A final with no
pre-release is not a promotion — the command says so, and does not call it the
same commit. `check-major-bump` accepts an rc tag; the rc and the final of the
same `X.Y.Z` are not a major bump. The gban Homebrew formula lives in
`asc-me/homebrew-tap` (`Formula/gban.rb`) and follows a Stable CLI cut only.
`release-cli.yml` does not edit that tap.

The notes tag each change (GRPH-1359): `[fleet X]` / `[cli X]` when its commit moved that
package's `version =` line. The Since list is grouped by task (GRPH-3490; format in
docs/releasing.md): a heading per PRD, then Fixes, Performance, Other changes, Security.
Kinds, PRDs and
the items-done rule read the ledger over MCP (`POST /api/mcp` with `X-API-Key`), not
`GET /api/items/{id}` — that route accepts only a user JWT, so an agent key is refused there
(GRPH-2603). Status is a lean `search_items` (id, title, status). The partial mark is a
second lean `search_items` with `tags=["partial"]`: an id in that result carries the tag.
`fields=full` is not that read. The handler builds the full dict for every project item and
only then slices the page, so each full page took about 22s on the live ledger — over the
10s timeout — and paging 100 rows at a time walked the whole project (GRPH-2604). Kind is
not on a lean row. Notes and the hotfix check take it from one `fields=full` call whose
limit covers the project and whose timeout is 60s, not from a page of 100 and not from
`get_item_details` per item. The lean status reads wait the same 60s (GRPH-3690): on a
busy server they passed 10s. A read that times out once is retried; a read that keeps
failing still refuses. The server is the one gban already uses: `GRAPHBAN_URL` or `url` in
`~/.graphban/gban.json`, and `GRAPHBAN_API_KEY` or the project key `gban setup` stored in
`~/.graphban/supervisor.json` (a `gb_sk_…` key). Unreadable tasks still publish, as a plain
list; the command says it could not read the tasks, and why. A refused key on the items-done rule does not
publish, and the message says the key was refused.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import getpass
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

CALVER_RE = re.compile(r"^(\d{4})\.(\d{2})\.(\d+)$")
#: A box patch is the stable cut plus a suffix: `2026.12.49.1`, then `.2` (GRPH-2623).
#: The suffix starts at 1. `.0` is not a patch and is not the base cut either.
BOX_RE = re.compile(r"^(\d{4})\.(\d{2})\.(\d+)(?:\.(\d+))?$")
PLACEHOLDERS = frozenset({"", "unknown", "0.1.0"})
VERSION_PY = pathlib.Path("backend/app/version.py")
PYPROJECT = pathlib.Path("backend/pyproject.toml")
#: Mirrors `PYPROJECT`'s version. Not an identity file — a derived one, but derived by `uv`
#: and checked in, so a stamp that skips it leaves `uv lock --check` red on main (GRPH-1933).
UV_LOCK = pathlib.Path("backend/uv.lock")
PACKAGE_JSON = pathlib.Path("web/package.json")
#: What `stamp()` writes. Touching only these is not a re-stamp: a dependency
#: bump lands in the same files. `_is_version_restamp` also requires the bytes
#: to be that stamp of a patch version. Main's next cut stamps a different
#: version, so a pure re-stamp on `stable` is never in the cut, and a reset
#: may drop it. A matching `commit_message` is not that evidence.
STAMP_PATHS = (VERSION_PY, PYPROJECT, UV_LOCK, PACKAGE_JSON)
FLEET_PYPROJECT = pathlib.Path("fleet/pyproject.toml")
PACK_SCRIPT = pathlib.Path(__file__).resolve().parent / "graphban_pack.py"
#: The release rules, read at the commit being cut (GRPH-1114). See `release_rules`.
RULES_FILE = pathlib.Path("scripts/release_rules.json")
RULE_SCANS_CLEAN = "release.requires_scans_clean"
#: GRPH-2519: refuse while a merged PR in the range belongs to an item the ledger marks
#: partial or not done.
RULE_ITEMS_DONE = "release.requires_items_done"
#: GRPH-2519: refuse a tag that already exists on the remote.
RULE_TAG_FREE = "release.requires_tag_free"
#: Every named rule and its default. Absent from the file means the default, nothing else.
#: GRPH-2519: one session cuts at a time — publish takes a lock on the remote and refuses
#: while another holder's lock is live, naming that holder (fleet 0.18.72 was tagged by one
#: session while another was cutting it).
RULE_LOCK = "release.requires_lock"
RULE_DEFAULTS = {RULE_SCANS_CLEAN: False, RULE_ITEMS_DONE: True, RULE_TAG_FREE: True,
                 RULE_LOCK: True}
#: How long a cut sits on Beta before a person may promote it (GRPH-2627). A patch uses the
#: shorter one. Hours, not a bool: absent from the file means the default, and a non-integer
#: or a bool is unreadable — the same as a bool rule that is not true or false.
RULE_BETA_SOAK = "release.beta_soak_hours"
RULE_PATCH_SOAK = "release.patch_soak_hours"
RULE_HOUR_DEFAULTS = {RULE_BETA_SOAK: 24, RULE_PATCH_SOAK: 2}
_RULE_KEYS = frozenset(RULE_DEFAULTS) | frozenset(RULE_HOUR_DEFAULTS)
#: The lock is a ref on origin pointing at an empty-tree commit whose message names the
#: holder and expiry. Pushing it with --force-with-lease is the compare-and-swap: two
#: sessions racing for an absent lock cannot both win.
LOCK_REF = "refs/graphban/release-lock"
LOCK_TTL_SECONDS = 30 * 60
_VERSION_PY_RE = re.compile(r'^__version__\s*=\s*"([^"]+)"', re.M)
_PYPROJECT_VER_RE = re.compile(r'^version\s*=\s*"([^"]+)"', re.M)
_PACKAGE_VER_RE = re.compile(r'"version"\s*:\s*"([^"]+)"')
#: The project's own scalar in `uv.lock`, captured in group 1 like the three above. Every
#: package in the lock has a `version = "…"` line, so the block naming it has to be part of
#: the match — a bare version regex would rewrite whichever package sorts first. The
#: lookbehind keeps the match to the scalar itself, so the replacement is just the version.
_LOCK_VER_RE = re.compile(r'(?<=\[\[package\]\]\nname = "graphban-api"\nversion = ")([^"]+)')
_V_PREFIX = re.compile(r"^v", re.I)


def asset_name(version: str) -> str:
    return f"graphban-{version}.tar.gz"


def parse_calver(raw: str) -> tuple[int, int, int] | None:
    m = CALVER_RE.fullmatch((raw or "").strip())
    if not m:
        return None
    year, month, n = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if month < 1 or month > 12 or n < 1:
        return None
    return year, month, n


def format_calver(year: int, month: int, n: int) -> str:
    return f"{year}.{month:02d}.{n}"


def parse_box_version(raw: str) -> tuple[int, int, int, int] | None:
    """`(year, month, n, patch)` for `YYYY.MM.N` or `YYYY.MM.N.P`.

    A cut from main has patch 0. A patch cut from `stable` has patch >= 1.
    """
    m = BOX_RE.fullmatch((raw or "").strip())
    if not m:
        return None
    year, month, n = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if month < 1 or month > 12 or n < 1:
        return None
    if m.group(4) is None:
        return year, month, n, 0
    patch = int(m.group(4))
    if patch < 1:
        return None
    return year, month, n, patch


def format_box_version(year: int, month: int, n: int, patch: int = 0) -> str:
    base = format_calver(year, month, n)
    return f"{base}.{patch}" if patch else base


def normalize_tag(raw: str) -> str:
    return _V_PREFIX.sub("", (raw or "").strip())


def read_stamped(repo: pathlib.Path) -> str:
    path = repo / VERSION_PY
    if not path.is_file():
        return ""
    m = _VERSION_PY_RE.search(path.read_text(encoding="utf-8"))
    return m.group(1).strip() if m else ""


def read_stamped_at(repo: pathlib.Path, ref: str, *, git_run=None) -> str:
    """Version.py at `ref`, not cwd — packing cwd is the deploy.sh incident."""
    run = git_run or git
    proc = run(repo, "show", f"{ref}:{VERSION_PY.as_posix()}", check=False)
    if proc.returncode != 0:
        return ""
    m = _VERSION_PY_RE.search(proc.stdout or "")
    return m.group(1).strip() if m else ""


def git(repo: pathlib.Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed: {(proc.stderr or proc.stdout).strip()}"
        )
    return proc


def existing_tags(repo: pathlib.Path, *, git_run=None,
                  include_patches: bool = False) -> set[str]:
    """CalVer tags in this clone and on origin.

    Patch tags (`YYYY.MM.N.P`) stay out unless `include_patches`: `next` numbers
    the main line, and a patch suffix is not the next N of the month.
    """
    run = git_run or git
    proc = run(repo, "tag", "--list", "20*", check=False)
    tags = {normalize_tag(t) for t in (proc.stdout or "").splitlines() if t.strip()}
    remote = run(repo, "ls-remote", "--tags", "origin", "20*", check=False)
    for line in (remote.stdout or "").splitlines():
        #  <sha>\trefs/tags/2026.09.4  or  refs/tags/2026.09.4^{}
        if "refs/tags/" not in line:
            continue
        name = line.split("refs/tags/", 1)[1].strip()
        if name.endswith("^{}"):
            name = name[:-3]
        tags.add(normalize_tag(name))
    keep = parse_box_version if include_patches else parse_calver
    return {t for t in tags if keep(t)}


def next_calver(current: str, today: dt.date, tags: set[str]) -> str:
    """The next main-line `YYYY.MM.N`. A patch suffix on `current` is not N."""
    box = parse_box_version(current)
    if box is None or current in PLACEHOLDERS:
        candidate = format_calver(today.year, today.month, 1)
    else:
        year, month, n, _patch = box
        if (today.year, today.month) > (year, month):
            candidate = format_calver(today.year, today.month, 1)
        else:
            candidate = format_calver(year, month, n + 1)
    while candidate in tags:
        y, m, n = parse_calver(candidate)  # type: ignore[misc]
        candidate = format_calver(y, m, n + 1)
    return candidate


def ordinal(n: int) -> str:
    if 10 <= (n % 100) <= 20:
        suf = "th"
    else:
        suf = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


def fleet_version(repo: pathlib.Path) -> str:
    """What `fleet/pyproject.toml` actually says, read rather than remembered.

    This was the literal `0.1.0` in the message below, and it stopped being true the day fleet
    was cut to 0.2.0 — a generated line asserting a version nobody had looked at. The same
    defect the adapter support matrix has a test for, in a place with no test at all, so it
    would have gone out on every stamp from now on saying something false and plausible.
    """
    try:
        text = (repo / FLEET_PYPROJECT).read_text(encoding="utf-8")
    except OSError:
        return ""
    found = _PYPROJECT_VER_RE.search(text)
    return found.group(1) if found else ""


def commit_message(version: str, previous: str, fleet: str = "") -> str:
    box = parse_box_version(version)
    prev = previous if previous and previous not in PLACEHOLDERS else "the previous cut"
    # Named when it can be read, and simply omitted when it cannot. A message that guessed
    # would be the thing this function stopped doing.
    fleet_note = (f" Fleet stays {fleet}." if fleet
                  else " Fleet is versioned separately and is untouched by this stamp.")
    if box and box[3] >= 1:
        base = format_box_version(box[0], box[1], box[2])
        return (
            f"Stamp patch {version}\n\n"
            f"Patch {box[3]} of {base}, cut from stable, so a box still on {prev} "
            f"can Install from Settings. git_sha remains identity.{fleet_note}\n"
        )
    parsed = parse_calver(version)
    n = parsed[2] if parsed else 1
    return (
        f"Stamp product version {version}\n\n"
        f"{ordinal(n).capitalize()} CalVer cut of the month so a box still on {prev} "
        f"can Install from Settings. git_sha remains identity.{fleet_note}\n"
    )


def _fail(msg: str) -> int:
    print(f"release: {msg}", file=sys.stderr)
    return 1


def _replace_one(path: pathlib.Path, pattern: re.Pattern[str], repl: str, *, label: str) -> str:
    text = path.read_text(encoding="utf-8")
    new, count = pattern.subn(repl, text, count=1)
    if count != 1:
        raise ValueError(f"{path} had {count} {label} replacements, want 1")
    path.write_text(new, encoding="utf-8")
    return new


def _stamp_edits(version: str) -> tuple[tuple[pathlib.Path, re.Pattern[str], str, str], ...]:
    """The one substitution `stamp()` writes into each version file.

    The restamp check replays these on `commit^` and requires the commit's
    files. A second copy of the substitutions would let the two disagree.
    """
    edits = (
        (VERSION_PY, _VERSION_PY_RE, f'__version__ = "{version}"', "__version__"),
        (PYPROJECT, _PYPROJECT_VER_RE, f'version = "{version}"', "pyproject version"),
        (UV_LOCK, _LOCK_VER_RE, version, "uv.lock graphban-api version"),
        (PACKAGE_JSON, _PACKAGE_VER_RE, f'"version": "{version}"', "package.json version"),
    )
    if [path for path, _pattern, _repl, _label in edits] != list(STAMP_PATHS):
        raise ValueError("stamp edits and STAMP_PATHS disagree")
    return edits


def _text_after_stamp(rel: pathlib.Path, text: str, version: str) -> str | None:
    """`text` after the substitution `stamp()` would write into `rel`.

    `None` means that substitution does not apply once, which is what `stamp()`
    refuses. Any other edit in the file stays, so the result is not the commit
    when the commit changed more than the version scalar.
    """
    for path, pattern, repl, _label in _stamp_edits(version):
        if path != rel:
            continue
        new, count = pattern.subn(repl, text, count=1)
        if count != 1:
            return None
        return new
    return None


def stamp(repo: pathlib.Path, version: str) -> list[pathlib.Path]:
    """Write the version files. Does not commit, push, tag, or touch fleet.

    `backend/uv.lock` is written alongside `backend/pyproject.toml` because it carries a
    copy of the same scalar: stamp one and not the other and `uv lock --check` is red on
    main until someone re-locks by hand (GRPH-1933).
    """
    if version in PLACEHOLDERS:
        raise ValueError(f"refusing placeholder {version!r}")
    parsed = parse_box_version(version)
    if parsed is None:
        raise ValueError(
            f"not CalVer YYYY.MM.N or YYYY.MM.N.P: {version!r} (no v prefix)")
    current = read_stamped(repo)
    cur_parsed = parse_box_version(current)
    if cur_parsed is not None and parsed <= cur_parsed:
        raise ValueError(f"{version} is not after the stamped {current}")
    fleet_before = (repo / FLEET_PYPROJECT).read_text(encoding="utf-8") \
        if (repo / FLEET_PYPROJECT).is_file() else None
    if not (repo / UV_LOCK).is_file():
        raise ValueError(f"{UV_LOCK} is missing — the stamp cannot keep its version scalar in step")

    edits = _stamp_edits(version)
    for rel, pattern, repl, label in edits:
        _replace_one(repo / rel, pattern, repl, label=label)

    if fleet_before is not None:
        fleet_after = (repo / FLEET_PYPROJECT).read_text(encoding="utf-8")
        if fleet_after != fleet_before:
            raise ValueError("stamp changed fleet — fleet stays 0.1.0")
    written = list(STAMP_PATHS)
    for rel, pattern, _repl, _label in edits:
        got = pattern.search((repo / rel).read_text(encoding="utf-8"))
        if not got or got.group(1) != version:
            raise ValueError(f"{rel} did not stamp {version}")
    return written


_MERGE_PR = re.compile(r"^Merge pull request #(\d+)\b")
# GRPH-891. A squash landing keeps the PR title as the subject and appends `(#NNN)`:
# `GRPH-886: until seeds the glob after review … (#801)`. Both shapes are in this history
# — true merges up to 2026-09-10, squashes after — so the parser reads both.
_SQUASH_PR = re.compile(r"^(?P<title>.+?)\s*\(#(?P<pr>\d+)\)$")
_FIELD_SEP = "\x1f"
_RECORD_SEP = "\x1e"


def previous_tag(version: str, tags: set[str]) -> str | None:
    """Highest box tag strictly before `version`. None is first cut, not empty.

    A patch `YYYY.MM.N.P` sorts after its base and before the next main N, so
    the notes for `2026.12.49.1` start at `2026.12.49`, not at the first cut.
    """
    parsed = parse_box_version(version)
    if parsed is None:
        return None
    earlier = []
    for t in tags:
        p = parse_box_version(t)
        if p is not None and p < parsed:
            earlier.append((p, t))
    if not earlier:
        return None
    earlier.sort()
    return earlier[-1][1]


def _is_stamp_merge(subject: str, title: str) -> bool:
    """The stamp PR is this cut, not a change in it."""
    s, t = subject.lower(), title.lower()
    return (
        t.startswith("stamp:")
        or t.startswith("stamp product version")
        or "chore/stamp-" in s
    )


def parse_change_note(subject: str, body: str) -> tuple[str, str] | None:
    """(pr_number, title) from one first-parent commit. None = omit (the stamp).

    Three shapes land on `main` here and all three are read (GRPH-891):

    - a true merge, `Merge pull request #576 from asc-me/feat/x` — the title is the
      merge body's first line, because the subject is GitHub boilerplate;
    - a squash, `feat: the thing (#801)` — the title IS the subject, minus the trailing
      PR number, and the body is the PR description rather than a title;
    - a direct commit with neither, whose subject is all there is.

    Taking the body's first line unconditionally is what the merge-only version did, and
    on a squash that yields the first line of the PR description. So the shape decides
    where the title comes from, rather than one rule guessing for both.
    """
    subject = (subject or "").strip()
    merge = _MERGE_PR.match(subject)
    if merge:
        title = ""
        for line in (body or "").splitlines():
            line = line.strip()
            if line:
                title = line
                break
        if not title:
            m_from = re.search(r" from \S+/(\S+)\s*$", subject)
            title = m_from.group(1).replace("-", " ") if m_from else subject
        pr = merge.group(1)
    else:
        squash = _SQUASH_PR.match(subject)
        title = squash.group("title").strip() if squash else subject
        pr = squash.group("pr") if squash else ""
    if not title or _is_stamp_merge(subject, title):
        return None
    return pr, title


def list_landings(repo: pathlib.Path, previous: str, until: str, *,
                  git_run=None, paths: tuple[str, ...] = ()) -> list[tuple[str, str, str]] | None:
    """`list_changes` with each landing's commit: (sha, pr_number, title), oldest first.

    `paths` are git pathspecs: only landings that changed one of them are listed.
    """
    run = git_run or git
    proc = run(
        repo, "log", "--first-parent", "--reverse",
        f"--format=%H{_FIELD_SEP}%s{_FIELD_SEP}%b{_RECORD_SEP}",
        f"{previous}..{until}", *(("--", *paths) if paths else ()),
        check=False,
    )
    if proc.returncode != 0:
        return None
    out: list[tuple[str, str, str]] = []
    for rec in (proc.stdout or "").split(_RECORD_SEP):
        rec = rec.strip("\n")
        if not rec.strip():
            continue
        sha, _, rest = rec.partition(_FIELD_SEP)
        subject, _, body = rest.partition(_FIELD_SEP)
        note = parse_change_note(subject, body)
        if note is not None:
            out.append((sha.strip(), *note))
    return out


def list_changes(repo: pathlib.Path, previous: str, until: str, *,
                 git_run=None) -> list[tuple[str, str]] | None:
    """First-parent commits in `previous..until`, oldest first.

    NOT `--merges`. This repository landed work as merge commits until 2026-09-10 and has
    squashed since, so filtering to merges reported an empty changelog for six consecutive
    cuts (GRPH-891) — true, useless, and indistinguishable from a quiet release. First-parent
    alone is the honest filter: it is one entry per landing whichever way the landing was made,
    and it still excludes the commits inside a merged branch.

    None means the log could not run (missing tag, etc.) — not an empty cut.
    """
    landings = list_landings(repo, previous, until, git_run=git_run)
    if landings is None:
        return None
    return [(pr, title) for _sha, pr, title in landings]


#: The packages whose own version line makes a landing a release of that package (GRPH-1359).
PACKAGE_PYPROJECTS = {"fleet": FLEET_PYPROJECT, "cli": pathlib.Path("cli/pyproject.toml")}
_ADDED_VERSION_RE = re.compile(r'^\+version\s*=\s*"([^"]+)"', re.M)
#: An item id in a change title. `-P` ids are PRDs, which have no kind, so digits only.
_ITEM_ID_RE = re.compile(r"\b(GRPH-\d+)\b")


def package_releases(repo: pathlib.Path, sha: str, *, git_run=None) -> list[tuple[str, str]]:
    """[(package, new_version)] this commit cut, read from its diff against its first parent.

    The version comes from the `+version = "…"` line, never the title: a PR titled "Bump fleet
    to 0.18.12" that set 0.18.13 shipped 0.18.13. A diff that touches the file but not that
    line (a dependency bump) is not a release.
    """
    run = git_run or git
    out: list[tuple[str, str]] = []
    for name, path in PACKAGE_PYPROJECTS.items():
        proc = run(repo, "diff", "-U0", f"{sha}^1", sha, "--", path.as_posix(), check=False)
        if proc.returncode != 0:
            continue
        m = _ADDED_VERSION_RE.search(proc.stdout or "")
        if m:
            out.append((name, m.group(1)))
    return out


def item_ids(title: str) -> list[str]:
    return list(dict.fromkeys(_ITEM_ID_RE.findall(title or "")))


class KindsUnreadable(Exception):
    """The server's item kinds could not be read; the message says why."""


def _graphban_home() -> pathlib.Path:
    return pathlib.Path(os.environ.get("GRAPHBAN_HOME") or (pathlib.Path.home() / ".graphban"))


def _read_json(path: pathlib.Path) -> dict:
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return blob if isinstance(blob, dict) else {}


def _gban_project() -> str:
    """The project gban works in: `GRAPHBAN_PROJECT`, then `project` in `gban.json`."""
    env = (os.environ.get("GRAPHBAN_PROJECT") or "").strip()
    return env or str(_read_json(_graphban_home() / "gban.json").get("project") or "").strip()


def _stored_project_key(project: str) -> str:
    """The agent key `gban setup` stored for `project` in `supervisor.json`, or empty.

    Never `session.json`: that is the login's refresh token, a different credential
    (cli/src/gban/config.py). Only a minted `gb_sk_…` key counts, as in gban.
    """
    if not project:
        return ""
    keys = _read_json(_graphban_home() / "supervisor.json").get("keys")
    key = str((keys if isinstance(keys, dict) else {}).get(project) or "").strip()
    return key if key.startswith("gb_sk_") else ""


def no_key_reason() -> str:
    """Why no key was found, naming every source tried."""
    project = _gban_project()
    where = _graphban_home() / "supervisor.json"
    stored = (f"no key for project {project!r} in {where} (`gban setup`)" if project else
              f"no project named by GRAPHBAN_PROJECT or {_graphban_home() / 'gban.json'}, "
              f"so no key in {where} to use (`gban setup`)")
    return f"no API key to read items with: GRAPHBAN_API_KEY is not set, and {stored}"


class KeyRefused(KindsUnreadable):
    """The agent key was refused (HTTP 401). The message says the key was refused.

    A subclass so a caller that only knows the ledger was unreadable still catches it, and
    the items-done rule can say this is not an unread ledger. The key is `GRAPHBAN_API_KEY`
    or the project key `gban setup` stored; a refusal of either is this, not a missing key.
    """


def server_config() -> tuple[str, str]:
    """(url, key) as gban resolves them: environment first, then `~/.graphban/`.

    URL: `GRAPHBAN_URL`, then `url` in `gban.json`. Key: `GRAPHBAN_API_KEY`, then the
    project key `gban setup` stored in `supervisor.json` for the project gban works in.
    """
    url = (os.environ.get("GRAPHBAN_URL") or "").strip()
    if not url:
        url = str(_read_json(_graphban_home() / "gban.json").get("url") or "")
    key = (os.environ.get("GRAPHBAN_API_KEY") or "").strip() or _stored_project_key(_gban_project())
    return url.strip().rstrip("/"), key


def _require_server(config) -> None:
    """Raise KindsUnreadable when url or key is missing. The messages are the rule's."""
    url, key = config()
    if not (url or "").strip():
        raise KindsUnreadable("no Graphban URL (set GRAPHBAN_URL or `gban login`)")
    if not (key or "").strip():
        raise KindsUnreadable(no_key_reason())


#: One `search_items` ask. The handler caps the service query at 10_000 and shapes every
#: matched row before it slices, so a limit below the project size still pays for the whole
#: project and then throws the rest away. 10_000 is that cap: one round trip is the whole
#: answer the handler will give (GRPH-2604).
_LEDGER_LIMIT = 10_000
#: The first timeout is retried. A read that times out again still refuses the release.
_READ_ATTEMPTS = 2
#: `fields=full` shapes every item before the page. Measured at ~22s for this project, and
#: the lean status read passed 10s on a busy server (GRPH-3690). Both wait at least this.
_FULL_READ_TIMEOUT = 60.0


def _call_timed_out(exc: BaseException) -> bool:
    """True when `exc` is a read that ran out of time, including the wrapper around it."""
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, TimeoutError):
            return True
        reason = getattr(seen, "reason", None)
        if reason is not seen and isinstance(reason, TimeoutError):
            return True
        seen = seen.__cause__
    return False


def _search_pages(*, config, timeout: float, need: tuple[str, ...],
                  tags: tuple[str, ...] | None = None,
                  fields: str | None = None) -> list[dict]:
    """Every row of one `search_items` question, following `has_more`.

    A page that names `fields` and leaves out something in `need` raises before any row is
    kept. A lean status row has no tags, and "not partial" would be the reassuring reading
    of a payload that did not report the mark — so the partial mark is its own query
    (`tags`), not a missing key on this page. A timeout is retried once.
    """
    _require_server(config)
    found: list[dict] = []
    offset = 0
    seen_pages: set[tuple[str, ...]] = set()
    while True:
        arguments: dict = {"query": "", "limit": _LEDGER_LIMIT, "offset": offset}
        if tags:
            arguments["tags"] = list(tags)
        if fields:
            arguments["fields"] = fields
        page = _mcp_call("search_items", arguments, config=config, timeout=timeout,
                         attempts=_READ_ATTEMPTS)
        if not isinstance(page, dict) or not isinstance(page.get("results"), list):
            raise KindsUnreadable("search_items did not answer with a page")
        reported = page.get("fields")
        omitted = [name for name in need
                   if isinstance(reported, list) and name not in reported]
        if omitted:
            raise KindsUnreadable(
                "search_items did not report " + ", ".join(omitted)
                + ", so a missing mark would read as absent")
        rows = [row for row in page["results"] if isinstance(row, dict)]
        found.extend(rows)
        page_ids = tuple(str(row.get("id") or "") for row in rows)
        if not page.get("has_more") or not rows or page_ids in seen_pages:
            break
        seen_pages.add(page_ids)
        offset += len(rows)
    return found


def _stopped_at_cap(rows: list[dict]) -> bool:
    """True when the handler's own cap may have hidden later rows.

    `has_more` is computed after that cap, so a full page and `has_more: false` is not
    "this is everyone". A missing id on that page is not known to be absent.
    """
    return len(rows) >= _LEDGER_LIMIT


def server_kinds(ids: list[str], *, config=server_config, timeout: float = 10) -> dict[str, str]:
    """{item_id: kind} from one MCP `search_items` (`fields=full`). Raises KindsUnreadable.

    Kind is not on the lean row. `fields=full` is one call with `_LEDGER_LIMIT` and a
    timeout of at least `_FULL_READ_TIMEOUT`: the handler shapes every item before it
    slices, which took about 22s, so a page of 100 under the 10s timeout never answers
    (GRPH-2604). Posted to `/api/mcp` with `X-API-Key`. `GET /api/items/{id}` accepts only
    a user JWT (GRPH-2603). An item the pages do not contain is recorded as no kind: the
    ledger answered. A page that names `fields` and leaves kind out raises — empty is not
    "no kind". HTTP 401 raises KeyRefused.
    """
    wanted = list(dict.fromkeys(ids))
    if not wanted:
        return {}
    rows = _search_pages(config=config, timeout=max(float(timeout), _FULL_READ_TIMEOUT),
                         fields="full", need=("id", "kind"))
    by_id = {str(row.get("id") or ""): row for row in rows}
    if _stopped_at_cap(rows) and any(item not in by_id for item in wanted):
        raise KindsUnreadable(
            f"search_items stopped at {_LEDGER_LIMIT} rows, so a missing id is not "
            "known to be absent")
    return {item: str(by_id[item].get("kind") or "") if item in by_id else ""
            for item in wanted}


def server_tasks(ids: list[str], *, config=server_config, timeout: float = 10
                 ) -> tuple[dict[str, dict], set[str]]:
    """({item_id: {kind, prd_id, area, security}}, prds_with_unfinished_tasks).

    One `fields=full` read, as `server_kinds` makes (same timeout and cap rules). An id the
    ledger does not contain gets an empty record: the ledger answered, the task is unknown.
    `prds_with_unfinished_tasks` is every PRD that still has a task not `done`, so a PRD
    absent from it is one this release completes. Raises KindsUnreadable.
    """
    wanted = list(dict.fromkeys(ids))
    if not wanted:
        return {}, set()
    rows = _search_pages(config=config, timeout=max(float(timeout), _FULL_READ_TIMEOUT),
                         fields="full", need=("id", "kind"))
    by_id = {str(row.get("id") or ""): row for row in rows}
    if _stopped_at_cap(rows) and any(item not in by_id for item in wanted):
        raise KindsUnreadable(
            f"search_items stopped at {_LEDGER_LIMIT} rows, so a missing id is not "
            "known to be absent")
    unfinished = {str(r.get("prd_id") or "") for r in rows
                  if r.get("prd_id") and str(r.get("status") or "") != "done"}
    facts: dict[str, dict] = {}
    for item in wanted:
        row = by_id.get(item)
        facts[item] = {} if row is None else {
            "kind": str(row.get("kind") or ""),
            "prd_id": str(row.get("prd_id") or ""),
            "area": str(row.get("area") or ""),
            "security": str(row.get("severity") or "") == "security",
        }
    return facts, unfinished


def server_prd_titles(prd_ids: list[str], *, config=server_config, timeout: float = 30
                      ) -> dict[str, str]:
    """{prd_id: title} from `get_prd`. A PRD the server does not know is left out."""
    out: dict[str, str] = {}
    for prd in dict.fromkeys(prd_ids):
        got = _mcp_call("get_prd", {"prd_id": prd}, config=config, timeout=timeout,
                        missing="absent")
        if isinstance(got, dict) and got.get("title"):
            out[prd] = str(got["title"])
    return out


def server_item_states(ids: list[str], *, config=server_config,
                       timeout: float = 10) -> dict[str, tuple[str, bool]]:
    """{item_id: (status, partial)} from two lean MCP `search_items` calls.

    Same credential as `server_kinds` (`GRAPHBAN_API_KEY`, else the project key `gban setup`
    stored) on `POST /api/mcp`, not `GET /api/items/{id}` (GRPH-2603) and not
    `get_item_details` per item (GRPH-2604). Status is the lean page (id, title, status),
    which the live server answers in under a second. `fields=full` is not this read: it
    builds the full dict for every project item before slicing, about 22s a page, over the
    10s timeout. `partial` is a second lean call, `tags=["partial"]`. An id in that result
    carries the tag. A lean status row has no tags, and that absence is not "not partial".
    Both calls wait at least `_FULL_READ_TIMEOUT`: on a busy server the lean page of the
    whole project took longer than 10s (GRPH-3690).
    A row that does carry a `partial` tag or a `partial` boolean counts too. An item the
    status pages do not contain is absent from the result; the caller decides what that
    means. HTTP 401 raises KeyRefused. A timeout is retried once.
    """
    wanted = list(dict.fromkeys(ids))
    if not wanted:
        return {}
    timeout = max(float(timeout), _FULL_READ_TIMEOUT)
    status_rows = _search_pages(config=config, timeout=timeout, need=("id", "status"))
    partial_rows = _search_pages(config=config, timeout=timeout, tags=("partial",),
                                 need=("id",))
    if _stopped_at_cap(partial_rows):
        raise KindsUnreadable(
            f"search_items tags=partial stopped at {_LEDGER_LIMIT} rows, so a missing "
            "mark would read as not partial")
    by_id: dict[str, dict] = {}
    for row in status_rows:
        item = str(row.get("id") or "")
        if item:
            by_id[item] = row
    partial_ids = {str(row.get("id") or "") for row in partial_rows}
    for item, row in by_id.items():
        tags = [str(tag).lower() for tag in (row.get("tags") or [])]
        if bool(row.get("partial")) or "partial" in tags:
            partial_ids.add(item)
    if _stopped_at_cap(status_rows) and any(item not in by_id for item in wanted):
        raise KindsUnreadable(
            f"search_items stopped at {_LEDGER_LIMIT} rows, so a missing id is not "
            "known to be absent")
    return {item: (str(by_id[item].get("status") or ""), item in partial_ids)
            for item in wanted if item in by_id}


def unfinished_items(repo: pathlib.Path, version: str, sha: str, *, git_run=None,
                     items=server_item_states) -> list[str]:
    """Refusal lines for items in the release range that are partial or not done.

    Raises KindsUnreadable when the ledger cannot be read: unknown is not done. An item the
    ledger answers it does not have is refused too — a release cannot vouch for it.
    """
    run = git_run or git
    prev = previous_tag(version, existing_tags(repo, git_run=run))
    if prev is None:
        return []
    landings = list_landings(repo, prev, sha, git_run=run)
    if landings is None:
        raise KindsUnreadable(f"could not list changes {prev}..{sha[:12]}")
    ids = list(dict.fromkeys(i for _, _, title in landings for i in item_ids(title)))
    states = items(ids) if ids else {}
    bad = []
    for item in ids:
        if item not in states:
            bad.append(f"{item} is not in the ledger")
            continue
        status, partial = states[item]
        if partial:
            bad.append(f"{item} is marked partial")
        elif status != "done":
            bad.append(f"{item} is {status or 'not done'}, not done")
    return bad


def remote_tag_commit(repo: pathlib.Path, version: str, *, git_run=None) -> str:
    """The commit `refs/tags/<version>` on origin points at (peeled), or "" when absent."""
    run = git_run or git
    proc = run(repo, "ls-remote", "--tags", "origin", f"refs/tags/{version}",
               f"refs/tags/{version}^{{}}", check=False)
    plain = peeled = ""
    for line in (proc.stdout or "").splitlines():
        sha, _, name = line.partition("\t")
        if name.strip().endswith("^{}"):
            peeled = sha.strip()
        else:
            plain = sha.strip()
    return peeled or plain


def default_holder() -> str:
    """`GRAPHBAN_RELEASE_HOLDER`, else user@host:pid — one session, not one machine."""
    env = (os.environ.get("GRAPHBAN_RELEASE_HOLDER") or "").strip()
    if env:
        return env
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 — no login name is not a reason to refuse
        user = "unknown"
    return f"{user}@{socket.gethostname()}:{os.getpid()}"


def read_lock(repo: pathlib.Path, *, git_run=None) -> tuple[str, str, float] | None:
    """(sha, holder, expires_epoch) of the lock on origin, or None when there is none.

    Raises RuntimeError when origin cannot be read: an unread lock is not a free one.
    """
    run = git_run or git
    listed = run(repo, "ls-remote", "origin", LOCK_REF, check=False)
    if listed.returncode != 0:
        raise RuntimeError(f"could not read {LOCK_REF} on origin: "
                           f"{(listed.stderr or listed.stdout).strip()}")
    sha = ""
    for line in (listed.stdout or "").splitlines():
        if line.rstrip().endswith(LOCK_REF):
            sha = line.split()[0]
    if not sha:
        return None
    fetched = run(repo, "fetch", "-q", "origin", f"+{LOCK_REF}:{LOCK_REF}", check=False)
    body = run(repo, "log", "-1", "--format=%B", sha, check=False)
    if fetched.returncode != 0 or body.returncode != 0:
        raise RuntimeError(f"could not read the lock commit {sha[:12]} at {LOCK_REF}")
    holder, expires = "", 0.0
    for line in (body.stdout or "").splitlines():
        key, _, val = line.partition(":")
        if key.strip() == "holder":
            holder = val.strip()
        elif key.strip() == "expires":
            try:
                expires = float(val.strip())
            except ValueError:
                expires = 0.0
    return sha, holder or "(unnamed holder)", expires


def acquire_lock(repo: pathlib.Path, version: str, holder: str, *, git_run=None,
                 now=time.time, ttl: float = LOCK_TTL_SECONDS) -> tuple[str | None, str]:
    """(lock_sha, message). lock_sha None is a refusal; the message names the holder."""
    run = git_run or git
    current = read_lock(repo, git_run=run)
    expect = ""
    if current is not None:
        sha, other, expires = current
        if other != holder and expires > now():
            when = dt.datetime.fromtimestamp(expires, dt.timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%SZ")
            return None, (f"{other} holds the release lock until {when} — wait for it to "
                          f"finish, or ask {other}; a lock left by a dead session can be "
                          f"cleared with `git push origin :{LOCK_REF}`")
        expect = sha
    empty_tree = run(repo, "hash-object", "-t", "tree", "-w", "/dev/null").stdout.strip()
    msg = (f"graphban release lock\n\nholder: {holder}\nversion: {version}\n"
           f"expires: {now() + ttl:.0f}\n")
    made = run(repo, "-c", "user.name=graphban-release", "-c",
               "user.email=release@graphban.invalid", "commit-tree", empty_tree, "-m", msg)
    mine = made.stdout.strip()
    pushed = run(repo, "push", "-q", f"--force-with-lease={LOCK_REF}:{expect}", "origin",
                 f"{mine}:{LOCK_REF}", check=False)
    if pushed.returncode != 0:
        again = read_lock(repo, git_run=run)
        other = again[1] if again else "another session"
        return None, (f"{other} took the release lock first — wait for it to finish, "
                      f"or ask {other}")
    return mine, f"release lock taken by {holder}"


def release_lock(repo: pathlib.Path, mine: str, *, git_run=None) -> None:
    """Drop the lock if it is still ours. A failure is reported, never raised."""
    run = git_run or git
    proc = run(repo, "push", "-q", f"--force-with-lease={LOCK_REF}:{mine}", "origin",
               f":{LOCK_REF}", check=False)
    if proc.returncode != 0:
        print(f"release: could not drop {LOCK_REF} — it expires on its own, or clear it "
              f"with `git push origin :{LOCK_REF}`", file=sys.stderr)


def tag_changes(repo: pathlib.Path, landings: list[tuple[str, str, str]], *,
                git_run=None) -> list[tuple[str, str, str]]:
    """[(pr, title, tag)]. tag is the package releases a landing cut, "" for none."""
    out: list[tuple[str, str, str]] = []
    for sha, pr, title in landings:
        marks = [f"{name} {ver}" for name, ver in package_releases(repo, sha, git_run=git_run)]
        out.append((pr, title, "] [".join(marks)))
    return out


@dataclasses.dataclass
class TaskFacts:
    """What the server says about the tasks a release carries, read once.

    `tasks` is {item_id: {kind, prd_id, area, security}} (an empty record = unknown task),
    `prd_titles` is {prd_id: title}, `unfinished` the PRDs with a task not yet done.
    """
    tasks: dict[str, dict]
    prd_titles: dict[str, str]
    unfinished: set[str]


def read_task_facts(changes: list[tuple[str, str, str]], *, tasks=server_tasks,
                    prds=server_prd_titles) -> TaskFacts:
    """Read the tasks named in `changes`. Raises KindsUnreadable."""
    wanted = list(dict.fromkeys(i for _p, t, _g in changes for i in item_ids(t)))
    known, unfinished = tasks(wanted) if wanted else ({}, set())
    prd_ids = sorted({str(f.get("prd_id")) for f in known.values() if f.get("prd_id")})
    return TaskFacts(known, prds(prd_ids) if prd_ids else {}, set(unfinished))


def _line(change: tuple, *extra: str) -> str:
    pr, title = change[0], change[1]
    tag = change[2] if len(change) > 2 else ""
    marks = ([f"[{tag}]"] if tag else []) + [f"[{x}]" for x in extra if x]
    head = " ".join(x for x in (f"#{pr}" if pr else "", *marks) if x)
    return f"- {head} {title}" if head else f"- {title}"


def prd_heading(prd: str, title: str, completes: bool) -> str:
    verb = "completes this PRD's tasks" if completes else "adds to this PRD's tasks"
    return f"**PRD {prd}: {title}** ({verb})"


def highlights_section(changes, facts: TaskFacts | None = None) -> str:
    """The `**Highlights**` block: package releases, then PRDs. "" when there are none.

    `* ` bullets, not `- `: the panel counts a release's changes by its `- ` lines, and a box
    still running the previous panel would count each highlight a second time. A PRD is named
    once however many of its pull requests are in the cut.
    """
    releases: list[str] = []
    for change in changes or []:
        if len(change) < 3 or not change[2]:
            continue
        pr, title, tag = change[0], change[1], change[2]
        ref = f"#{pr}" if pr else title
        for mark in tag.split("] ["):
            name, _, ver = mark.partition(" ")
            releases.append(f"* {name} {ver} released ({ref})")
    prds: list[str] = []
    if facts is not None:
        for prd in _prd_order(changes, facts):
            verb = ("completes this PRD's tasks" if prd not in facts.unfinished
                    else "adds to this PRD's tasks")
            prds.append(f"* PRD {prd}: {facts.prd_titles.get(prd, prd)} ({verb})")
    if not releases and not prds:
        return ""
    return "\n".join(["**Highlights**", *releases, *prds]) + "\n"


def _prd_order(changes, facts: TaskFacts) -> list[str]:
    seen: list[str] = []
    for change in changes or []:
        for item in item_ids(change[1]):
            prd = (facts.tasks.get(item) or {}).get("prd_id") or ""
            if prd and prd not in seen:
                seen.append(prd)
    return seen


def grouped_lines(changes: list[tuple], facts: TaskFacts, *, list_security: bool) -> list[str]:
    """The Since body grouped by PRD, then Fixes, Performance, Other changes, Security.

    Each task is placed by its own facts, so a pull request with several tasks appears under
    each task's heading. Area never decides the group. A change with no task, or a task the
    server did not know, is in Other changes: nothing is dropped and no tag is guessed.
    """
    prds: dict[str, list[str]] = {}
    fixes: list[str] = []
    perf: list[str] = []
    other: list[str] = []
    sec: list[str] = []

    def put(bucket: list[str], line: str) -> None:
        if line not in bucket:
            bucket.append(line)

    for change in changes:
        ids = item_ids(change[1])
        if not ids:
            put(other, _line(change))
            continue
        for item in ids:
            f = facts.tasks.get(item) or {}
            kind, area = f.get("kind") or "", f.get("area") or ""
            if f.get("security") and list_security:
                put(sec, _line(change, area))
            elif f.get("prd_id"):
                put(prds.setdefault(f["prd_id"], []), _line(change, kind, area))
            elif kind == "fix":
                put(fixes, _line(change, area))
            elif kind == "performance":
                put(perf, _line(change, area))
            else:
                # feature, chore, untyped, or an id the server does not know
                put(other, _line(change))
    out: list[str] = []
    for prd in _prd_order(changes, facts):
        if prd in prds:
            out += [prd_heading(prd, facts.prd_titles.get(prd, prd), prd not in facts.unfinished),
                    *prds[prd]]
    for name, bucket in (("Fixes", fixes), ("Performance", perf),
                         ("Other changes", other), ("Security", sec)):
        if bucket:
            out += [f"**{name}**", *bucket]
    return out


def changes_section(previous: str | None, changes: list[tuple] | None,
                    facts: TaskFacts | None = None, *, list_security: bool = False) -> str:
    """The "Since" list. A change is (pr, title) or (pr, title, tag); a tag follows the PR.

    With `facts` the list is grouped (`grouped_lines`); without, it is the plain list.
    """
    if previous is None:
        return (
            "**Since last release**\n"
            "No previous CalVer tag — this is the first named cut, not an empty changelog.\n"
        )
    if changes is None:
        return (
            f"**Since {previous}**\n"
            f"Could not list first-parent changes since `{previous}`. "
            "The interval is unmeasured, not empty.\n"
        )
    if not changes:
        return (
            f"**Since {previous}**\n"
            f"Nothing landed on first-parent between `{previous}` and this cut.\n"
        )
    lines = [f"**Since {previous}**"]
    if facts is None:
        lines += [_line(c) for c in changes]
    else:
        lines += grouped_lines(changes, facts, list_security=list_security)
    highlights = highlights_section(changes, facts)
    return (highlights + "\n" if highlights else "") + "\n".join(lines) + "\n"


def ask_security(items: list[tuple[str, str]]) -> bool | None:
    """Ask the person publishing whether to list `items` as security fixes.

    None when nobody can be asked (no terminal on both stdin and stderr). The names go to
    that terminal only, never to a log. The prompt is written to stderr: `input(prompt)`
    writes the prompt to stdout, and `notes` is captured with stdout redirected.
    """
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return None
    print("release: this release carries security fixes:", file=sys.stderr)
    for item, title in items:
        print(f"  {item} {title}", file=sys.stderr)
    try:
        print("List them under Security in the public notes? [y/N] ", end="",
              file=sys.stderr, flush=True)
        answer = input()
    except EOFError:
        return None
    return answer.strip().lower() in ("y", "yes")


def notes_for(version: str, sha: str, *, previous: str | None = None,
              changes: list[tuple[str, str]] | None = None,
              facts: TaskFacts | None = None, list_security: bool = False) -> str:
    return (
        f"CalVer cut of Graphban (`YYYY.MM.N`). `/health` reports this as "
        f"`version`; `git_sha` is the exact build (`{sha}`).\n\n"
        f"{changes_section(previous, changes, facts, list_security=list_security)}\n"
        f"**Artifact**\n"
        f"`{asset_name(version)}` is backend + Alembic, prebuilt `web/dist`, "
        f"`GIT_SHA`, no `.env`. GitHub's source zip is not this tree.\n\n"
        f"**Apply**\n"
        f"Compose: Settings → This box → Updates → Install.\n"
        f"Native: unpack and `graphban_host.py upgrade --release ./graphban-{version} "
        f"--sha {sha}`.\n\n"
        f"**Verify**\n"
        f"```\ncurl -s https://<host>/health\n"
        f"# version {version}, git_sha {sha}, db ok\n```\n"
    )


def collect_notes(repo: pathlib.Path, version: str, until: str, sha_short: str, *,
                  git_run=None, tasks=server_tasks, prds=server_prd_titles,
                  security=ask_security,
                  ) -> tuple[str, str | None, list[tuple] | None]:
    """Notes body plus the previous tag / change list used to build it.

    When features could not be classified the reason goes to stderr here, so both `notes` and
    `publish` say it: the notes still publish, but not as if no change were a feature.
    """
    run = git_run or git
    # A patch's earlier suffixes are its history. A main-line cut does not count
    # them: `next` numbers N, and a patch is not the previous main release.
    tags = existing_tags(repo, git_run=run, include_patches=named_patch(version))
    prev = previous_tag(version, tags)
    if prev is None:
        body = notes_for(version, sha_short, previous=None, changes=[])
        return body, None, []
    resolved = run(repo, "rev-parse", "--verify", f"refs/tags/{prev}^{{commit}}",
                   check=False)
    if resolved.returncode != 0:
        fetched = run(repo, "fetch", "origin", f"refs/tags/{prev}:refs/tags/{prev}",
                      check=False)
        if fetched.returncode != 0:
            body = notes_for(version, sha_short, previous=prev, changes=None)
            return body, prev, None
    landings = list_landings(repo, prev, until, git_run=run)
    changes: list[tuple] | None = None
    if landings is not None:
        changes = tag_changes(repo, landings, git_run=run)
        facts: TaskFacts | None = None
        try:
            facts = read_task_facts(changes, tasks=tasks, prds=prds)
        except KindsUnreadable as e:
            print(f"release: could not read the tasks — {e}. The notes are a plain list "
                  "with no PRD groups; fleet/cli releases are still tagged.", file=sys.stderr)
        list_security = False
        if facts is not None:
            marked = [(i, t) for _p, t, _g in changes for i in item_ids(t)
                      if (facts.tasks.get(i) or {}).get("security")]
            marked = list(dict.fromkeys(marked))
            if marked:
                answer = security(marked)
                list_security = bool(answer)
                if answer is None:
                    print("release: security fixes were not listed as security — nobody "
                          "was there to ask. They appear as ordinary changes.",
                          file=sys.stderr)
        body = notes_for(version, sha_short, previous=prev, changes=changes, facts=facts,
                         list_security=list_security)
        return body, prev, changes
    body = notes_for(version, sha_short, previous=prev, changes=changes)
    return body, prev, changes


def pack_release(ref: str, out: pathlib.Path, *, api_only: bool = False) -> int:
    cmd = [sys.executable, str(PACK_SCRIPT), ref, "--out", str(out)]
    if api_only:
        cmd.append("--api-only")
    return subprocess.run(cmd).returncode


def _rule_defaults() -> dict:
    return {**RULE_DEFAULTS, **RULE_HOUR_DEFAULTS}


def release_rules(repo: pathlib.Path, sha: str, *,
                  git_run=None) -> tuple[dict | None, str]:
    """(rules, where) from `RULES_FILE` at `sha`. None means unreadable — refuse, not off.

    Read at the commit being cut, not cwd, for the reason `read_stamped_at` is: the rule a
    release obeys is part of what was reviewed and merged, so turning it off is a PR like any
    other, not a local edit before `publish`. A checked-in file rather than a flag also gives
    the rules view (GRPH-1115) one place to read and change it.

    No file is every rule at its default and says so. A file that does not parse, or names a
    rule this script does not know, or gives a non-boolean to a bool rule, or gives anything
    but a positive whole number of hours to a soak rule, is None: somebody meant to set a
    rule, and guessing "off" or "soaked" would be the quiet reading. A bool is not an hour
    (`True` is an int in Python, and it is still not a number of hours).
    """
    run = git_run or git
    where = f"{RULES_FILE.as_posix()} at {sha[:12]}"
    proc = run(repo, "show", f"{sha}:{RULES_FILE.as_posix()}", check=False)
    if proc.returncode != 0:
        return _rule_defaults(), f"no {where}, defaults"
    try:
        data = json.loads(proc.stdout or "")
    except json.JSONDecodeError as e:
        return None, f"{where} is not JSON ({e})"
    if not isinstance(data, dict):
        return None, f"{where} is not an object"
    unknown = sorted(set(data) - _RULE_KEYS)
    if unknown:
        return None, f"{where} names unknown rule(s): {', '.join(unknown)}"
    bad_bool = sorted(k for k in RULE_DEFAULTS if k in data and not isinstance(data[k], bool))
    if bad_bool:
        return None, f"{where}: {', '.join(bad_bool)} must be true or false"
    bad_hours = sorted(
        k for k in RULE_HOUR_DEFAULTS
        if k in data and (isinstance(data[k], bool) or not isinstance(data[k], int)
                          or data[k] < 1))
    if bad_hours:
        return None, f"{where}: {', '.join(bad_hours)} must be a positive whole number of hours"
    return {**_rule_defaults(), **data}, where


def scan_release_tree(repo: pathlib.Path, sha: str) -> tuple[bool, str]:
    """`scans_clean` for the exact commit publish packs, every component (GRPH-1114).

    Not an attestation lookup: the squash-merged stamp commit is no PR's head, so no PR
    receipt names it. This runs the S3 scanner itself on a detached worktree of `sha` — the
    same tree the packer materializes — so what is scanned is what ships. A fresh worktree has
    no node_modules and no .venv; `pnpm audit` reads only package.json + pnpm-lock.yaml, and
    pip-audit reads uv.lock, so nothing beyond the checked-in tree is needed.
    """
    sys.path.insert(0, str(PACK_SCRIPT.parent))
    import graphban_pack
    import scan_ci

    try:
        tree = graphban_pack.materialize(sha, repo)
    except RuntimeError:
        return False, f"scans_clean never-run at {sha[:12]}: could not check out {sha}"
    try:
        verdict = scan_ci.evaluate_tree(tree, head=sha)
    finally:
        graphban_pack.dematerialize(repo, tree)
    return verdict.passed, verdict.detail


def gh(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True)


def _gh_json(proc: subprocess.CompletedProcess) -> dict | list | None:
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


def release_assets(view: dict | None) -> list[str]:
    if not view:
        return []
    return [str(a.get("name") or "") for a in (view.get("assets") or [])]


def release_channel(body: object) -> str:
    """`beta` when a GitHub release view is a published pre-release.

    `stable` when it is a draft or not a pre-release — publish must not add to
    it, because `/releases/latest` is the Stable feed. `unreadable` when either
    mark is missing or not a bool: that is not Beta. `gh release view` has no
    latest field, so "not latest" is the create flag `--latest=false`, checked
    on the argv the caller passes, not read back from this view.
    """
    if not isinstance(body, dict):
        return "unreadable"
    draft, pre = body.get("isDraft"), body.get("isPrerelease")
    if not isinstance(draft, bool) or not isinstance(pre, bool):
        return "unreadable"
    if draft is False and pre is True:
        return "beta"
    return "stable"


def _not_beta(version: str, channel: str) -> str:
    if channel == "unreadable":
        return (f"{version}: GitHub did not say whether this release is a "
                "pre-release — not publishing")
    return (f"{version} is not a Beta pre-release — publish will not put it "
            "on Stable")


#: GRPH-3613. The suites a release commit needs green: (label, check-run name regex, runs
#: expected). A sharded matrix leg is one check run each, so a shard that never reported is
#: as missing as a suite that did not run. The names are the `name:` of the jobs in ci.yml.
#: The expected count is what that file's matrix lists; the live check reads N from the
#: reported "(i/N)" names so a missing last shard cannot hide behind a stale constant.
REQUIRED_SUITES: tuple[tuple[str, str, int], ...] = (
    ("backend tests (SQLite)",
     r"Backend tests \(SQLite\) \((?:\d+|\$\{\{ matrix\.shard \}\})/\d+\)", 3),
    ("backend tests (Postgres)",
     r"Backend tests \(Postgres \+ pgvector\) \((?:\d+|\$\{\{ matrix\.shard \}\})/\d+\)", 4),
    ("web tests and build", r"Frontend tests \+ typecheck \+ build", 1),
    ("CLI tests", r"CLI tests", 1),
    ("fleet tests", r"Fleet supervisor tests", 1),
    ("Windows fleet tests",
     r"Fleet tests \(Windows\) \((?:\d+|\$\{\{ matrix\.shard \}\})/\d+\)", 3),
    ("Windows CLI tests", r"CLI tests \(Windows\)", 1),
)
FULL_PASS_STAMP_DEPTH = 5
CI_WORKFLOW = pathlib.Path(".github/workflows/ci.yml")
#: Which `changes` filter gates each required suite. Windows jobs use the same filter as
#: their Linux twins (`fleet` / `cli`); the globs themselves are read from ci.yml.
SUITE_CHANGE_FILTER: dict[str, str] = {
    "backend tests (SQLite)": "backend",
    "backend tests (Postgres)": "backend",
    "web tests and build": "frontend",
    "CLI tests": "cli",
    "fleet tests": "fleet",
    "Windows fleet tests": "fleet",
    "Windows CLI tests": "cli",
}
_SHARD_NAME = re.compile(r"\((\d+)/(\d+)\)$")
_FILTER_KEY = re.compile(r"([A-Za-z0-9_-]+):(.*)")
_FILTER_ITEM = re.compile(r"""- (['"])(.+?)\1\s*(?:#.*)?""")
#: Glob syntax `_glob_re` does not translate. A filter that uses any of it is not read at
#: all, because reading it wrong would call a changed area unchanged.
_GLOB_UNREAD = frozenset("!{}[]()|")
_JOB_NAME = re.compile(r"^    name: (.+)$")
_JOB_SHARDS = re.compile(r"^\s+shard: \[([0-9, ]+)\]\s*$")


def check_runs(sha: str, *, gh_run=None) -> list[dict]:
    """Every check run on `sha` as {name, status, conclusion}; RuntimeError when unreadable."""
    proc = (gh_run or gh)(["api", "--paginate",
                           f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs?per_page=100",
                           "--jq", "[.check_runs[] | {name, status, conclusion}]"])
    if proc.returncode != 0:
        raise RuntimeError(f"gh could not read the check runs on {sha[:12]}")
    rows: list = []
    # --paginate prints one JSON array per page.
    dec = json.JSONDecoder()
    text, i = (proc.stdout or "").strip(), 0
    while i < len(text):
        try:
            page, end = dec.raw_decode(text, i)
        except ValueError:
            raise RuntimeError(f"gh returned unreadable check runs for {sha[:12]}") from None
        if not isinstance(page, list):
            raise RuntimeError(f"gh returned unreadable check runs for {sha[:12]}")
        rows += page
        i = end
        while i < len(text) and text[i].isspace():
            i += 1
    return rows


def is_stamp_commit(repo: pathlib.Path, sha: str, *, git_run=None) -> bool:
    """True when `sha` differs from its parent only by the version stamp `stamp()` writes."""
    run = git_run or git
    parent = run(repo, "rev-parse", "--verify", f"{sha}^", check=False)
    if parent.returncode != 0 or not (parent.stdout or "").strip():
        return False
    base = parent.stdout.strip()
    names = run(repo, "diff", "--name-only", base, sha, check=False)
    if names.returncode != 0:
        return False
    changed = {n for n in (names.stdout or "").split() if n}
    if not changed or changed != {p.as_posix() for p in STAMP_PATHS}:
        return False
    version = read_stamped_at(repo, sha, git_run=run)
    if not version:
        return False
    for rel_path in STAMP_PATHS:
        old = run(repo, "show", f"{base}:{rel_path.as_posix()}", check=False)
        now = run(repo, "show", f"{sha}:{rel_path.as_posix()}", check=False)
        if old.returncode != 0 or now.returncode != 0:
            return False
        if _text_after_stamp(rel_path, old.stdout, version) != now.stdout:
            return False
    return True


def full_pass_commit(repo: pathlib.Path, sha: str, *, git_run=None) -> str:
    """The commit whose full CI run counts for `sha`: `sha`, or what it stamps over."""
    run = git_run or git
    for _ in range(FULL_PASS_STAMP_DEPTH):
        if not is_stamp_commit(repo, sha, git_run=run):
            break
        sha = run(repo, "rev-parse", f"{sha}^").stdout.strip()
    return sha


def _glob_re(pattern: str) -> re.Pattern:
    """A picomatch-style glob as a regex: `*` stays in one segment, `**` crosses them."""
    i, out = 0, ["^"]
    while i < len(pattern):
        if pattern[i:i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
        elif pattern[i:i + 2] == "**":
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def ci_change_filters(text: str) -> dict[str, list[str]]:
    """The `changes` job's paths-filter globs, keyed by filter name. Parsed from ci.yml
    so a prior-pass area check cannot drift from a second list.

    A filter this cannot read in full maps to an empty list: an entry that is not a quoted
    glob, or a glob `_glob_re` does not translate. Callers refuse an empty or absent
    filter (`filter_unreadable`); they never treat it as "nothing changed".
    """
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == "filters: |"), None)
    if start is None:
        return {}
    outer = len(lines[start]) - len(lines[start].lstrip(" "))
    filters: dict[str, list[str]] = {}
    unread: set[str] = set()
    base: int | None = None
    current: str | None = None
    for line in lines[start + 1:]:
        entry = line.strip()
        if not entry:
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent <= outer:
            break
        if entry.startswith("#"):
            continue
        if base is None:
            base = indent
        if indent <= base:
            key = _FILTER_KEY.fullmatch(entry)
            current = key.group(1) if key else None
            if key:
                filters[current] = []
                if key.group(2).strip():  # `cli: [...]` or an anchor: not a plain list
                    unread.add(current)
            continue
        if current is None:
            continue
        item = _FILTER_ITEM.fullmatch(entry)
        if item and not (_GLOB_UNREAD & set(item.group(2))):
            filters[current].append(item.group(2))
        else:
            unread.add(current)
    for name in unread:
        filters[name] = []
    return filters


def filter_unreadable(label: str, filters: dict[str, list[str]]) -> str | None:
    """Why `label`'s area cannot be compared between two commits, or None when it can."""
    area = SUITE_CHANGE_FILTER.get(label)
    if area and filters.get(area):
        return None
    return (f"the {area!r} change filter could not be read from {CI_WORKFLOW.as_posix()}, "
            "so no earlier pass can be checked")


def ci_job_shards(text: str) -> dict[str, int]:
    """Job `name:` -> shard count (1 when the job is not a matrix)."""
    jobs: dict[str, int] = {}
    name: str | None = None
    shards = 1
    for line in text.splitlines():
        named = _JOB_NAME.match(line)
        if named:
            if name is not None:
                jobs[name] = shards
            name, shards = named.group(1), 1
            continue
        found = _JOB_SHARDS.match(line)
        if found and name is not None:
            shards = len([p for p in found.group(1).split(",") if p.strip()])
    if name is not None:
        jobs[name] = shards
    return jobs


def read_ci_workflow(repo: pathlib.Path, sha: str, *, git_run=None) -> str:
    """ci.yml at `sha`, or the checkout's copy when that commit does not carry it."""
    run = git_run or git
    shown = run(repo, "show", f"{sha}:{CI_WORKFLOW.as_posix()}", check=False)
    if shown.returncode == 0 and (shown.stdout or "").strip():
        return shown.stdout
    here = repo / CI_WORKFLOW
    if here.is_file():
        return here.read_text(encoding="utf-8")
    fallback = pathlib.Path(__file__).resolve().parents[1] / CI_WORKFLOW
    return fallback.read_text(encoding="utf-8")


def path_in_filter(path: str, globs: list[str]) -> bool:
    return any(_glob_re(g).match(path) for g in globs)


def area_change(repo: pathlib.Path, older: str, newer: str, globs: list[str], *,
                git_run=None) -> str | None:
    """The first file in `globs` that differs between `older` and `newer`, or None.
    No globs is not "nothing changed": it is reported as a change, so it refuses."""
    if not globs:
        return "(no change filter to compare with)"
    run = git_run or git
    diff = run(repo, "diff", "--name-only", older, newer, check=False)
    if diff.returncode != 0:
        return "(diff unreadable)"
    for name in (diff.stdout or "").splitlines():
        if name and path_in_filter(name, globs):
            return name
    return None


def _suite_rows(rows: list[dict], pattern: str) -> list[dict]:
    return [r for r in rows if re.fullmatch(pattern, r.get("name") or "")]


def _suite_green(rows: list[dict], pattern: str) -> bool:
    """True when every shard 1..N reported success, N read from the '(i/N)' names."""
    mine = _suite_rows(rows, pattern)
    if not mine:
        return False
    expanded = []
    for row in mine:
        hit = _SHARD_NAME.search(row.get("name") or "")
        if hit:
            expanded.append((int(hit.group(1)), int(hit.group(2)),
                             row.get("conclusion") or row.get("status") or "unknown"))
    if not expanded:
        return all((r.get("conclusion") or "") == "success" for r in mine)
    totals = {n for _i, n, _c in expanded}
    if len(totals) != 1:
        return False
    n = totals.pop()
    by_shard: dict[int, list[str]] = {}
    for i, _n, conclusion in expanded:
        by_shard.setdefault(i, []).append(conclusion)
    return set(by_shard) == set(range(1, n + 1)) and all(
        "success" in conclusions for conclusions in by_shard.values())


def _suite_skipped(rows: list[dict], pattern: str) -> bool:
    mine = _suite_rows(rows, pattern)
    if not mine:
        return False
    results = [(r.get("conclusion") or r.get("status") or "unknown") for r in mine]
    return all(c == "skipped" for c in results)


def _suite_problems(rows: list[dict], prior: dict[str, list[dict]],
                    skipped_lines: dict[str, str] | None = None) -> list[str]:
    """What keeps `rows` from being a full pass, one line per suite. `prior` maps a suite
    label to the rows of the named earlier pass that covers it (already validated by the
    caller). A named pass covers a suite only when this run skipped it. `skipped_lines`
    replaces the line for a skipped suite that nothing covers."""
    problems: list[str] = []
    for label, pattern, _expected in REQUIRED_SUITES:
        mine = _suite_rows(rows, pattern)
        results = [(r.get("conclusion") or r.get("status") or "unknown") for r in mine]
        if _suite_green(rows, pattern):
            continue
        failed = [c for c in results if c not in ("success", "skipped")]
        if failed:
            problems.append(f"{label}: {', '.join(sorted(set(failed)))}")
            continue
        skipped = _suite_skipped(rows, pattern)
        if skipped and label in prior and _suite_green(prior[label], pattern):
            continue
        if skipped:
            problems.append((skipped_lines or {}).get(label)
                            or f"{label}: skipped, and no earlier pass is named for it")
            continue
        expanded = [_SHARD_NAME.search(r.get("name") or "") for r in mine]
        shards = [m for m in expanded if m]
        if shards:
            n = max(int(m.group(2)) for m in shards)
            seen = {int(m.group(1)) for m in shards}
            problems.append(f"{label}: only {len(seen)} of {n} shards reported")
        elif mine and all(c == "success" for c in results):
            problems.append(f"{label}: only {len(mine)} of the reported shards succeeded")
        else:
            problems.append(f"{label}: did not run")
    return problems


def _resolve_commit(repo: pathlib.Path, named: str, *, git_run=None) -> str | None:
    run = git_run or git
    got = run(repo, "rev-parse", "--verify", f"{named}^{{commit}}", check=False)
    if got.returncode != 0 or not (got.stdout or "").strip():
        return None
    return got.stdout.strip()


def _is_ancestor(repo: pathlib.Path, older: str, newer: str, *, git_run=None) -> bool:
    run = git_run or git
    if older == newer:
        return False
    got = run(repo, "merge-base", "--is-ancestor", older, newer, check=False)
    return got.returncode == 0


def prior_pass_refusal(repo: pathlib.Path, counted: str, label: str, named: str, *,
                       rows: list[dict], filters: dict[str, list[str]],
                       git_run=None) -> str | None:
    """Why `named` cannot cover `label` on `counted`, or None when it may."""
    pattern = next(p for lab, p, _n in REQUIRED_SUITES if lab == label)
    if not _suite_skipped(rows, pattern):
        if _suite_green(rows, pattern):
            return None
        return (f"{label}: named pass {named[:12]} refused because the suite did not "
                "run as skipped")
    resolved = _resolve_commit(repo, named, git_run=git_run)
    if resolved is None:
        return f"{label}: named pass {named!r} is not a commit in this repository"
    if not _is_ancestor(repo, resolved, counted, git_run=git_run):
        return (f"{label}: named pass {resolved[:12]} is not an ancestor of "
                f"{counted[:12]}")
    unreadable = filter_unreadable(label, filters)
    if unreadable:
        return f"{label}: named pass {resolved[:12]} refused because {unreadable}"
    globs = filters[SUITE_CHANGE_FILTER[label]]
    changed = area_change(repo, resolved, counted, globs, git_run=git_run)
    if changed:
        return (f"{label}: named pass {resolved[:12]} is not usable: {changed} changed")
    return None


def newest_prior_pass(repo: pathlib.Path, counted: str, label: str, *,
                      filters: dict[str, list[str]], git_run=None, gh_run=None) -> str | None:
    """The newest ancestor of `counted` that qualifies as a prior pass for `label`.
    None when the suite's change filter cannot be read: nothing can qualify then."""
    run = git_run or git
    pattern = next(p for lab, p, _n in REQUIRED_SUITES if lab == label)
    if filter_unreadable(label, filters):
        return None
    globs = filters[SUITE_CHANGE_FILTER[label]]
    listed = run(repo, "rev-list", "--first-parent", counted, check=False)
    if listed.returncode != 0:
        return None
    for sha in (listed.stdout or "").split()[1:]:
        if area_change(repo, sha, counted, globs, git_run=run):
            return None
        try:
            prior_rows = check_runs(sha, gh_run=gh_run)
        except RuntimeError:
            continue
        if _suite_green(prior_rows, pattern):
            return sha
    return None


def check_full_pass(repo: pathlib.Path, sha: str, *, prior_passes: dict[str, str] | None = None,
                    git_run=None, gh_run=None) -> tuple[str, list[str]]:
    """(the commit whose run counts, what is missing). Nothing missing is a full pass.

    `prior_passes` names an earlier commit per suite label: a suite skipped here (nothing
    changed) counts only when that commit is an ancestor, nothing in the suite's area
    changed, and that commit's run of it was green.
    """
    counted = full_pass_commit(repo, sha, git_run=git_run)
    rows = check_runs(counted, gh_run=gh_run)
    workflow = read_ci_workflow(repo, counted, git_run=git_run)
    filters = ci_change_filters(workflow)
    patterns = {label: pattern for label, pattern, _n in REQUIRED_SUITES}
    prior: dict[str, list[dict]] = {}
    refused: dict[str, str] = {}
    for label, prior_sha in (prior_passes or {}).items():
        if _suite_green(rows, patterns[label]):
            continue
        why = prior_pass_refusal(repo, counted, label, prior_sha, rows=rows,
                                 filters=filters, git_run=git_run)
        if why:
            refused[label] = why
            continue
        resolved = _resolve_commit(repo, prior_sha, git_run=git_run) or prior_sha
        named_rows = check_runs(resolved, gh_run=gh_run)
        if _suite_green(named_rows, patterns[label]):
            prior[label] = named_rows
        else:
            refused[label] = (f"{label}: named pass {resolved[:12]} did not pass "
                              "this suite in full")
    # One line per skipped suite nothing covers: why, and the pass to name if one exists.
    skipped_lines: dict[str, str] = {}
    for label, pattern, _n in REQUIRED_SUITES:
        if label in prior or not _suite_skipped(rows, pattern):
            continue
        said = refused.get(label) or f"{label}: skipped"
        unreadable = filter_unreadable(label, filters)
        if unreadable:
            skipped_lines[label] = said if label in refused else f"{said}, and {unreadable}"
            continue
        found = newest_prior_pass(repo, counted, label, filters=filters,
                                  git_run=git_run, gh_run=gh_run)
        if found:
            skipped_lines[label] = f"{said}, try --prior-pass '{label}={found}'"
        else:
            skipped_lines[label] = f"{said}, and no earlier commit qualifies as a prior pass"
    problems = [why for label, why in refused.items() if label not in skipped_lines]
    problems += _suite_problems(rows, prior, skipped_lines)
    gate = [r for r in rows if (r.get("name") or "").lower() == CI_CHECK_NAME.lower()]
    if not gate or gate[0].get("conclusion") != "success":
        problems.append(f"the {CI_CHECK_NAME!r} gate is not green")
    return counted, problems


def prior_pass_note(prior_passes: dict[str, str]) -> str:
    lines = ["Full CI pass relied on earlier runs:"]
    for label, sha in sorted(prior_passes.items()):
        lines.append(f"- {label}={sha}")
    return "\n".join(lines)


def parse_prior_passes(raw: list[str]) -> dict[str, str]:
    """`--prior-pass 'CLI tests=<sha>'` entries; ValueError names a bad one. A label that is
    not a required suite is refused, so a typo cannot silently excuse nothing."""
    known = {label for label, _p, _n in REQUIRED_SUITES}
    out: dict[str, str] = {}
    for item in raw or []:
        label, _, named = item.rpartition("=")
        if label not in known or not named.strip():
            raise ValueError(f"--prior-pass {item!r}: want '<suite>=<commit>', suite one of "
                             + ", ".join(sorted(known)))
        out[label] = named.strip()
    return out


def release_body(version: str, *, gh_run) -> str | None:
    """The notes GitHub holds for release `version`. None when gh cannot say; an empty
    string is a release that has no notes."""
    view = gh_run(["release", "view", version, "--json", "body"])
    data = _gh_json(view) if view.returncode == 0 else None
    if not isinstance(data, dict) or not isinstance(data.get("body"), str):
        return None
    return data["body"]


def override_note(by: str, reason: str) -> str:
    return f"Full CI pass overridden by {by.strip()}: {reason.strip()}"


def cmd_next(repo: pathlib.Path, *, today: dt.date, git_run=None) -> int:
    current = read_stamped(repo)
    nxt = next_calver(current, today, existing_tags(repo, git_run=git_run))
    print(nxt)
    return 0


DRAFT_POLL_SECONDS = 5
DRAFT_GIVE_UP_SECONDS = 31 * 60  # the server ends a draft after 30 minutes


def _draft_call(method: str, path: str, body: dict | None, *, config=server_config,
                timeout: float = 30) -> dict:
    """One call to the draft routes with the agent key. Raises RuntimeError with a reason."""
    url, key = config()
    project = _gban_project()
    if not url:
        raise RuntimeError("no Graphban URL (set GRAPHBAN_URL or `gban login`)")
    if not key:
        raise RuntimeError(no_key_reason())
    if not project:
        raise RuntimeError("no project (set GRAPHBAN_PROJECT or `gban setup`)")
    base = url[:-4] if url.endswith("/api") else url
    req = urllib.request.Request(
        f"{base}/api/projects/{project}{path}", method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"X-API-Key": key, "Content-Type": "application/json",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Graphban answered HTTP {e.code}") from None
    except Exception as e:  # noqa: BLE001 - unreachable, timed out, bad JSON
        raise RuntimeError(str(e)[:200] or type(e).__name__) from None


def draft_story(version: str, commits: list[str], *, call=_draft_call, sleep=time.sleep,
                clock=time.monotonic, out=print) -> str:
    """Ask Graphban to draft the release story, show progress, and end with the draft's state.

    Returns `ready`, `partial`, `stopped`, `timed_out` or `failed` as the draft ended, or
    `unavailable` when the server could not be reached: then the release goes on with plain
    notes. Never raises (GRPH-3779)."""
    started = clock()
    try:
        got = call("POST", f"/releases/{version}/draft", {"commits": commits})
        out(f"Drafting the release story: {got.get('tickets_done', 0)} tickets are done")
        last = None
        while got.get("state") == "running":
            if clock() - started > DRAFT_GIVE_UP_SECONDS:
                out("The draft is still running; the release goes on without waiting for it.")
                return "running"
            sleep(DRAFT_POLL_SECONDS)
            got = call("GET", f"/releases/{version}/draft", None)
            mark = (got.get("cards_done"), got.get("tickets_done"))
            if mark != last and got.get("state") == "running":
                out(f"  {mark[0]} of {mark[1]} cards drafted")
                last = mark
    except RuntimeError as e:
        print(f"WARNING: could not reach Graphban to draft the story ({e}); "
              "the release goes on with plain notes.", file=sys.stderr)
        return "unavailable"
    state = str(got.get("state") or "failed")
    tail = f" ({got['error']})" if state == "failed" and got.get("error") else ""
    out(f"Release story draft: {state}{tail}")
    return state


def draft_step(repo: pathlib.Path, version: str, *, git_run=None, draft=None) -> str:
    """The first release step after the version is stamped: ask for the story draft.

    Stops after the draft. Packaging is the second step (`publish`), and this step never
    waits for a person to approve."""
    try:
        commits = release_commits(repo, version, "HEAD", git_run=git_run)
    except Exception:  # noqa: BLE001 - no commit list: the draft is asked for without one
        commits = []
    state = draft(version, commits)
    print("First step stops after the draft. Approve the page, then publish.")
    return state


STORY_FILE = "release-story.json"
NO_STORY = {
    "no_draft": "there is no draft",
    "failed": "the draft failed",
    "not_approved": "the draft was not approved",
    "no_answer": "the draft got no answer",
}


def package_story(version: str, *, call=_draft_call, out=print) -> list | None:
    """The approved page for the second step, or None to go on without a story.

    Calls Graphban's package route, which itself calls `release_story_approval.package`.
    Never raises: a failed draft, an unapproved draft, no draft, or no answer from the
    server lets the release go on with plain notes, and says which."""
    try:
        got = call("GET", f"/releases/{version}/draft/package", None)
    except RuntimeError as e:
        out(f"Release story: no answer from the server ({e}); going on with plain notes.")
        return None
    if got.get("packaged") and isinstance(got.get("cards"), list):
        out(f"Release story: packaging the approved page ({len(got['cards'])} cards).")
        return list(got["cards"])
    reason = str(got.get("reason") or "not_approved")
    why = NO_STORY.get(reason, reason)
    out(f"Release story: {why}; going on with plain notes.")
    return None


def mark_story_out(version: str, *, call=_draft_call) -> None:
    """Tell Graphban the release has gone out. A failure here does not undo the publish."""
    try:
        call("POST", f"/releases/{version}/draft/out", {})
    except RuntimeError as e:
        print(f"WARNING: could not mark the release story as out ({e})", file=sys.stderr)


def write_story(out: pathlib.Path, version: str, cards: list) -> pathlib.Path:
    """Write the approved page next to the tarball. Packing it inside is GRPH-3765."""
    out.mkdir(parents=True, exist_ok=True)
    path = out / STORY_FILE
    path.write_text(json.dumps({"format_version": 1, "release": version, "cards": cards},
                               indent=2) + "\n", encoding="utf-8")
    return path


def cmd_stamp(repo: pathlib.Path, version: str | None, *, today: dt.date,
              git_run=None, draft=None) -> int:
    current = read_stamped(repo)
    if version and version[:1] in "vV":
        return _fail("no v prefix — tags are YYYY.MM.N")
    if not version:
        version = next_calver(current, today, existing_tags(repo, git_run=git_run))
    version = normalize_tag(version)
    try:
        written = stamp(repo, version)
    except ValueError as e:
        return _fail(str(e))
    print(f"stamped {version}")
    for rel in written:
        print(f"  {rel.as_posix()}")
    print()
    if draft is not None:
        draft_step(repo, version, git_run=git_run, draft=draft)
        print()
    box = parse_box_version(version)
    if box and box[3] >= 1:
        print("Commit, open a PR into stable, merge, then:")
        print(f"  python3 scripts/graphban_release.py publish {version} --ref origin/stable")
    else:
        print("Commit, open a PR, merge to main, then:")
        print(f"  python3 scripts/graphban_release.py publish {version}")
    print()
    print(commit_message(version, current, fleet_version(repo)).rstrip())
    return 0


def cmd_notes(repo: pathlib.Path, version: str | None, *,
              ref: str, fetch: bool, git_run=None) -> int:
    """Print the GitHub Release body that publish would attach. Does not pack."""
    run = git_run or git
    if fetch:
        fetched = run(repo, "fetch", "origin", "main", check=False)
        if fetched.returncode != 0:
            return _fail("could not fetch origin/main")
    resolved = run(repo, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
    if resolved.returncode != 0 or not (resolved.stdout or "").strip():
        return _fail(f"could not resolve {ref!r}")
    sha = resolved.stdout.strip()
    short = run(repo, "rev-parse", "--short", sha).stdout.strip()
    stamped = read_stamped_at(repo, sha, git_run=run)
    if not version:
        version = stamped
    version = normalize_tag(version)
    if parse_box_version(version) is None or version in PLACEHOLDERS:
        return _fail(f"{ref} is not a named cut ({stamped or 'empty'})")
    notes, _, _ = collect_notes(repo, version, sha, short, git_run=run)
    print(notes.rstrip())
    return 0


def release_tag_family(version: str) -> str | None:
    """`box`, `fleet`, or `cli` for a Graphban release tag. None: not one of those."""
    raw = (version or "").strip()
    if parse_box_version(raw) is not None:
        return "box"
    parsed = parse_package_tag(raw)
    return parsed[0] if parsed else None


def previous_release_tag(repo: pathlib.Path, version: str, *, git_run=None) -> str | None:
    """Highest tag of the same family strictly before `version`. None: first of that family.

    A fleet or CLI tag is not a box version, so `previous_tag` would see no predecessor
    and the range would become the whole history (GRPH-3489). Unknown families raise
    rather than sending every commit.
    """
    family = release_tag_family(version)
    if family is None:
        raise RuntimeError(
            f"{version} is not a box, fleet or CLI release tag — not recording")
    if family == "box":
        run = git_run or git
        return previous_tag(version, existing_tags(
            repo, git_run=run, include_patches=named_patch(version)))
    return previous_package_tag(repo, version, git_run=git_run)


def release_commits(repo: pathlib.Path, version: str, sha: str, *, git_run=None) -> list[str]:
    """The commit ids in this release: everything reachable from `sha` that the previous
    tag of the same family does not reach (all of it for the first). Raises RuntimeError
    when git cannot say, or when `version` is not a box, fleet or CLI tag."""
    run = git_run or git
    prev = previous_release_tag(repo, version, git_run=run)
    spec = sha if prev is None else f"refs/tags/{prev}..{sha}"
    got = run(repo, "rev-list", spec, check=False)
    if got.returncode != 0:
        raise RuntimeError(f"git rev-list {spec} failed: {(got.stderr or got.stdout).strip()}")
    return [c.strip() for c in (got.stdout or "").splitlines() if c.strip()]


def record_release_call(version: str, sha: str, commits: list[str], *, published_at: str,
                        config=server_config, timeout: float = 30) -> str | None:
    """Tell Graphban this release is published (GRPH-3489).

    `POST /api/projects/{project}/releases` with the agent key. Returns None when recorded,
    else a one-line reason. Never raises: a release that is published stays published.
    """
    try:
        url, key = config()
        project = _gban_project()
        if not url:
            return "no Graphban URL (set GRAPHBAN_URL or `gban login`)"
        if not key:
            return no_key_reason()
        if not project:
            return "no project (set GRAPHBAN_PROJECT or `gban setup`)"
        base = url[:-4] if url.endswith("/api") else url
        body = json.dumps({"version": version, "tag": version, "commit": sha,
                           "published_at": published_at, "commits": commits}).encode()
        req = urllib.request.Request(
            f"{base}/api/projects/{project}/releases", data=body, method="POST",
            headers={"X-API-Key": key, "Content-Type": "application/json",
                     "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout):
            return None
    except urllib.error.HTTPError as e:
        return f"Graphban answered HTTP {e.code}"
    except Exception as e:  # noqa: BLE001 - recording must never fail the publish
        return str(e)[:200] or type(e).__name__


def record_published(repo: pathlib.Path, version: str, sha: str, *, git_run=None,
                     record=None, now=None) -> None:
    """Record a release that has just been published; say so, and how to rerun, if it fails."""
    published_at = (now or (lambda: dt.datetime.now(dt.timezone.utc)))().isoformat()
    try:
        commits = release_commits(repo, version, sha, git_run=git_run)
        why = (record or record_release_call)(version, sha, commits, published_at=published_at)
    except Exception as e:  # noqa: BLE001
        why = str(e)
    if why is None:
        print(f"recorded {version} with Graphban")
        return
    print(f"WARNING: {version} is published, but Graphban did not record it: {why}",
          file=sys.stderr)
    print(f"  record it later: python3 scripts/graphban_release.py record {version}",
          file=sys.stderr)


def record_step(tag: str) -> str:
    """The manual Graphban record after a fleet or CLI tag is published."""
    return (f"Record it with Graphban (manual — the PyPI workflow has no Graphban key): "
            f"python3 scripts/graphban_release.py record {tag}")


def cmd_record(repo: pathlib.Path, version: str, *, git_run=None, record=None) -> int:
    """Record an already published release (the rerun of a failed record)."""
    run = git_run or git
    if release_tag_family(version) is None:
        return _fail(f"{version} is not a box, fleet or CLI release tag — not recording")
    got = run(repo, "rev-parse", "--verify", f"refs/tags/{version}^{{commit}}", check=False)
    if got.returncode != 0:
        return _fail(f"no tag {version} here — git fetch --tags, then rerun")
    sha = got.stdout.strip()
    when = run(repo, "log", "-1", "--format=%cI", sha, check=False)
    published = (when.stdout or "").strip() or dt.datetime.now(dt.timezone.utc).isoformat()
    try:
        commits = release_commits(repo, version, sha, git_run=run)
    except RuntimeError as e:
        return _fail(str(e))
    why = (record or record_release_call)(version, sha, commits, published_at=published)
    if why:
        return _fail(f"Graphban did not record {version}: {why}")
    print(f"recorded {version} with Graphban")
    return 0


def cmd_record_earlier(repo: pathlib.Path, *, git_run=None, record=None) -> int:
    """Record every box, fleet and CLI release tag in this checkout, oldest first (GRPH-3715).

    Each tag's record holds the commits since the tag before it, published when its commit
    was made, so the earliest release is credited first. The server keeps a version it has
    already recorded as it is, so running this twice changes nothing the second time."""
    run = git_run or git
    listed = run(repo, "for-each-ref", "--format=%(creatordate:unix)\t%(refname:short)",
                 "refs/tags", check=False)
    if listed.returncode != 0:
        return _fail("could not list tags here — git fetch --tags, then rerun")
    tags = []
    for line in (listed.stdout or "").splitlines():
        when, _, name = line.partition("\t")
        if name and release_tag_family(name) is not None:
            tags.append((float(when or 0), name))
    if not tags:
        return _fail("no box, fleet or CLI release tags here — git fetch --tags, then rerun")
    failed = 0
    for _when, name in sorted(tags):
        if cmd_record(repo, name, git_run=run, record=record) != 0:
            failed += 1
    if failed:
        return _fail(f"{failed} of {len(tags)} releases were not recorded; rerun to retry them")
    print(f"recorded {len(tags)} earlier releases")
    return 0


def cmd_publish(repo: pathlib.Path, version: str | None, *,
                ref: str, out: pathlib.Path, fetch: bool, api_only: bool,
                dry_run: bool, git_run=None, pack=pack_release, gh_run=gh,
                scan=scan_release_tree, items=server_item_states,
                lock_now=time.time, record=None, full_pass=None,
                prior_passes: dict[str, str] | None = None,
                override_reason: str = "", override_by: str = "",
                package=None, gone_out=None) -> int:
    """Tag + pack + GitHub Release. Does not merge and does not apply.

    `full_pass` is the GRPH-3613 check (`check_full_pass`); `main` always passes it. None
    skips it, for callers that test the other rules.
    """
    run = git_run or git
    if fetch:
        branch = ref.split("/", 1)[1] if ref.startswith("origin/") else "main"
        fetched = run(repo, "fetch", "origin", branch, check=False)
        if fetched.returncode != 0:
            return _fail(f"could not fetch origin/{branch} — publish packs a remote "
                         "commit, not this working tree")
    resolved = run(repo, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
    if resolved.returncode != 0 or not (resolved.stdout or "").strip():
        return _fail(f"could not resolve {ref!r}")
    sha = resolved.stdout.strip()
    short = run(repo, "rev-parse", "--short", sha).stdout.strip()
    stamped = read_stamped_at(repo, sha, git_run=run)
    if not version:
        version = stamped
    version = normalize_tag(version)
    boxed = parse_box_version(version)
    if boxed is None or version in PLACEHOLDERS:
        return _fail(f"{ref} is not a named cut ({stamped or 'empty'}) — stamp "
                     "and merge first")
    if boxed[3] >= 1 and ref in ("origin/main", "main"):
        return _fail(f"{version} is a patch cut from stable — publish it with "
                     "--ref origin/stable, not from main")
    if stamped != version:
        return _fail(f"{ref} is stamped {stamped or '(empty)'}, not {version}. "
                     "Publish the commit that carries the version, not cwd")
    want = asset_name(version)
    tarball = out / want

    view_proc = gh_run(["release", "view", version,
                        "--json", "tagName,assets,isDraft,isPrerelease"])
    existing = _gh_json(view_proc) if view_proc.returncode == 0 else None
    if isinstance(existing, dict) and want in release_assets(existing):
        return _fail(f"GitHub already has {version} with {want} — not republishing")

    rules, where = release_rules(repo, sha, git_run=run)
    if rules is None:
        return _fail(f"release rules: unreadable — {where}. Not publishing")
    holder = default_holder()
    mine: str | None = None
    if rules[RULE_LOCK]:
        try:
            if dry_run:
                current = read_lock(repo, git_run=run)
                if current and current[1] != holder and current[2] > lock_now():
                    return _fail(f"rule {RULE_LOCK}: {current[1]} holds the release lock "
                                 "— publish would refuse")
                print(f"rule {RULE_LOCK}: on ({where}) — no live lock held by another")
            else:
                mine, said = acquire_lock(repo, version, holder, git_run=run, now=lock_now)
                if mine is None:
                    return _fail(f"rule {RULE_LOCK}: {said}. Not publishing")
                print(f"rule {RULE_LOCK}: {said}")
        except RuntimeError as e:
            return _fail(f"rule {RULE_LOCK}: {e} — not publishing")
    else:
        print(f"rule {RULE_LOCK}: off ({where})")
    try:
        return _publish_ruled(repo, version, ref=ref, sha=sha, short=short, want=want,
                              tarball=tarball, out=out, existing=existing, rules=rules,
                              where=where, api_only=api_only, dry_run=dry_run, run=run,
                              pack=pack, gh_run=gh_run, scan=scan, items=items,
                              record=record, full_pass=full_pass, prior_passes=prior_passes,
                              override_reason=override_reason, override_by=override_by,
                              package=package, gone_out=gone_out)
    finally:
        if mine:
            release_lock(repo, mine, git_run=run)


def _publish_ruled(repo: pathlib.Path, version: str, *, ref: str, sha: str, short: str,
                   want: str, tarball: pathlib.Path, out: pathlib.Path, existing,
                   rules: dict[str, bool], where: str, api_only: bool, dry_run: bool,
                   run, pack, gh_run, scan, items, record=None, full_pass=None,
                   prior_passes: dict[str, str] | None = None,
                   override_reason: str = "", override_by: str = "",
                   package=None, gone_out=None) -> int:
    """`cmd_publish` under the release lock: the remaining rules, then pack and release.

    The tag check runs here, not before the lock, so two sessions cannot both see the tag
    free and both cut it.
    """
    if rules[RULE_TAG_FREE]:
        # An asset-less GitHub Release already made its tag (`gh release create` does): that
        # is the resume path, allowed only when the tag is this same commit. The release
        # still has to be a pre-release; a Stable one is refused below.
        tagged = remote_tag_commit(repo, version, git_run=run)
        resuming = isinstance(existing, dict) and tagged == sha
        if tagged == sha and not resuming:
            # GRPH-2528: the tag is this very commit and no GitHub Release carries it — a
            # cut that tagged and stopped. The next version is not the fix; the Release is.
            return _fail(f"rule {RULE_TAG_FREE}: tag {version} is already on origin at this "
                         f"commit ({short}), with no GitHub Release — an earlier cut tagged "
                         f"and stopped. Create the Release on that tag as a pre-release "
                         f"(`gh release create {version} --verify-tag --prerelease --latest=false "
                         f"--title {version} "
                         f"--notes \"$(python3 scripts/graphban_release.py notes {version})\"`), "
                         f"then rerun publish, which uploads {want} onto it")
        if tagged and not resuming:
            return _fail(f"rule {RULE_TAG_FREE}: tag {version} already exists on origin "
                         f"at {tagged[:12]}, not {short} — pick the next version "
                         "(`next`), or fetch and inspect that tag")
    else:
        print(f"rule {RULE_TAG_FREE}: off ({where})")
    if rules[RULE_ITEMS_DONE]:
        try:
            bad = unfinished_items(repo, version, sha, git_run=run, items=items)
        except KeyRefused as e:
            # A revoked or invalid key is the key, not an unread ledger (GRPH-2603).
            return _fail(f"rule {RULE_ITEMS_DONE}: {e} — not publishing")
        except KindsUnreadable as e:
            return _fail(f"rule {RULE_ITEMS_DONE}: the ledger could not be read ({e}) — "
                         "not publishing. This run tagged nothing, so running it again "
                         "is safe")
        if bad:
            return _fail(f"rule {RULE_ITEMS_DONE}: " + "; ".join(bad)
                         + " — finish or drop them from the range")
    else:
        print(f"rule {RULE_ITEMS_DONE}: off ({where})")

    # Before pack and before `gh release create`, which is what makes the tag: a refusal
    # here leaves nothing on GitHub. Dry-run scans too, so it says what publish would do.
    if not rules[RULE_SCANS_CLEAN]:
        print(f"rule {RULE_SCANS_CLEAN}: off ({where})")
    else:
        print(f"rule {RULE_SCANS_CLEAN}: on ({where}) — scanning {short}")
        passed, detail = scan(repo, sha)
        print(detail)
        if not passed:
            outcome = ("publish would refuse" if dry_run
                       else "not tagging, not creating the GitHub Release")
            return _fail(f"rule {RULE_SCANS_CLEAN}: {short} does not pass scans_clean — "
                         f"{outcome}")

    # Before notes, pack, and `gh release create`. An existing Stable release is not a
    # resume: uploading the tarball would put this cut on `/releases/latest`.
    if isinstance(existing, dict):
        channel = release_channel(existing)
        if channel != "beta":
            return _fail(_not_beta(version, channel))

    # GRPH-3613: before notes, pack and `gh release create`, so a refusal leaves nothing.
    override_line = ""
    if full_pass is not None:
        if bool(override_reason.strip()) != bool(override_by.strip()):
            return _fail("a full-pass override needs both --override-by (a person) and "
                         "--override-reason")
        try:
            counted, missing = full_pass(repo, sha, prior_passes=prior_passes,
                                         git_run=run, gh_run=gh_run)
        except RuntimeError as e:
            missing, counted = [f"could not read CI ({e})"], sha
        if not missing:
            via = "" if counted == sha else f" (the version stamp over {counted[:12]})"
            print(f"full CI pass: {short}{via}")
            for label, named in sorted((prior_passes or {}).items()):
                print(f"  prior pass: {label}={named}")
        elif override_reason.strip():
            override_line = override_note(override_by, override_reason)
            print(f"full CI pass: missing — {'; '.join(missing)}")
            print(override_line)
        else:
            outcome = "publish would refuse" if dry_run else "not publishing"
            return _fail(f"{short} has no full CI pass on {counted[:12]}: "
                         + "; ".join(missing)
                         + f" — {outcome}. Name an earlier pass for a skipped suite with "
                         "--prior-pass '<suite>=<commit>', or an owner may pass "
                         "--override-by <name> --override-reason <why>")

    notes, _prev, _changes = collect_notes(repo, version, sha, short, git_run=run)
    if prior_passes and full_pass is not None and not override_line:
        notes = notes.rstrip() + "\n\n" + prior_pass_note(prior_passes) + "\n"
    if override_line:
        notes = notes.rstrip() + "\n\n" + override_line + "\n"

    # Second step: package only an approved page. Never wait, never refuse the release.
    story_cards = package(version) if package is not None else None

    if dry_run:
        print(f"would pack {ref} ({short}) as {want}")
        if existing:
            print(f"would upload {want} onto Beta pre-release {version}")
        else:
            print(f"would create GitHub pre-release {version} --target {sha} "
                  f"--prerelease --latest=false with {want}")
        print("would not mark it latest, and would not apply to a box")
        print()
        print(notes.rstrip())
        return 0

    # Lines to add to the notes of a release that already exists. Its notes are read
    # before anything is uploaded: `gh release edit --notes` replaces the whole body, so
    # an unread body would be erased by the one new line.
    extra = []
    if prior_passes and full_pass is not None and not override_line:
        extra.append(prior_pass_note(prior_passes))
    if override_line:
        extra.append(override_line)
    current = ""
    if isinstance(existing, dict) and extra:
        read = release_body(version, gh_run=gh_run)
        if read is None:
            return _fail(f"could not read the current notes of release {version} "
                         "(`gh release view --json body` failed or returned no body). "
                         "Adding the full-pass line would replace them, so nothing was "
                         "uploaded or edited — rerun when gh can read the release")
        current = read

    out.mkdir(parents=True, exist_ok=True)
    rc = pack(sha, out, api_only=api_only)
    if rc != 0:
        return _fail(f"pack failed ({rc}) — not creating a GitHub Release without "
                     f"{want}. GitHub's source zip is not a substitute")
    if not tarball.is_file():
        return _fail(f"pack did not write {tarball} — refusing to publish a "
                     "source-zip-only GitHub Release")
    if story_cards is not None:
        write_story(out, version, story_cards)

    if isinstance(existing, dict):
        up = gh_run(["release", "upload", version, str(tarball), "--clobber"])
        if up.returncode != 0:
            return _fail("gh release upload failed: "
                         + (up.stderr or up.stdout).strip())
        print(f"uploaded {want} onto existing {version}")
        appended = current.rstrip()
        for line in extra:
            if line not in current:
                appended = (appended + "\n\n" + line).strip()
        if appended != current.rstrip():
            edit = gh_run(["release", "edit", version, "--notes", appended + "\n"])
            if edit.returncode != 0:
                return _fail("gh release edit failed (the full-pass line was not "
                             "recorded): " + (edit.stderr or edit.stdout).strip())
    else:
        created = gh_run([
            "release", "create", version, str(tarball),
            "--title", version,
            "--target", sha,
            "--prerelease",
            "--latest=false",
            "--notes", notes,
        ])
        if created.returncode != 0:
            return _fail("gh release create failed: "
                         + (created.stderr or created.stdout).strip())
        print(f"published {version} at {short} as a Beta pre-release")

    # Published from here: a record that fails must not undo or fail it (GRPH-3489).
    record_published(repo, version, sha, git_run=run, record=record)
    check = gh_run(["release", "view", version,
                    "--json", "tagName,assets,isDraft,isPrerelease"])
    body = _gh_json(check) if check.returncode == 0 else None
    if not isinstance(body, dict) or want not in release_assets(body):
        return _fail(f"GitHub Release {version} does not list {want} — "
                     "Updates Install would have nothing to fetch. "
                     "/releases/latest can lag a few seconds; view this tag")
    channel = release_channel(body)
    if channel != "beta":
        return _fail(_not_beta(version, channel))
    print(f"asset {want}")
    print("Not marked latest. /releases/latest is unchanged.")
    print("Do not apply from this script.")
    if gone_out is not None:
        gone_out(version)
    return 0


FLEET_TAG_RE = re.compile(r"^fleet-v(\d+)\.(\d+)\.(\d+)(?:\.post[1-9]\d*|rc\d+)?$")
#: Paths whose change means the box's server half moved. A fleet release over these before a
#: CalVer carries them ships a fleet that talks to a server nobody can install (GRPH-2498).
BACKEND_PATHS = ("backend/",)
#: The image pack reads this file's `"version"` (a CLI bump writes it). That field is not a
#: server half (GRPH-2699): `check-fleet-tag` takes the file back out of the plain `backend/`
#: prefix, and a version-only edit does not move the CalVer the fleet requires. Any other edit
#: of the file still counts. Putting the path back under the plain prefix — dropping the
#: exclude — counts the version line again.
SKILLS_MANIFEST = "backend/scripts/gban_skills.json"


def parse_fleet_tag(raw: str) -> tuple[int, int, int] | None:
    m = FLEET_TAG_RE.fullmatch((raw or "").strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


#: GRPH-2526: the box CalVer a gbfleet refuses to run below (GRPH-2522). Moved forward by
#: `fleet-bump` in the same change as the fleet version, checked by `check-fleet-tag`.
SERVER_COMPAT = pathlib.Path("fleet/src/gbfleet/server_compat.py")
FLEET_LOCK = pathlib.Path("fleet/uv.lock")
_RELEASED_WITH_RE = re.compile(r'^(RELEASED_WITH\s*=\s*")([^"]*)(")', re.M)
_FLEET_LOCK_VER_RE = re.compile(r'(?<=\[\[package\]\]\nname = "graphban-fleet"\nversion = ")([^"]+)')
#: A version `fleet-bump` / `cli-bump` writes: a final `X.Y.Z`, or its Beta `X.Y.ZrcN`
#: (GRPH-2663) — docs/releasing.md has a Beta cut carry the rc version in pyproject, and the
#: final tag on that same commit promotes it.
_FLEET_VER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:rc(\d+))?$")


def _bump_order(version: str) -> tuple[int, int, int, int, int] | None:
    """Sort key of a bump version: every `rcN` before the final of the same `X.Y.Z`."""
    m = _FLEET_VER_RE.fullmatch(version or "")
    if not m:
        return None
    numbers = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return (*numbers, 0, int(m.group(4))) if m.group(4) is not None else (*numbers, 1, 0)


def _fleet_range(repo: pathlib.Path, want: tuple[int, int, int], ref: str, run) -> str:
    """`<previous fleet tag>..<ref>`, or `ref` alone when no fleet tag is older than `want`."""
    listed = run(repo, "tag", "--list", "fleet-v*", check=False)
    earlier = sorted(
        (p, t) for t in (listed.stdout or "").split()
        if (p := parse_fleet_tag(t)) is not None and p < want
    )
    return f"{earlier[-1][1]}..{ref}" if earlier else ref


def _calver_key(tag: str) -> tuple[int, int, int]:
    return parse_calver(tag) or (0, 0, 0)


def _backend_log_paths() -> tuple[str, ...]:
    """`backend/`, with the skills manifest taken back out of that prefix.

    A version-only edit of the manifest is not a server half (GRPH-2699). Changes beyond
    `"version"` are read separately (`_newest_manifest_change`) and still count. Returning
    `BACKEND_PATHS` alone puts the file back under the plain prefix.
    """
    return (*BACKEND_PATHS, f":(exclude,top){SKILLS_MANIFEST}")


def _range_log(repo: pathlib.Path, rng: str, run, *paths: str, one: bool = False) -> list[str]:
    """Commit shas in `rng` touching `paths`, newest first. Raises when the range is unreadable."""
    args = ("log", *(("-1",) if one else ()), "--format=%H", rng, "--", *paths)
    log = run(repo, *args, check=False)
    if log.returncode != 0:
        raise RuntimeError(f"could not read the range {rng}: the interval is unmeasured")
    return [s for s in (log.stdout or "").split() if s]


def _json_object_at(repo: pathlib.Path, rev: str, run) -> dict | None:
    """The skills manifest at `rev` when it is a JSON object; None when it is absent or not."""
    proc = run(repo, "show", f"{rev}:{SKILLS_MANIFEST}", check=False)
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _manifest_version_only(repo: pathlib.Path, sha: str, run) -> bool:
    """True when this commit's manifest differs from its parent only in `"version"`.

    Unreadable JSON, a missing file, or any other field is not this: those stay a backend
    change. An absent difference must not read as a clean server half.
    """
    parent = run(repo, "rev-parse", "--verify", "--quiet", f"{sha}^", check=False)
    if parent.returncode != 0:
        return False
    before = _json_object_at(repo, (parent.stdout or "").strip(), run)
    after = _json_object_at(repo, sha, run)
    if before is None or after is None:
        return False
    return ({k: v for k, v in before.items() if k != "version"}
            == {k: v for k, v in after.items() if k != "version"})


def _newest_manifest_change(repo: pathlib.Path, rng: str, run) -> str:
    """Newest commit in `rng` that edits the skills manifest beyond its `"version"` field."""
    for sha in _range_log(repo, rng, run, SKILLS_MANIFEST):
        if not _manifest_version_only(repo, sha, run):
            return sha
    return ""


def _newer_commit(repo: pathlib.Path, a: str, b: str, run) -> str:
    """The descendant of two shas; either one when the other is empty.

    Ancestry, not committer date. `git rev-list --max-count=1 a b` orders by date
    and, on a tie, returns the first sha. Two commits in the same second, or a
    skewed clock, then name the ancestor: a later version-line commit never raised
    the RELEASED_WITH floor, so the floor test stayed green when that line counted
    as backend (GRPH-2699). When neither contains the other, date is the remaining
    signal. An unreadable pair is unmeasured, not a guess.
    """
    if not a or not b or a == b:
        return a or b
    a_of_b = run(repo, "merge-base", "--is-ancestor", a, b, check=False)
    if a_of_b.returncode == 0:
        return b
    b_of_a = run(repo, "merge-base", "--is-ancestor", b, a, check=False)
    if b_of_a.returncode == 0:
        return a
    if a_of_b.returncode != 1 or b_of_a.returncode != 1:
        raise RuntimeError(
            f"could not order {a[:12]} and {b[:12]}: the interval is unmeasured")
    proc = run(repo, "rev-list", "--max-count=1", a, b, check=False)
    newer = (proc.stdout or "").strip()
    if proc.returncode != 0 or not newer:
        raise RuntimeError(f"could not order {a[:12]} and {b[:12]}: the interval is unmeasured")
    return newer


def carrying_calver(repo: pathlib.Path, want: tuple[int, int, int], ref: str, *,
                    git_run=None) -> tuple[str, str, str]:
    """(calver, last_backend_sha, range) for a fleet release `want` cut at `ref`.

    `calver` is the first published CalVer that contains the newest backend change in the
    fleet range — the oldest box that carries every server half this fleet can lean on. ""
    with a sha: no published CalVer contains it. "" with no sha: the range has no backend
    change. Raises RuntimeError when the range cannot be read.

    A commit that only edits `"version"` in `backend/scripts/gban_skills.json` is not a
    backend change (GRPH-2699). A CLI bump writes that field for the image pack. Counting it
    refused the fleet tag and, once a later CalVer was cut to carry the line, raised
    `RELEASED_WITH` to a box that held no server change.
    """
    run = git_run or git
    rng = _fleet_range(repo, want, ref, run)
    others = _range_log(repo, rng, run, *_backend_log_paths(), one=True)
    last = _newer_commit(repo, others[0] if others else "",
                         _newest_manifest_change(repo, rng, run), run)
    if not last:
        return "", "", rng
    contains = run(repo, "tag", "--contains", last, check=False)
    published = sorted((t for t in (normalize_tag(x) for x in (contains.stdout or "").split())
                        if parse_calver(t)), key=_calver_key)
    return (published[0] if published else ""), last, rng


def released_with_at(repo: pathlib.Path, ref: str, *, git_run=None) -> str | None:
    """`RELEASED_WITH` in `SERVER_COMPAT` at `ref`; "" when the file is not there (a fleet
    older than the check); None when the file is there and the constant cannot be read."""
    run = git_run or git
    proc = run(repo, "show", f"{ref}:{SERVER_COMPAT.as_posix()}", check=False)
    if proc.returncode != 0:
        return ""
    m = _RELEASED_WITH_RE.search(proc.stdout or "")
    return m.group(2) if m and parse_calver(m.group(2)) else None


def bump_pr_head(repo: pathlib.Path, pr: str, *, git_run=None, gh_run=None) -> str:
    """The bump PR's head commit sha: a PR number read through `gh`, or a branch/ref by git.

    "" when it cannot be read — the sha must resolve in THIS clone, so an unfetched head is
    unreadable, not a guess. GRPH-2667: this is the commit `check-fleet-tag` suggests tagging
    when the merge commit carries backend changes newer than the published CalVer.
    """
    pr = (pr or "").strip()
    if not pr:
        return ""
    if pr.isdigit():
        data = _gh_json((gh_run or gh)(["pr", "view", pr, "--json", "headRefOid"]))
        sha = data.get("headRefOid", "") if isinstance(data, dict) else ""
        if not sha:
            return ""
        pr = sha
    proc = (git_run or git)(repo, "rev-parse", "--verify", f"{pr}^{{commit}}", check=False)
    return (proc.stdout or "").strip() if proc.returncode == 0 else ""


def check_fleet_tag(repo: pathlib.Path, tag: str, *, ref: str = "HEAD", today: dt.date,
                    git_run=None, pr_head: str = "") -> tuple[bool, str]:
    """(ok, message). Refuses a `fleet-v*` tag whose range has backend changes in no CalVer.

    The range is the previous fleet tag to `ref`. The newest backend-touching commit in it must
    be contained by some published CalVer tag; if not, the refusal names the CalVer to publish
    first, so the fix is in the message. Which CalVer that is depends on the stamp AT `ref`:

    - stamped but not yet tagged (the state between the stamp PR merging and `publish`, the one
      the 2026-12-13 fleet tag raced): that version, and the fix is `publish`.
    - otherwise the next one, and the fix is stamp, merge, then publish — `publish` refuses a
      ref that does not carry the version.

    `pr_head` is the reviewed bump PR's head commit (`bump_pr_head`). When it is known and
    passes this same check, the refusal suggests tagging it instead of cutting another CalVer
    (GRPH-2667): the merge commit carries whatever backend change merged after the stamp, the
    bump head does not. A head that does not pass earns no suggestion.
    """
    run = git_run or git
    want = parse_fleet_tag(tag)
    if want is None:
        return False, (f"{tag!r} is not a fleet tag "
                        "(fleet-vX.Y.Z, fleet-vX.Y.ZrcN, or fleet-vX.Y.Z.postN)")
    try:
        carrying, last, rng = carrying_calver(repo, want, ref, git_run=run)
    except RuntimeError as e:
        return False, str(e)
    if not last:
        return True, f"{tag}: no backend changes in {rng}"
    if carrying:
        # GRPH-2526: the fleet must refuse a box below the one that carries its server half.
        stamped_with = released_with_at(repo, ref, git_run=run)
        if stamped_with is None:
            return False, (f"{tag}: {SERVER_COMPAT.as_posix()} at {ref} has no readable "
                           f"RELEASED_WITH; it must be {carrying} or later")
        if stamped_with and _calver_key(stamped_with) < _calver_key(carrying):
            return False, (f"{tag}: RELEASED_WITH is {stamped_with}, older than {carrying}, "
                           f"the published CalVer that carries this fleet's backend changes "
                           f"— a box on {stamped_with} would not be refused and would stall. "
                           f"Run python3 scripts/graphban_release.py fleet-bump "
                           f"{'.'.join(str(n) for n in want)}, merge it, then tag {tag}")
        return True, (f"{tag}: backend changes are in published CalVer {carrying}"
                      + (f"; RELEASED_WITH {stamped_with}" if stamped_with else ""))
    why = (f"{tag}: {rng} has backend changes (newest {last[:12]}) that no published "
           f"CalVer contains.")
    if pr_head:
        head_ok, _ = check_fleet_tag(repo, tag, ref=pr_head, today=today, git_run=run)
        if head_ok:
            return False, (
                f"{why} The reviewed bump head {pr_head[:12]} passes this check: tag it "
                f"instead of cutting another CalVer — git tag {tag} {pr_head} && "
                f"git push origin {tag}. {ref} carries backend changes that merged after "
                f"the bump was cut; the bump head does not.")
    tags = existing_tags(repo, git_run=run)
    # `--contains` above only sees tags this clone has. A CalVer that exists on origin and not
    # here may already carry the change, so naming a new cut would be a guess.
    local = {normalize_tag(t) for t in
             (run(repo, "tag", "--list", "20*", check=False).stdout or "").split()}
    unfetched = sorted(tags - local, key=parse_calver)
    if unfetched:
        return False, (f"{why} CalVer {', '.join(unfetched)} is on origin and not in this "
                       f"clone, so it is unmeasured: git fetch --tags origin, then rerun")
    # The stamp at `ref`, not cwd: `--ref` and the message must talk about the same commit.
    stamped = read_stamped_at(repo, ref, git_run=run)
    if parse_calver(stamped) and stamped not in PLACEHOLDERS and stamped not in tags:
        return False, (f"{why} {ref} is stamped {stamped}, which is not published. "
                       f"Publish CalVer {stamped} first "
                       f"(python3 scripts/graphban_release.py publish {stamped}), then tag {tag}")
    nxt = next_calver(stamped, today, tags)
    return False, (f"{why} Publish CalVer {nxt} first: stamp it "
                   f"(python3 scripts/graphban_release.py stamp {nxt}), merge the stamp, "
                   f"python3 scripts/graphban_release.py publish {nxt}, then tag {tag}")


def cmd_check_fleet_tag(repo: pathlib.Path, tag: str, *, ref: str, today: dt.date,
                        git_run=None, pr: str = "", gh_run=None) -> int:
    pr_head = ""
    if pr:
        pr_head = bump_pr_head(repo, pr, git_run=git_run, gh_run=gh_run)
        if not pr_head:
            return _fail(f"--pr {pr!r}: the bump PR head is not readable in this clone "
                         f"(gh pr view / git rev-parse). Fetch the branch or pass its head "
                         f"sha, then rerun — an unreadable head is not a head that passed")
    ok, msg = check_fleet_tag(repo, tag, ref=ref, today=today, git_run=git_run,
                              pr_head=pr_head)
    if not ok:
        return _fail(msg)
    print(msg)
    return 0


#: A package release tag. `rcN` is the Beta pre-release of a final. `.postN` is a
#: Stable patch of that final (GRPH-2623). The two suffixes do not combine: a
#: patch's Beta build is `X.Y.Z.postN.dev1`, written at build time, not a tag.
PACKAGE_TAG_RE = re.compile(
    r"^(?P<pkg>fleet|cli)-v(?P<maj>\d+)\.(?P<min>\d+)\.(?P<pat>\d+)"
    r"(?:\.post(?P<post>[1-9]\d*)|rc(?P<rc>\d+))?$"
)
_BREAKING_RE = re.compile(r"^##\s+Breaking\b[^\n]*\n(?P<body>.*?)(?=^#{1,2}\s|\Z)", re.M | re.S)
#: Where a package release's notes live: `docs/release-notes/<tag>.md`, read at the tagged
#: commit (GRPH-2524). A file, not the annotated tag's message: `git tag -a -F notes.md`
#: strips every line that starts with `#` — measured, it deletes the `## Breaking` heading
#: this rule looks for — and a file goes through a PR like the change it describes.
PACKAGE_NOTES_DIR = pathlib.Path("docs/release-notes")
STABILITY_DOC = "docs/stability.md"
#: A markdown link whose target is stability.md, or the repo path written out.
_STABILITY_LINK_RE = re.compile(r"\]\([^)\s]*stability\.md|docs/stability\.md")


def parse_package_tag(raw: str) -> tuple[str, tuple[int, int, int]] | None:
    """`(package, (major, minor, patch))` for a final, an `rcN`, or a `.postN` tag.

    The rc and post suffixes are not part of the numbers. `cli-v1.0.0rc1`,
    `cli-v1.0.0` and `cli-v1.0.0.post1` share a line; `package_rc` and
    `package_post` say which one a tag is. A post is not a major bump.
    """
    m = PACKAGE_TAG_RE.fullmatch((raw or "").strip())
    if not m:
        return None
    return m.group("pkg"), (int(m.group("maj")), int(m.group("min")), int(m.group("pat")))


def package_rc(raw: str) -> int | None:
    """The `rcN` number, or None for a final, a post, or a tag that is not one."""
    m = PACKAGE_TAG_RE.fullmatch((raw or "").strip())
    if not m or m.group("rc") is None:
        return None
    return int(m.group("rc"))


def package_post(raw: str) -> int | None:
    """The `.postN` number, or None when the tag is not a patch."""
    m = PACKAGE_TAG_RE.fullmatch((raw or "").strip())
    if not m or m.group("post") is None:
        return None
    return int(m.group("post"))


def _package_order(tag: str) -> tuple | None:
    """Sort key: every `rcN` before the final of the same `X.Y.Z`, then `.postN`.

    `previous_package_tag` of a final is then its pre-release when one exists,
    and the previous of a post is that final. An rc and its final are not a
    major bump, and neither is a post of the same line.
    """
    m = PACKAGE_TAG_RE.fullmatch((tag or "").strip())
    if not m:
        return None
    numbers = (int(m.group("maj")), int(m.group("min")), int(m.group("pat")))
    rc = m.group("rc")
    post = m.group("post")
    if rc is not None:
        return (*numbers, 0, int(rc), 0)
    return (*numbers, 1, 0, int(post) if post is not None else 0)


#: Beta of a final is `X.Y.Zrc1` (GRPH-P133). Beta of a patch is `X.Y.Z.postN.dev1`:
#: pip installs a post-release by default, so uploading `X.Y.Z.post1` on the first
#: publish would reach Stable. The dev release of that post sorts after the final
#: and before the post, and pip skips it unless pre-releases are allowed. A bare
#: dev, or a pre-release glued onto a post, is neither form and is refused.
_PYPI_RELEASE_RE = re.compile(
    r"^(?P<base>\d+\.\d+\.\d+)"
    r"(?:\.post(?P<post>[1-9]\d*))?"
    r"(?P<pre>(?:a|b|rc)\d+)?"
    r"(?:\.dev(?P<dev>\d+))?$"
)
_PYPI_BETA = {
    "fleet": ("graphban-fleet", pathlib.Path("fleet/pyproject.toml"),
              pathlib.Path("fleet/uv.lock")),
    "cli": ("graphban-cli", pathlib.Path("cli/pyproject.toml"),
            pathlib.Path("cli/uv.lock")),
}


def pypi_beta_version(version: str) -> str:
    """The version a Beta publish uploads.

    Final `X.Y.Z` becomes `X.Y.Zrc1`. A patch `X.Y.Z.postN` becomes
    `X.Y.Z.postN.dev1`. A version that is already that pre-release is unchanged.
    """
    raw = (version or "").strip()
    m = _PYPI_RELEASE_RE.fullmatch(raw)
    bad = (f"{version!r} is not a final X.Y.Z, a PEP 440 pre-release (aN, bN, rcN), "
           "or a patch X.Y.Z.postN. Publish will not upload it.")
    if not m or (m.group("pre") and m.group("post")):
        raise ValueError(bad)
    if m.group("dev"):
        if m.group("post") and not m.group("pre"):
            return raw
        raise ValueError(bad)
    if m.group("pre"):
        return raw
    if m.group("post"):
        return f"{m.group('base')}.post{m.group('post')}.dev1"
    return f"{m.group('base')}rc1"


def _pypi_prerelease(version: str) -> bool:
    m = _PYPI_RELEASE_RE.fullmatch(version or "")
    if not m or (m.group("pre") and m.group("post")):
        return False
    return bool(m.group("pre") or m.group("dev"))


def _version_disagreement(tag: str, want: str, where: str, have: str) -> str:
    return (f"tag {tag} says {want}, {where} says {have}. "
            "Nothing is published: a version on PyPI can never be reused.")


def _read_pyproject_version(repo: pathlib.Path, py_rel: pathlib.Path) -> str:
    try:
        text = (repo / py_rel).read_text(encoding="utf-8")
    except OSError as e:
        raise ValueError(f"could not read {py_rel.as_posix()}: {e}") from e
    found = _PYPROJECT_VER_RE.search(text)
    if not found:
        raise ValueError(f"{py_rel.as_posix()} has no version")
    return found.group(1)


def _write_package_version(repo: pathlib.Path, project: str, py_rel: pathlib.Path,
                           lock_rel: pathlib.Path, new: str) -> list[pathlib.Path]:
    """Write `new` into the package's pyproject and its own lock row. Both, or neither."""
    try:
        py_text = (repo / py_rel).read_text(encoding="utf-8")
        lock_text = (repo / lock_rel).read_text(encoding="utf-8")
    except OSError as e:
        raise ValueError(f"could not read {py_rel.as_posix()}: {e}") from e
    lock_re = re.compile(
        rf'(?<=\[\[package\]\]\nname = "{re.escape(project)}"\nversion = ")([^"]+)')
    py_new, n_py = _PYPROJECT_VER_RE.subn(f'version = "{new}"', py_text, count=1)
    lock_new, n_lock = lock_re.subn(new, lock_text, count=1)
    if n_py != 1 or n_lock != 1:
        missing = py_rel if n_py != 1 else lock_rel
        raise ValueError(f"{missing.as_posix()} has no {project} version to write")
    (repo / py_rel).write_text(py_new, encoding="utf-8")
    (repo / lock_rel).write_text(lock_new, encoding="utf-8")
    written = _PYPROJECT_VER_RE.search((repo / py_rel).read_text(encoding="utf-8"))
    if not written or written.group(1) != new:
        raise ValueError(f"{py_rel.as_posix()} does not read back as {new}")
    return [py_rel, lock_rel]


def apply_pypi_beta(repo: pathlib.Path, tag: str, *, ref: str = "HEAD",
                    git_run=None) -> tuple[str, str, list[pathlib.Path]]:
    """Set the version `uv build` will read for `tag`, in the working tree.

    An `rcN` tag publishes that pre-release. pyproject must already say it, and
    nothing is rewritten. A final tag on its pre-release's commit publishes the
    final: pyproject still says `X.Y.ZrcN`, and this writes `X.Y.Z` from the tag.
    A final tag with no pre-release is not a promotion (GRPH-2626): pyproject must
    say `X.Y.Z`, and this rewrites it to `X.Y.Zrc1` so the final is not uploaded.
    A patch tag is that same shape: pyproject must say `X.Y.Z.postN`, and this
    rewrites the workspace to `X.Y.Z.postN.dev1`. The commit keeps the post.
    Raises ValueError, writing nothing, when the tag and the version disagree.
    """
    info = parse_channel_tag(tag)
    if info is None:
        raise ValueError(
            f"{tag!r} is not a package tag (fleet-vX.Y.Z, cli-vX.Y.Z, rcN, or .postN)")
    package = info["package"]
    final = info["final"]
    project, py_rel, lock_rel = _PYPI_BETA[package]
    have = _read_pyproject_version(repo, py_rel)
    where = py_rel.as_posix()
    if info["rc"] is not None:
        expect = info["version"]
        if have != expect:
            raise ValueError(_version_disagreement(tag, expect, where, have))
        return project, have, []
    promoted = _promoting_rc(repo, tag, ref, git_run=git_run)
    if promoted is not None:
        rc_version = parse_channel_tag(promoted)["version"]
        if have == final:
            return project, final, []
        if have != rc_version:
            raise ValueError(_version_disagreement(tag, rc_version, where, have))
        return project, final, _write_package_version(
            repo, project, py_rel, lock_rel, final)
    if have != final:
        raise ValueError(_version_disagreement(tag, final, where, have))
    beta = pypi_beta_version(have)
    if beta == have or not _pypi_prerelease(beta):
        raise ValueError(f"{have} did not become a pre-release — not publishing")
    written = _write_package_version(repo, project, py_rel, lock_rel, beta)
    readback = _PYPROJECT_VER_RE.search((repo / py_rel).read_text(encoding="utf-8"))
    if not readback or not _pypi_prerelease(readback.group(1)):
        raise ValueError(f"{where} does not read back as {beta}")
    return project, beta, written


def cmd_beta_pypi(repo: pathlib.Path, tag: str, *, ref: str = "HEAD") -> int:
    """What `release-fleet.yml` and `release-cli.yml` run before `uv build`."""
    try:
        project, published, written = apply_pypi_beta(repo, tag, ref=ref)
    except ValueError as e:
        return _fail(str(e))
    info = parse_channel_tag(tag)
    final = info["final"] if info else published
    if package_rc(tag) is not None or published != final:
        print(f"publishing {project} {published} (pre-release of {final}); "
              "not the final version")
    elif written:
        print(f"publishing {project} {published}; version set from the tag {tag}")
    else:
        print(f"publishing {project} {published}")
    for path in written:
        print(f"  {path.as_posix()}")
    return 0


def package_notes_path(tag: str) -> pathlib.Path:
    return PACKAGE_NOTES_DIR / f"{tag}.md"


def read_package_notes(repo: pathlib.Path, tag: str, ref: str, *, git_run=None) -> str | None:
    """`docs/release-notes/<tag>.md` at `ref`. None when that commit has no such file.

    At the commit, not cwd, for the reason `read_stamped_at` is: the notes a release is held
    to are the ones that were merged with it, not an edit made beside the tag.
    """
    run = git_run or git
    proc = run(repo, "show", f"{ref}:{package_notes_path(tag).as_posix()}", check=False)
    return (proc.stdout or "") if proc.returncode == 0 else None


def previous_package_tag(repo: pathlib.Path, tag: str, *, git_run=None) -> str | None:
    """Highest `<package>-v*` tag strictly before `tag`, local or on origin. None: none seen.

    An `rcN` sorts before the final of the same `X.Y.Z`, so the previous tag of a
    promotion is its pre-release. That pair is not a major bump.
    """
    target = _package_order(tag)
    parsed = parse_package_tag(tag)
    if target is None or parsed is None:
        return None
    package = parsed[0]
    run = git_run or git
    names = set((run(repo, "tag", "--list", f"{package}-v*", check=False).stdout or "").split())
    remote = run(repo, "ls-remote", "--tags", "origin", f"{package}-v*", check=False)
    for line in (remote.stdout or "").splitlines():
        if "refs/tags/" in line:
            names.add(line.split("refs/tags/", 1)[1].strip().removesuffix("^{}"))
    earlier = [t for t in names
               if (k := _package_order(t)) is not None
               and (p := parse_package_tag(t)) and p[0] == package and k < target]
    return max(earlier, key=_package_order) if earlier else None


def has_breaking_section(notes: str) -> bool:
    """A `## Breaking` heading with at least one non-blank line before the next heading."""
    m = _BREAKING_RE.search(notes or "")
    return bool(m and m.group("body").strip())


def check_major_bump(tag: str, previous: str | None,
                     notes: str | None) -> tuple[bool, str]:
    """(ok, message). A major bump is held to its release notes (GRPH-2524).

    `notes` is the text of `docs/release-notes/<tag>.md`, or None when there is no such file.

    - Not a major bump over `previous`: passes, notes or not. An `rcN` and the final
      of the same `X.Y.Z` are this case: the rc sorts first, so the promotion is
      compared with its pre-release and not with the older line.
    - A major bump lands on the next `N.0.0` and nowhere else. `0.18.74 -> 2.0.0` is not the
      1.0 cut and `1.4.2 -> 2.1.0` is not 2.0.0; a version on PyPI can never be reused, so the
      number is refused before the upload rather than explained after it.
    - `0.x -> 1.0.0` is the 1.0 cut. It freezes the surface rather than breaking one, so it is
      held to notes that link docs/stability.md, not to `## Breaking`.
    - Every later major needs a `## Breaking` section with something in it.
    - No earlier tag in sight for a 1.x-or-later tag is unmeasured, not a first release.
    """
    parsed = parse_package_tag(tag)
    if parsed is None:
        return False, f"{tag!r} is not a package tag (fleet-vX.Y.Z, cli-vX.Y.Z, or rcN)"
    package, want = parsed
    path = package_notes_path(tag).as_posix()
    prev = parse_package_tag(previous or "")
    if prev is None:
        if want[0] < 1:
            return True, f"{tag}: first {package} tag, no major bump to check"
        return False, (f"{tag}: no earlier {package}-v* tag is visible here or on origin, so "
                       "whether this is a major bump is unmeasured, not no. Run "
                       "`git fetch --tags origin` and check again")
    old = prev[1]
    if want[0] <= old[0]:
        return True, f"{tag}: not a major bump over {previous}"
    nxt = f"{package}-v{old[0] + 1}.0.0"
    if want != (old[0] + 1, 0, 0):
        what = "the 1.0 cut" if old[0] < 1 else "the next major"
        return False, (f"{tag} is a major bump over {previous} but is not {what}, which is "
                       f"{nxt}. Tag {nxt}, or a {old[0]}.x version if nothing breaks")
    where = f"its release notes ({path})" if notes is not None else \
        f"it has no release notes: {path} is not in the tagged commit"
    if old[0] < 1:
        if notes is not None and _STABILITY_LINK_RE.search(notes):
            return True, f"{tag}: the 1.0 cut over {previous}, notes link {STABILITY_DOC}"
        missing = f"{where} do not link {STABILITY_DOC}" if notes is not None else where
        return False, (f"{tag} is the 1.0 cut over {previous} and {missing}. Add {path} "
                       f"with a link to {STABILITY_DOC} (what 1.0 freezes), merge it, then tag")
    if notes is not None and has_breaking_section(notes):
        return True, f"{tag}: major bump over {previous}, notes carry ## Breaking"
    missing = f"{where} have no `## Breaking` section" if notes is not None else where
    return False, (f"{tag} is a major bump over {previous} and {missing}. Add {path} with a "
                   f"`## Breaking` section listing each breaking change ({STABILITY_DOC} says "
                   f"what counts), merge it, then tag — or release a {old[0]}.x version instead")


def cmd_check_major_bump(repo: pathlib.Path, tag: str, *, ref: str = "HEAD",
                         notes_path: str | None = None, git_run=None) -> int:
    """`notes_path` (a file, or `-` for stdin) is for trying notes before they are merged; the
    release workflows pass none and are held to the file in the tagged commit."""
    if notes_path:
        try:
            notes: str | None = sys.stdin.read() if notes_path == "-" else \
                pathlib.Path(notes_path).read_text(encoding="utf-8")
        except OSError as e:
            return _fail(f"could not read release notes {notes_path}: {e}")
    else:
        notes = read_package_notes(repo, tag, ref, git_run=git_run)
    ok, msg = check_major_bump(tag, previous_package_tag(repo, tag, git_run=git_run), notes)
    if not ok:
        return _fail(msg)
    print(msg)
    return 0


def _package_version_texts(repo: pathlib.Path, pyproject: pathlib.Path, lock: pathlib.Path,
                           lock_re: re.Pattern[str], name: str,
                           version: str) -> dict[pathlib.Path, str]:
    """The new texts of a package's pyproject and its uv.lock entry, written by nobody yet."""
    texts: dict[pathlib.Path, str] = {}
    for rel, pat, val in ((pyproject, _PYPROJECT_VER_RE, f'version = "{version}"'),
                          (lock, lock_re, version)):
        try:
            text = (repo / rel).read_text(encoding="utf-8")
        except OSError as e:
            raise ValueError(f"could not read {rel.as_posix()}: {e}") from e
        text, count = pat.subn(val, text, count=1)
        if count != 1:
            raise ValueError(f"{rel.as_posix()} has no {name} version to write")
        texts[rel] = text
    return texts


#: The adapter matrix quotes the fleet version in gbagent's row ("exactly `X.Y.Z`" — gbagent is
#: pinned to the fleet it ships in), and `fleet/tests/test_adapters.py` fails when the row and
#: the package disagree. So the bump writes that row too, and only that row.
FLEET_MATRIX = pathlib.Path("docs/fleet-adapters.md")
_GBAGENT_ROW_RE = re.compile(r"^\| `gbagent` \|.*$", re.M)


def fleet_bump(repo: pathlib.Path, version: str, *, ref: str = "HEAD",
               git_run=None) -> tuple[list[pathlib.Path], str]:
    """Write fleet `version` and the box CalVer it ships with, in one change (GRPH-2526).

    `fleet/pyproject.toml`, `fleet/uv.lock` and gbagent's row in the adapter matrix take the
    version — `X.Y.Z`, or `X.Y.ZrcN` for a Beta cut, which sorts before its final; `RELEASED_WITH` takes the first published CalVer that carries the fleet range's
    backend changes — never moving back, so a range with no backend change keeps what the
    last release required. Raises ValueError, naming why, when no published CalVer carries
    those changes yet, or when `version` is before the one the tree already carries.

    Every new text is worked out before any file is written: a refusal leaves the tree as it
    was, never a version in one file and not the next. The same version again is allowed —
    that is how a stale `RELEASED_WITH` is moved after `check-fleet-tag` refused the tag.
    """
    order = _bump_order(version)
    if order is None:
        raise ValueError(f"{version!r} is not a fleet version (X.Y.Z or X.Y.ZrcN, no prefix)")
    want = order[:3]
    before = fleet_version(repo)
    before_order = _bump_order(before)
    if before_order is not None and order < before_order:
        raise ValueError(f"{version} is before the fleet version in this tree, {before}")
    try:
        carrying, last, rng = carrying_calver(repo, want, ref, git_run=git_run)  # type: ignore[arg-type]
    except RuntimeError as e:
        raise ValueError(str(e)) from e
    if last and not carrying:
        raise ValueError(f"{rng} has backend changes (newest {last[:12]}) that no published "
                         "CalVer contains: publish that CalVer first, then bump fleet "
                         f"(check-fleet-tag fleet-v{version} names it)")
    texts = _package_version_texts(repo, FLEET_PYPROJECT, FLEET_LOCK, _FLEET_LOCK_VER_RE,
                                   "graphban-fleet", version)
    try:
        compat = (repo / SERVER_COMPAT).read_text(encoding="utf-8")
    except OSError as e:
        raise ValueError(f"could not read {SERVER_COMPAT.as_posix()}: {e}") from e
    current = _RELEASED_WITH_RE.search(compat)
    if not current or not parse_calver(current.group(2)):
        raise ValueError(f"{SERVER_COMPAT.as_posix()} has no readable RELEASED_WITH")
    box = max(current.group(2), carrying or current.group(2), key=_calver_key)
    texts[SERVER_COMPAT] = _RELEASED_WITH_RE.sub(
        lambda m: f"{m.group(1)}{box}{m.group(3)}", compat, count=1)
    said = []
    if before and before != version and (repo / FLEET_MATRIX).is_file():
        matrix = (repo / FLEET_MATRIX).read_text(encoding="utf-8")
        row = _GBAGENT_ROW_RE.search(matrix)
        if row and before in row.group(0):
            texts[FLEET_MATRIX] = (matrix[:row.start()] + row.group(0).replace(before, version)
                                   + matrix[row.end():])
        else:
            said.append(f"{FLEET_MATRIX.as_posix()}: gbagent's row does not quote {before}, "
                        "left as it is — check it by hand")
    for rel, text in texts.items():
        (repo / rel).write_text(text, encoding="utf-8")
    why = (f"carries {rng}'s backend changes" if carrying
           else f"no backend change in {rng}; unchanged")
    said.insert(0, f"RELEASED_WITH {box} ({why})")
    return list(texts), "; ".join(said)


#: GRPH-2618. After a fleet tag publishes, one drain host proves a full cycle before the rest
#: upgrade. fleet 0.18.75 went to every drain at once and its cross-project wait pass stalled
#: every `--line` and `--drain` run for hours; one `--line` cycle on one host would have shown
#: `stall … last action: start` in two minutes. docs/releasing.md "Roll out a new gbfleet".
ROLL_OUT_PASS = ("idle", "idle-with-waits", "a seated child")
ROLL_OUT_FAIL = ("stall", "stalled", "server_error", "config")


def roll_out_step(version: str) -> str:
    """The last line `fleet-bump` prints: the canary roll-out of the published version."""
    return (f"Roll out (docs/releasing.md): once graphban-fleet {version} is on PyPI, upgrade ONE "
            f"drain host (the canary), run or wait for one full cycle of a `--line` drain there, "
            f"and pass only on {', '.join(ROLL_OUT_PASS)}; {', '.join(ROLL_OUT_FAIL)} fails it. "
            f"The other hosts wait until the canary passes.")


def tag_step(version: str) -> str:
    """The tag instruction `fleet-bump` prints: the reviewed bump head, not the merge commit.

    GRPH-2667: with drains merging continuously, the squash-merge commit almost always carries
    backend changes newer than the published CalVer, and `check-fleet-tag` refuses a tag on it
    (fleet-v0.18.76 and fleet-v0.18.78rc1 both died there). The bump head was cut right after
    the CalVer published and passes. Promotion is the final tag on that same commit.
    """
    m = _FLEET_VER_RE.fullmatch(version)
    promo = ""
    if m and m.group(4):
        promo = (f" Promotion is the final tag fleet-v{m.group(1)}.{m.group(2)}.{m.group(3)} "
                 f"on that same commit.")
    return (f"Commit, open a PR, merge it to main, then tag the reviewed bump HEAD (the PR "
            f"head commit), not the merge commit: git tag fleet-v{version} <bump-head-sha> "
            f"&& git push origin fleet-v{version}. The merge commit also carries whatever "
            f"backend change merged after the CalVer stamp, which check-fleet-tag refuses; "
            f"the bump head is what passed review.{promo} "
            f"{record_step(f'fleet-v{version}')}")


def cmd_fleet_bump(repo: pathlib.Path, version: str, *, ref: str, git_run=None) -> int:
    version = normalize_tag(version.strip().removeprefix("fleet-v"))
    try:
        written, said = fleet_bump(repo, version, ref=ref, git_run=git_run)
    except ValueError as e:
        return _fail(str(e))
    print(f"graphban-fleet {version}; {said}")
    for rel in written:
        print(f"  {rel.as_posix()}")
    print()
    print(tag_step(version))
    print()
    print(roll_out_step(version))
    return 0


CLI_PYPROJECT = PACKAGE_PYPROJECTS["cli"]
CLI_LOCK = pathlib.Path("cli/uv.lock")
_CLI_LOCK_VER_RE = re.compile(r'(?<=\[\[package\]\]\nname = "graphban-cli"\nversion = ")([^"]+)')


def cli_bump(repo: pathlib.Path, version: str) -> list[pathlib.Path]:
    """Write CLI `version` (`X.Y.Z` or `X.Y.ZrcN`) to `cli/pyproject.toml` and `cli/uv.lock`.

    GRPH-2663: 0.8.45rc1 was cut by editing both by hand. Both texts are worked out before
    either is written, and a version before the tree's is refused, as `fleet_bump` does.
    """
    order = _bump_order(version)
    if order is None:
        raise ValueError(f"{version!r} is not a CLI version (X.Y.Z or X.Y.ZrcN, no prefix)")
    try:
        before = _read_pyproject_version(repo, CLI_PYPROJECT)
    except ValueError:
        before = ""
    before_order = _bump_order(before)
    if before_order is not None and order < before_order:
        raise ValueError(f"{version} is before the CLI version in this tree, {before}")
    texts = _package_version_texts(repo, CLI_PYPROJECT, CLI_LOCK, _CLI_LOCK_VER_RE,
                                   "graphban-cli", version)
    for rel, text in texts.items():
        (repo / rel).write_text(text, encoding="utf-8")
    return list(texts)


def cmd_cli_bump(repo: pathlib.Path, version: str) -> int:
    version = normalize_tag(version.strip().removeprefix("cli-v"))
    try:
        written = cli_bump(repo, version)
    except ValueError as e:
        return _fail(str(e))
    print(f"graphban-cli {version}")
    for rel in written:
        print(f"  {rel.as_posix()}")
    print()
    print(f"Commit, open a PR, merge to main, then: git tag cli-v{version} && "
          f"git push origin cli-v{version}")
    print(record_step(f"cli-v{version}"))
    return 0


# ---- GRPH-2523: `v1-ready` — do the 1.0 exit criteria hold today? ----

#: The quiet period: this many days with no drain stall and no rolled-back or hotfixed release.
QUIET_DAYS = 14
#: A release whose package ships a fix in another release within this window counts as
#: hotfixed (`last_hotfixed_release`).
HOTFIX_WINDOW_SECONDS = 48 * 3600
#: Where every gbfleet drain on this machine writes its `until` output (`service.CONFIG_DIR`).
DRAIN_LOG_DIR = pathlib.Path.home() / ".config" / "gbfleet" / "logs"
#: The `until` exits that are a pass ending in a stall, and only these two:
#: `stall` is the watchdog's exit (no progress for the stall window, `until.py`), the exit every
#: drain took under fleet 0.18.71; `stalled` is a ready item whose delegation stayed refused
#: (GRPH-1643). The fleet's notice classifier (`gbfleet.drain_outcome._STALLED_REASONS`) also
#: calls `stuck`, `review-unsigned`, `review-needs-person` and `adapter-dead` a stalled DRAIN,
#: and those are left out on purpose. They are passes that ran to the end and found nothing
#: they could move: the work waits on a person, on a reviewer, or on a vendor CLI that is
#: gone. A PRD parked on its owner writes `stuck` every cycle (7,663 such summaries on the
#: machine this was written on), so counting them would measure the owner's inbox and no
#: quiet period could ever be met. The defect they can hide, a review the fleet refused, is
#: read where it is recorded: the ledger criterion below names a refused review.
STALL_REASONS = frozenset({"stalled", "stall"})
#: `loop_silent` is the watchdog's word for a drain loop that stopped writing
#: (`service._drain_log`).
STALL_EVENTS = frozenset({"stalled", "loop_silent"})
#: A summary line may carry when it was written. Today's `until` writes none, so a stall with
#: no stamp is dated by its log's last write — the latest it can have happened, which can only
#: make the quiet period shorter, never longer.
_STAMP_KEYS = ("at", "ts", "time", "ended_at", "finished_at")
#: The packages whose releases are watched, and the pathspecs for what a release of each
#: ships. GRPH-P128 takes graphban-fleet and graphban-cli to 1.0; the product keeps its CalVer
#: and its stamps are not releases of either. Tests are left out: a fix that only touches
#: tests changes nothing anybody installed.
PACKAGE_SHIPPED = {"fleet": ("fleet/", ":(exclude)fleet/tests/"),
                   "cli": ("cli/", ":(exclude)cli/tests/")}
#: The maintenance line whose fixes count, and what makes one a drain-stopping defect.
V1_LINE = "GRPH-L1"
_DRAIN_STOP_RE = re.compile(
    r"\bstall(?:s|ed|ing)?\b|drain(?:s)?\s+(?:stop|stops|stopped|halt|halted|hang|hung)"
    r"|stop(?:s|ped)?\s+(?:the\s+|every\s+|a\s+)?drains?"
    r"|refus\w*\s+(?:the\s+|a\s+)?reviews?|reviews?\s+(?:was\s+|is\s+)?refused", re.I)
#: What must be on main for the contract check and the release guardrails to be present.
CONTRACT_TESTS = ("backend/tests/test_mcp_contract_snapshot.py",
                  "fleet/tests/test_contract_snapshot.py",
                  "cli/tests/test_contract_snapshot.py")
GUARDRAIL_RULES = (RULE_ITEMS_DONE, RULE_TAG_FREE, RULE_LOCK)
FLEET_WORKFLOW = pathlib.Path(".github/workflows/release-fleet.yml")
#: The check run whose conclusion is main's verdict: `ci.yml`'s aggregate job.
CI_CHECK_NAME = "ci"


class Criterion:
    """One exit criterion. `met` None is "not measured", which counts as unmet."""

    __slots__ = ("name", "met", "evidence")

    def __init__(self, name: str, met: bool | None, evidence: str):
        self.name, self.met, self.evidence = name, met, evidence

    def line(self) -> str:
        if self.met is None:
            return f"UNMET  {self.name} — not measured: {self.evidence}"
        return f"{'MET  ' if self.met else 'UNMET'}  {self.name} — {self.evidence}"


def _stamp_of(doc: dict) -> float | None:
    for key in _STAMP_KEYS:
        val = doc.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            return float(val)
        if isinstance(val, str) and val.strip():
            try:
                when = dt.datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
            except ValueError:
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=dt.timezone.utc)
            return when.timestamp()
    return None


def _is_stall(doc: dict) -> bool:
    return (str(doc.get("reason") or "") in STALL_REASONS
            or str(doc.get("event") or "") in STALL_EVENTS)


def last_drain_stall(paths: list[pathlib.Path]) -> tuple[float | None, bool, str]:
    """(when, dated, where) of the newest stall across `paths`. Raises OSError on any unread
    log: one log nobody could read is a drain nobody measured.

    `when` None means no log holds a stall. `dated` False means the newest stall carried no
    stamp and `when` is its log's last write.
    """
    best: tuple[float, bool, str] | None = None
    for path in paths:
        mtime = path.stat().st_mtime
        with path.open("rb") as fh:
            for raw in fh:
                if b"stall" not in raw and b"loop_silent" not in raw:
                    continue
                text = raw.decode("utf-8", "replace").strip()
                if not text.startswith("{"):
                    continue
                try:
                    doc = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(doc, dict) or not _is_stall(doc):
                    continue
                stamp = _stamp_of(doc)
                found = (stamp, True, path.name) if stamp is not None else (mtime, False,
                                                                            path.name)
                if best is None or found[0] > best[0]:
                    best = found
    if best is None:
        return None, True, ""
    return best


def drain_logs(log_dir: pathlib.Path, named: list[pathlib.Path] | None = None
               ) -> tuple[list[pathlib.Path] | None, str]:
    """(paths, why). None is "not measured": no log directory, no logs, or a named log missing."""
    if named:
        missing = [str(p) for p in named if not p.is_file()]
        if missing:
            return None, f"drain log {', '.join(missing)} is missing"
        return list(named), ""
    if not log_dir.is_dir():
        return None, f"no drain log directory at {log_dir}"
    paths = sorted(p for p in log_dir.glob("*.log") if not p.name.endswith(".err.log"))
    if not paths:
        return None, f"no drain logs in {log_dir}"
    return paths, ""


def _days(seconds: float) -> float:
    return max(0.0, seconds) / 86400


def check_drain_stalls(paths: list[pathlib.Path] | None, why: str, *, now: float) -> Criterion:
    name = f"no drain stall for {QUIET_DAYS} days"
    if paths is None:
        return Criterion(name, None, why)
    try:
        when, dated, where = last_drain_stall(paths)
    except OSError as e:
        return Criterion(name, None, f"a drain log could not be read ({e})")
    if when is None:
        return Criterion(name, True, f"no pass ended in a stall in {len(paths)} drain log(s)")
    days = _days(now - when)
    stamp = dt.datetime.fromtimestamp(when, dt.timezone.utc).strftime("%Y-%m-%d %H:%MZ")
    how = "" if dated else " (undated stall; its log's last write, the latest it can be)"
    return Criterion(name, days >= QUIET_DAYS,
                     f"{days:.1f} days since the last stall, in {where} at {stamp}{how}; "
                     f"target {QUIET_DAYS}")


def package_release_tags(repo: pathlib.Path, *, git_run=None
                         ) -> dict[str, list[tuple[tuple[int, int, int], str, float]]]:
    """{package: [(version, tag, tagged_at)], lowest version first}. Raises RuntimeError.

    `tagged_at` is when the tag was made (an annotated tag's own date), which is when the
    release went out, not when its bump commit landed.
    """
    run = git_run or git
    tags = run(repo, "for-each-ref", "--format=%(refname:short)\t%(creatordate:unix)",
               "refs/tags", check=False)
    if tags.returncode != 0:
        raise RuntimeError("could not list release tags")
    found: dict[str, list[tuple[tuple[int, int, int], str, float]]] = {}
    for line in (tags.stdout or "").splitlines():
        name, _, when = line.partition("\t")
        parsed = parse_package_tag(name.strip())
        # An rc is the Beta of its final, not a separate Stable release. Counting it
        # would make the promotion look like a hotfix of itself.
        if parsed and package_rc(name.strip()) is None and when.strip().isdigit():
            found.setdefault(parsed[0], []).append((parsed[1], name.strip(), float(when)))
    if not found:
        raise RuntimeError("no fleet-v* or cli-v* release tags in this clone "
                           "(git fetch --tags origin)")
    for rels in found.values():
        rels.sort()
    return found


def last_hotfixed_release(repo: pathlib.Path, *, kinds=server_kinds, git_run=None
                          ) -> tuple[dict | None, int, int]:
    """(newest hotfixed release | None, releases seen, pairs read).

    A package release is hotfixed when the next release of the same package is tagged within
    `HOTFIX_WINDOW_SECONDS` of it and the landings between the two tags that changed what
    the package ships include an item whose ledger kind is `fix`. That is read from what this
    repository writes: landings here are squashes titled `GRPH-N: …`, so no subject says
    "hotfix" or "revert", and the kind is the ledger's.

    A rollback by hand (`uv tool install graphban-fleet==<older>`) writes nothing here. What
    it leaves is the fix release that follows, and that is how it is seen: fleet 0.18.71 was
    rolled back to 0.18.70 and reads as hotfixed by 0.18.72, which landed GRPH-2498 a day
    later. A rolled-back release whose fix takes longer than the window to ship is not seen
    by this criterion; the stall it caused and its open fix are, by the other two.

    The hit is {tag, at, by, by_at, fix, title}. Pairs are read newest release first and the
    read stops at the first hit, so a quiet history costs no ledger reads past it.

    Raises RuntimeError when the tags or a range cannot be read, or when a pair has no fix
    but lands a change whose kind nobody can read (it names no item, or the ledger has no
    such item): unknown is not "not a fix". Raises KindsUnreadable when the ledger is.
    """
    run = git_run or git
    by_package = package_release_tags(repo, git_run=run)
    pairs = []
    for package, rels in by_package.items():
        for (_, tag, at), (_, later, later_at) in zip(rels, rels[1:]):
            if later_at - at <= HOTFIX_WINDOW_SECONDS:
                pairs.append((at, package, tag, later, later_at))
    pairs.sort(reverse=True)
    seen = sum(len(rels) for rels in by_package.values())
    known: dict[str, str] = {}
    for read, (at, package, tag, later, later_at) in enumerate(pairs, 1):
        landings = list_landings(repo, tag, later, git_run=run,
                                 paths=PACKAGE_SHIPPED[package])
        if landings is None:
            raise RuntimeError(f"could not list the changes in {tag}..{later}")
        titled = [(sha, title, item_ids(title)) for sha, _pr, title in landings]
        wanted = [i for _, _, ids in titled for i in ids if i not in known]
        if wanted:
            known.update(kinds(list(dict.fromkeys(wanted))))
        unread = ""
        for sha, title, ids in titled:
            fixes = [i for i in ids if known.get(i) == "fix"]
            if fixes:
                return ({"tag": tag, "at": at, "by": later, "by_at": later_at,
                         "fix": fixes[0], "title": title}, seen, read)
            absent = [i for i in ids if not known.get(i)]
            if absent:
                unread = unread or f"{absent[0]}, which the ledger has no kind for"
            elif not ids and not package_releases(repo, sha, git_run=run):
                unread = unread or f"{title[:80]!r}, which names no item"
        if unread:
            raise RuntimeError(f"{tag}..{later} lands {unread}, so whether {later} is a "
                               "hotfix cannot be read")
    return None, seen, len(pairs)


def check_releases(repo: pathlib.Path, *, now: float, kinds=server_kinds,
                   git_run=None) -> Criterion:
    name = f"no rolled-back or hotfixed release for {QUIET_DAYS} days"
    try:
        hit, seen, read = last_hotfixed_release(repo, kinds=kinds, git_run=git_run)
    except RuntimeError as e:
        return Criterion(name, None, str(e))
    except KindsUnreadable as e:
        return Criterion(name, None, f"the ledger's item kinds could not be read ({e})")
    hours = HOTFIX_WINDOW_SECONDS // 3600
    if hit is None:
        return Criterion(name, True,
                         f"none of {seen} fleet and cli release(s) was followed within {hours} "
                         f"hours by a release of the same package that lands a fix "
                         f"({read} such pair(s) read)")
    days = _days(now - hit["at"])
    after = max(0.0, hit["by_at"] - hit["at"]) / 3600
    what = re.sub(rf"^{re.escape(hit['fix'])}\b[^:]*:\s*", "", hit["title"])
    what = what if len(what) <= 110 else what[:109].rstrip() + "…"
    return Criterion(name, days >= QUIET_DAYS,
                     f"{days:.1f} days since {hit['tag']}, hotfixed {after:.1f} hours later by "
                     f"{hit['by']}, which lands fix {hit['fix']} ({what}); target {QUIET_DAYS}")


def _mcp_call(tool: str, arguments: dict, *, config=server_config, timeout: float = 30,
              missing: str = "raise", attempts: int = 1):
    """Call one MCP tool with the agent key. `missing="absent"` returns None on `not_found`.

    HTTP 401 raises KeyRefused: the key was refused. Every other failure raises
    KindsUnreadable. `GET /api/items/{id}` is not this call — that route rejects the key.
    A timeout is tried `attempts` times (GRPH-2604); any other failure is not retried.
    """
    last: KindsUnreadable | None = None
    for attempt in range(max(1, attempts)):
        try:
            return _mcp_call_once(tool, arguments, config=config, timeout=timeout,
                                  missing=missing)
        except KeyRefused:
            raise
        except KindsUnreadable as exc:
            last = exc
            if not _call_timed_out(exc):
                raise
            if attempt + 1 >= max(1, attempts):
                raise KindsUnreadable(
                    f"{exc}; waited {timeout:g}s on each of {attempt + 1} tries") from exc
    assert last is not None
    raise last


def _mcp_call_once(tool: str, arguments: dict, *, config=server_config, timeout: float = 30,
                   missing: str = "raise"):
    """One MCP round trip. See `_mcp_call` for which failures are retried."""
    url, key = config()
    if not url:
        raise KindsUnreadable("no Graphban URL (set GRAPHBAN_URL or `gban login`)")
    if not key:
        raise KindsUnreadable(no_key_reason())
    base = url[:-4] if url.endswith("/api") else url
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}}).encode()
    req = urllib.request.Request(f"{base}/api/mcp", data=body, method="POST",
                                 headers={"X-API-Key": key, "Accept": "application/json",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            got = json.loads(r.read() or b"{}")
        result = got["result"]
        if result.get("isError"):
            text = str(result["content"][0]["text"])
            structured = result.get("structuredContent")
            err = structured.get("error") if isinstance(structured, dict) else None
            code = err.get("code") if isinstance(err, dict) else None
            if missing == "absent" and (code == "not_found" or text.startswith("not_found:")):
                return None
            raise KindsUnreadable(f"{tool} refused: {text[:200]}")
        return json.loads(result["content"][0]["text"])
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise KeyRefused(f"the key was refused ({base} answered 401 for {tool})") from e
        raise KindsUnreadable(f"{base} answered {e.code} for {tool}") from e
    except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError, TypeError) as e:
        raise KindsUnreadable(f"{base} did not answer {tool} readably: {e}") from e


_OPEN_STATUSES = ("backlog", "next", "in_progress", "review", "blocked")


def ledger_line_fixes(line: str, *, project: str = "", call=_mcp_call) -> list[dict]:
    """Open fix items on `line`: [{id, title, found_during}]. Raises KindsUnreadable.

    `found_during` is the text that says where it was found: the item's found-during link
    and every description line that says "found".
    """
    scope = {"project_id": project} if project else {}
    rows: list[dict] = []
    for status in _OPEN_STATUSES:
        offset = 0
        while True:
            page = call("search_items", {"query": "", "status": status, "fields": "full",
                                         "limit": 100, "offset": offset, **scope})
            got = page.get("results") or []
            rows += [r for r in got if r.get("line_id") == line and r.get("kind") == "fix"]
            if not page.get("has_more") or not got:
                break
            offset += len(got)
    out = []
    for row in rows:
        detail = call("get_item_details", {"id": row["id"]})
        found = [str(ln.get("b") or "") + " " + str(ln.get("reason") or "")
                 for ln in (detail.get("links") or [])
                 if ln.get("type") == "found_during" and ln.get("a") == row["id"]]
        found += [ln for ln in str(detail.get("description") or "").splitlines()
                  if re.search(r"\bfound\b", ln, re.I)]
        out.append({"id": row["id"], "title": str(row.get("title") or ""),
                    "found_during": "\n".join(found)})
    return out


def check_line_fixes(*, line: str = V1_LINE, project: str = "", fixes=None) -> Criterion:
    name = f"no open {line} fix names a drain stop, stall or refused review"
    try:
        rows = fixes(line) if fixes else ledger_line_fixes(line, project=project)
    except KindsUnreadable as e:
        return Criterion(name, None, f"the ledger could not be read ({e})")
    hits = [r["id"] for r in rows
            if _DRAIN_STOP_RE.search(r.get("title") or "")
            or _DRAIN_STOP_RE.search(r.get("found_during") or "")]
    if hits:
        return Criterion(name, False, f"{len(hits)} open: {', '.join(hits)}; target 0")
    return Criterion(name, True, f"0 of {len(rows)} open {line} fix(es); target 0")


def main_check_conclusion(sha: str, *, gh_run=None) -> str:
    """`ci`'s conclusion on `sha` from GitHub, or raises RuntimeError when unreadable."""
    proc = (gh_run or gh)(["api", f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs"
                                  f"?check_name={CI_CHECK_NAME}", "--jq",
                           "[.check_runs[] | {status, conclusion}]"])
    runs = _gh_json(proc)
    if not isinstance(runs, list):
        raise RuntimeError(f"gh could not read the {CI_CHECK_NAME!r} check on {sha[:12]}")
    if not runs:
        raise RuntimeError(f"no {CI_CHECK_NAME!r} check has run on {sha[:12]}")
    run = runs[0]
    if run.get("status") != "completed":
        return str(run.get("status") or "pending")
    return str(run.get("conclusion") or "")


def check_contract_and_guardrails(repo: pathlib.Path, ref: str, *, git_run=None,
                                  conclusion=main_check_conclusion) -> Criterion:
    name = "contract check and release guardrails present and green on main"
    run = git_run or git
    resolved = run(repo, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
    if resolved.returncode != 0 or not (resolved.stdout or "").strip():
        return Criterion(name, None, f"could not resolve {ref}")
    sha = resolved.stdout.strip()
    absent = [p for p in CONTRACT_TESTS
              if run(repo, "cat-file", "-e", f"{sha}:{p}", check=False).returncode != 0]
    rules, where = release_rules(repo, sha, git_run=run)
    if rules is None:
        return Criterion(name, None, f"release rules unreadable — {where}")
    off = [r for r in GUARDRAIL_RULES if not rules[r]]
    wf = run(repo, "show", f"{sha}:{FLEET_WORKFLOW.as_posix()}", check=False)
    if wf.returncode != 0 or "check-fleet-tag" not in (wf.stdout or ""):
        absent.append(f"check-fleet-tag in {FLEET_WORKFLOW.as_posix()}")
    if absent or off:
        said = [f"missing {', '.join(absent)}"] if absent else []
        said += [f"off: {', '.join(off)}"] if off else []
        return Criterion(name, False, f"at {sha[:12]}: " + "; ".join(said))
    try:
        verdict = conclusion(sha)
    except RuntimeError as e:
        return Criterion(name, None, f"present at {sha[:12]}, but {e}")
    return Criterion(name, verdict == "success",
                     f"present at {sha[:12]}; {CI_CHECK_NAME} is {verdict or 'unknown'}")


def v1_ready(repo: pathlib.Path, *, ref: str, now: float, log_dir: pathlib.Path = DRAIN_LOG_DIR,
             named_logs: list[pathlib.Path] | None = None, line: str = V1_LINE,
             project: str = "", git_run=None, fixes=None, kinds=server_kinds,
             conclusion=main_check_conclusion) -> list[Criterion]:
    """Every exit criterion, computed fresh from the logs and the ledger as they stand."""
    paths, why = drain_logs(log_dir, named_logs)
    return [
        check_drain_stalls(paths, why, now=now),
        check_releases(repo, now=now, kinds=kinds, git_run=git_run),
        check_line_fixes(line=line, project=project, fixes=fixes),
        check_contract_and_guardrails(repo, ref, git_run=git_run, conclusion=conclusion),
    ]


def cmd_v1_ready(repo: pathlib.Path, *, ref: str, fetch: bool, now: float, **kw) -> int:
    run = kw.get("git_run") or git
    if fetch:
        fetched = run(repo, "fetch", "--tags", "origin", "main", check=False)
        if fetched.returncode != 0:
            print("v1-ready: could not fetch origin — reading the local clone as it stands",
                  file=sys.stderr)
    criteria = v1_ready(repo, ref=ref, now=now, **kw)
    for c in criteria:
        print(c.line())
    unmet = [c for c in criteria if c.met is not True]
    print()
    if unmet:
        print(f"not ready: {len(unmet)} of {len(criteria)} criteria unmet")
        return 1
    print(f"ready: all {len(criteria)} criteria met")
    return 0


# --- Channels (GRPH-2620) ----------------------------------------------------------------
# Stable + Beta. A Beta box cut is a GitHub Release marked pre-release. Promoting it
# clears that mark and marks the same release latest: the tarball is not rebuilt.
# A Beta fleet or CLI cut is `X.Y.ZrcN`. The final `X.Y.Z` is built from that commit.
# Homebrew's gban formula follows a Stable CLI cut only.

CHANNEL_STABLE = "stable"
CHANNEL_BETA = "beta"
#: The gban formula is a file in this tap, not in this repository. release-cli.yml
#: prints whether a tag should move it and does not commit the formula.
#: docs/releasing.md, "Then Homebrew".
HOMEBREW_TAP = "asc-me/homebrew-tap"
HOMEBREW_FORMULA = "Formula/gban.rb"


def parse_channel_tag(raw: str) -> dict | None:
    """A fleet or CLI tag: final, `rcN`, or `.postN`. None when it is none of those.

    `fleet-v0.18.76rc1` is Beta of `0.18.76`. `fleet-v0.18.76` is the Stable final.
    `fleet-v0.18.76.post1` is a Stable patch. Its Beta build is `0.18.76.post1.dev1`,
    written when the tag is published, not a second tag.
    """
    m = PACKAGE_TAG_RE.fullmatch((raw or "").strip())
    if not m:
        return None
    package = m.group("pkg")
    numbers = (int(m.group("maj")), int(m.group("min")), int(m.group("pat")))
    base = ".".join(str(n) for n in numbers)
    rc = m.group("rc")
    post = m.group("post")
    if rc is not None:
        rc_n: int | None = int(rc)
        post_n: int | None = None
        version, channel, final = f"{base}rc{rc_n}", CHANNEL_BETA, base
    elif post is not None:
        rc_n = None
        post_n = int(post)
        version = f"{base}.post{post_n}"
        channel, final = CHANNEL_STABLE, version
    else:
        rc_n = post_n = None
        version, channel, final = base, CHANNEL_STABLE, base
    return {
        "package": package,
        "tag": f"{package}-v{version}",
        "version": version,
        "final": final,
        "channel": channel,
        "rc": rc_n,
        "post": post_n,
        "numbers": numbers,
    }


def homebrew_follows(tag: str) -> bool:
    """True only for a Stable `gban` (CLI) cut. Beta and fleet do not move the formula."""
    parsed = parse_channel_tag(tag)
    return bool(parsed and parsed["package"] == "cli" and parsed["channel"] == CHANNEL_STABLE)


def _tag_names(repo: pathlib.Path, pattern: str, *, git_run) -> set[str]:
    names = set((git_run(repo, "tag", "--list", pattern, check=False).stdout or "").split())
    remote = git_run(repo, "ls-remote", "--tags", "origin", pattern, check=False)
    if remote.returncode != 0:
        return names
    for line in (remote.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and "refs/tags/" in parts[1]:
            names.add(parts[1].split("refs/tags/", 1)[1].removesuffix("^{}"))
    return names


def _tag_commit(repo: pathlib.Path, tag: str, *, git_run) -> str | None:
    proc = git_run(repo, "rev-parse", "--verify", f"{tag}^{{commit}}", check=False)
    if proc.returncode == 0 and (proc.stdout or "").strip():
        return proc.stdout.strip()
    remote = git_run(repo, "ls-remote", "--tags", "origin", tag, check=False)
    if remote.returncode != 0:
        return None
    peeled = plain = ""
    for line in (remote.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        sha, ref = parts[0], parts[1]
        if ref == f"refs/tags/{tag}^{{}}":
            peeled = sha
        elif ref == f"refs/tags/{tag}":
            plain = sha
    return peeled or plain or None


def _beta_prereleases(repo: pathlib.Path, parsed: dict, *, git_run) -> list[tuple[int, str]]:
    """`(rc number, tag)` for Beta pre-releases of `parsed`'s final version, highest last."""
    prefix = f"{parsed['package']}-v{parsed['final']}rc"
    found = []
    for name in _tag_names(repo, f"{prefix}*", git_run=git_run):
        one = parse_channel_tag(name)
        if (one and one["package"] == parsed["package"] and one["numbers"] == parsed["numbers"]
                and one["rc"] is not None):
            found.append((one["rc"], one["tag"]))
    return sorted(found)


def _promoting_rc(repo: pathlib.Path, tag: str, ref: str, *, git_run=None) -> str | None:
    """The newest Beta tag of `tag`'s final, when `ref` is that tag's commit.

    None when `tag` is itself an rc, when no pre-release exists, or when `ref`
    is a different commit. A version-bump commit is a different commit: the
    final is built from the pre-release's tree, with the version set at build
    time, not from a second commit.
    """
    parsed = parse_channel_tag(tag)
    if parsed is None or parsed["channel"] != CHANNEL_STABLE:
        return None
    run = git_run or git
    rcs = _beta_prereleases(repo, parsed, git_run=run)
    if not rcs:
        return None
    _n, rc_tag = rcs[-1]
    rc_sha = _tag_commit(repo, rc_tag, git_run=run)
    if not rc_sha:
        return None
    resolved = run(repo, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
    if resolved.returncode != 0 or (resolved.stdout or "").strip() != rc_sha:
        return None
    return rc_tag


def check_tag_version(tag: str, have: str, *, rc_version: str | None) -> tuple[bool, str]:
    """Whether the committed pyproject version may be built for `tag`.

    An rc tag agrees only with that rc version. A final agrees with the final
    version, and also with its pre-release's version when `rc_version` is set
    — `ref` is that pre-release's commit, and the build sets the version from
    the tag. `rc_version` None means this is not that commit.
    """
    info = parse_channel_tag(tag)
    if info is None:
        return False, (f"{tag!r} is not a package tag "
                       "(fleet-vX.Y.Z, cli-vX.Y.Z, rcN, or .postN)")
    if info["channel"] == CHANNEL_BETA:
        if have == info["version"]:
            return True, f"{tag}: pyproject {have} agrees"
        return False, _version_disagreement(tag, info["version"], "pyproject", have)
    if have == info["final"]:
        return True, f"{tag}: pyproject {have} agrees"
    if rc_version and have == rc_version:
        return True, (f"{tag}: pyproject {have} is the Beta of this final; "
                      "the build sets the version from the tag")
    return False, _version_disagreement(tag, info["final"], "pyproject", have)


def cmd_check_tag_version(repo: pathlib.Path, tag: str, *, pyproject: str,
                          ref: str = "HEAD", git_run=None) -> int:
    """The agreement step in `release-fleet.yml` and `release-cli.yml`."""
    info = parse_channel_tag(tag)
    if info is None:
        return _fail(f"{tag!r} is not a package tag "
                     "(fleet-vX.Y.Z, cli-vX.Y.Z, rcN, or .postN)")
    path = pathlib.Path(pyproject)
    try:
        have = _read_pyproject_version(repo, path)
    except ValueError as e:
        return _fail(str(e))
    promoted = _promoting_rc(repo, tag, ref, git_run=git_run)
    rc_version = parse_channel_tag(promoted)["version"] if promoted else None
    ok, msg = check_tag_version(tag, have, rc_version=rc_version)
    if not ok:
        return _fail(msg.replace("pyproject", path.as_posix(), 1))
    print(msg.replace("pyproject", path.as_posix(), 1))
    return 0


def cmd_check_promotion(repo: pathlib.Path, tag: str, *, ref: str, git_run=None) -> int:
    """A final fleet or CLI version with a Beta pre-release must be that pre-release's commit.

    An `rc` tag is Beta: promotion publishes the final from this commit, and this command
    does not publish it. A final with no pre-release is not a promotion — it says so,
    which is not the same as claiming the commits match.
    """
    parsed = parse_channel_tag(tag)
    if parsed is None:
        return _fail(f"{tag} is not a fleet or CLI release tag")
    run = git_run or git
    resolved = run(repo, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
    if resolved.returncode != 0 or not (resolved.stdout or "").strip():
        return _fail(f"could not resolve {ref!r}")
    sha = resolved.stdout.strip()
    if parsed["channel"] == CHANNEL_BETA:
        print(f"{tag}: Beta pre-release of {parsed['final']}; "
              f"promotion publishes {parsed['package']}-v{parsed['final']} "
              f"from this commit ({sha[:12]})")
        return 0
    rcs = _beta_prereleases(repo, parsed, git_run=run)
    if not rcs:
        print(f"{tag}: no Beta pre-release of {parsed['final']} — not a promotion")
        return 0
    _n, rc_tag = rcs[-1]
    rc_sha = _tag_commit(repo, rc_tag, git_run=run)
    if not rc_sha:
        return _fail(f"{rc_tag} has no readable commit — not a promotion")
    if rc_sha != sha:
        return _fail(f"{tag} is {sha[:12]}, its Beta pre-release {rc_tag} is {rc_sha[:12]} "
                     "— a final version is built from the pre-release's commit")
    print(f"{tag}: same commit as {rc_tag} ({sha[:12]})")
    return 0


def _homebrew_where() -> str:
    return (f"The formula bump is {HOMEBREW_FORMULA} in {HOMEBREW_TAP}. "
            "release-cli.yml does not edit it.")


def cmd_homebrew_channel(tag: str) -> int:
    """Say whether the gban formula follows this tag. Stable CLI only; anything else does not.

    The formula is not in this repository, so this command gates nothing. It
    names the tap a person updates after a Stable CLI publish.
    """
    parsed = parse_channel_tag(tag)
    if parsed is None or parsed["package"] != "cli":
        print("homebrew_follows=false")
        if parsed is None:
            return _fail(f"{tag} is not a CLI release tag — the gban formula follows Stable only")
        print(f"{tag}: the gban formula follows a Stable CLI cut only")
        print(_homebrew_where())
        return 0
    follows = homebrew_follows(tag)
    print(f"homebrew_follows={'true' if follows else 'false'}")
    if follows:
        print(f"{tag}: Stable — the gban formula follows this version")
    else:
        print(f"{tag}: Beta — the gban formula is not updated")
    print(_homebrew_where())
    return 0


def _release_view(version: str, gh_run) -> dict | None:
    proc = gh_run(["release", "view", version, "--json", "tagName,isDraft,isPrerelease,assets"])
    body = _gh_json(proc)
    return body if isinstance(body, dict) else None


def _asset_digest(view: dict, name: str) -> str:
    for asset in view.get("assets") or []:
        if str(asset.get("name") or "") == name:
            return str(asset.get("digest") or "").strip()
    return ""


def _marked_latest(version: str, gh_run) -> bool | None:
    """True when the release list says this tag is latest and not a pre-release.

    None when the tag is absent from the list: that is unknown, not latest.
    """
    proc = gh_run(["release", "list", "--json", "tagName,isLatest,isPrerelease", "--limit", "100"])
    body = _gh_json(proc)
    if not isinstance(body, list):
        return None
    for row in body:
        if str(row.get("tagName") or "") == version:
            return bool(row.get("isLatest")) and not row.get("isPrerelease")
    return None


def cmd_promote_box(version: str, *, gh_run=None, notes: str | None = None,
                    apply: bool = True) -> int:
    """Clear a Beta box cut's pre-release mark and mark it latest.

    Does not pack and does not upload. The tarball checksum must exist before the
    edit and equal the checksum after it. A cut with no checksum is not promoted.
    A draft is not a Beta cut. After the edit the release is not a pre-release and
    is marked latest.

    `notes`, when given, is the release body written on the edit (who promoted it).
    `apply` False runs only the checks that must hold before an edit. `promote`
    calls this after the soak, the clean cycle and the blocker check. The
    `promote-box` command does not: it has no soak gate, so it refuses.
    """
    run = gh_run or gh
    version = normalize_tag(version)
    if parse_box_version(version) is None:
        return _fail(f"{version} is not a box cut (YYYY.MM.N or YYYY.MM.N.P)")
    want = asset_name(version)
    before = _release_view(version, run)
    if before is None:
        return _fail(f"no GitHub Release {version}")
    if before.get("isDraft"):
        return _fail(f"{version} is a draft — not a Beta cut")
    if not before.get("isPrerelease"):
        return _fail(f"{version} is not a Beta pre-release — nothing to promote")
    digest = _asset_digest(before, want)
    if not digest:
        return _fail(f"{version} has no checksum for {want} — not promoting an unmeasured tarball")
    if not apply:
        return 0
    edit = ["release", "edit", version, "--prerelease=false", "--latest=true"]
    if notes is not None:
        edit.extend(["--notes", notes])
    edited = run(edit)
    if edited.returncode != 0:
        return _fail("gh release edit failed: " + (edited.stderr or edited.stdout or "").strip())
    after = _release_view(version, run)
    if after is None:
        return _fail(f"GitHub Release {version} was not readable after promotion")
    after_digest = _asset_digest(after, want)
    if not after_digest or after_digest != digest:
        shown = after_digest or "unmeasured"
        return _fail(f"promoted {version} tarball checksum {digest} became {shown} "
                     "— promotion rebuilds nothing")
    if after.get("isPrerelease"):
        return _fail(f"{version} is still a pre-release")
    if _marked_latest(version, run) is not True:
        return _fail(f"{version} is not the latest Stable release after promotion")
    print(f"promoted {version} to Stable; {want} checksum {digest} unchanged")
    return 0


def promote_target(version: str) -> tuple[str, str, str]:
    """`(kind, tag, ran)` for `promote <version>`.

    A box cut is a CalVer, including a patch `YYYY.MM.N.P`. `ran` is that exact string:
    a cycle counts only when its box version is that string. A fleet or CLI cut is
    `fleet-vX.Y.Z` / `cli-vX.Y.Z`, or a patch `fleet-vX.Y.Z.postN`. `ran` is the Beta
    build hosts ran: `X.Y.Zrc1` for a final, `X.Y.Z.postN.dev1` for a patch.
    """
    raw = (version or "").strip()
    box = parse_box_version(normalize_tag(raw))
    if box is not None:
        tag = format_box_version(*box)
        return "box", tag, tag
    info = parse_channel_tag(raw)
    if info is None:
        raise ValueError(
            f"{version!r} is not a box cut (YYYY.MM.N or YYYY.MM.N.P) or a package tag "
            "(fleet-vX.Y.Z, cli-vX.Y.Z, rcN, or .postN)")
    uploaded = info["version"] if info["rc"] is not None else info["final"]
    return info["package"], raw, pypi_beta_version(uploaded)


def _stable_version_of(ran: str) -> str:
    """The Stable number a Beta build `ran` promotes to."""
    if ran.endswith(".dev1"):
        return ran[: -len(".dev1")]
    if ran.endswith("rc1"):
        return ran[:-3]
    return ran


def blocker_tags(tag: str, ran: str, kind: str) -> list[str]:
    """Tags that mark an open item as a blocker for this cut.

    The tag is `blocker:<version>`. The cut's own name counts, and so does the exact
    version a cycle ran (`X.Y.Zrc1`) and, for a package, the final `X.Y.Z`. A tag for
    another version does not.
    """
    tags = [f"blocker:{tag}", f"blocker:{ran}"]
    if kind in ("fleet", "cli"):
        tags.append(f"blocker:{_stable_version_of(ran)}")
    out: list[str] = []
    for tag_name in tags:
        if tag_name not in out:
            out.append(tag_name)
    return out


def _epoch(raw: object) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        stamp = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=dt.timezone.utc)
    return stamp.timestamp()


def named_patch(version: str) -> bool:
    """True when the version string is a patch: box `YYYY.MM.N.P` or `X.Y.Z.postN`.

    The Beta build `X.Y.Z.postN.dev1` is not itself the patch name. The tag and the
    promoted number are.
    """
    raw = (version or "").strip()
    box = parse_box_version(normalize_tag(raw))
    if box is not None and box[3] >= 1:
        return True
    info = parse_channel_tag(raw)
    if info is not None and info["post"] is not None:
        return True
    matched = _PYPI_RELEASE_RE.fullmatch(raw)
    return bool(matched and matched.group("post") and not matched.group("pre")
                and not matched.group("dev"))


def uses_patch_soak(version: str, on_main: bool | None) -> bool | None:
    """Whether `promote` uses `release.patch_soak_hours`.

    A named patch takes the shorter soak even when git cannot see ancestry: the
    suffix is the decision. Anything else is a patch only when the commit is not
    on `origin/main`. None when ancestry was unreadable and the version does not
    name a patch — an unread commit does not get the shorter clock.
    """
    if named_patch(version):
        return True
    if on_main is None:
        return None
    return not on_main


def commit_on_main(repo: pathlib.Path, sha: str, *, git_run=None) -> bool | None:
    """True when `sha` is contained in `origin/main`. None when git could not say.

    None is not "a patch": a patch uses the shorter soak, and an unread ancestry would
    take that shorter clock without anyone deciding it was a patch.
    """
    run = git_run or git
    proc = run(repo, "merge-base", "--is-ancestor", sha, "origin/main", check=False)
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    return None


def _cycle_matches(cycle: object, *, kind: str, ran: str) -> bool:
    if not isinstance(cycle, dict):
        return False
    if str(cycle.get("channel") or "") != "beta":
        return False
    field = {"box": "box_version", "fleet": "fleet_version", "cli": "cli_version"}[kind]
    return str(cycle.get(field) or "") == ran


def promotion_failures(*, version: str, kind: str, ran: str, on_main: bool | None,
                       published_at: float | None, now: float, rules: dict,
                       cycles: list, blockers: list, override: str) -> list[str]:
    """The checks `promote` names when it refuses. Empty means they passed.

    `override` (a non-empty reason) skips the soak and the cycle check and nothing else.
    An open blocker still refuses. `on_main is None` refuses before the shorter patch
    soak can apply.
    """
    failed: list[str] = []
    patch = uses_patch_soak(version, on_main)
    if patch is None:
        failed.append(f"cannot tell whether {version} is a cut from main — not promoting")
        return failed
    reason = (override or "").strip()
    asked = bool(override)
    if asked and not reason:
        failed.append("override needs a reason")
        reason = ""
    if not reason:
        rule = RULE_PATCH_SOAK if patch else RULE_BETA_SOAK
        hours = int(rules[rule])
        if published_at is None:
            failed.append(f"soak: cannot read when {version} reached Beta — not promoting")
        else:
            age_h = (now - published_at) / 3600
            if age_h < hours:
                failed.append(
                    f"soak: {version} has been on Beta for {age_h:.1f}h, "
                    f"shorter than {rule} ({hours}h)")
        ran_here = [c for c in cycles if _cycle_matches(c, kind=kind, ran=ran)]
        if not ran_here:
            failed.append(f"cycle: no Beta host has run {version}")
        elif not any(isinstance(c, dict) and c.get("stalled") is False for c in ran_here):
            failed.append(f"cycle: no clean drain cycle of {version} on a Beta host")
    if blockers:
        ids = ", ".join(str(b.get("id") or "") for b in blockers if isinstance(b, dict))
        failed.append(f"blocker: open blocker item(s) for {version}: {ids}")
    return failed


def promotion_note(holder: str, when: str, override: str) -> str:
    lines = [f"Promoted by {holder} at {when}."]
    reason = (override or "").strip()
    if reason:
        lines.append(f"Override: {reason}")
    return "\n".join(lines)


def ledger_cycles(*, config=server_config, timeout: float = 30) -> dict:
    """Finished drain cycles from the ledger this key already reads.

    `governed` is the server's mark that it looked. A reply without it is unreadable,
    not an empty list of cycles.
    """
    url, key = config()
    if not url:
        raise KindsUnreadable("no Graphban URL (set GRAPHBAN_URL or `gban login`)")
    if not key:
        raise KindsUnreadable(no_key_reason())
    base = url[:-4] if url.endswith("/api") else url
    req = urllib.request.Request(
        f"{base}/api/fleet/drain-cycles", method="GET",
        headers={"X-API-Key": key, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise KeyRefused("the key was refused "
                             f"({base} answered 401 for drain cycles)") from exc
        raise KindsUnreadable(f"{base} answered {exc.code} for drain cycles") from exc
    except (urllib.error.URLError, OSError, ValueError, TypeError) as exc:
        raise KindsUnreadable(f"{base} did not answer drain cycles readably: {exc}") from exc
    if not isinstance(body, dict):
        raise KindsUnreadable("drain cycles reply was not an object")
    return body


def ledger_blockers(tags: list[str], *, call=_mcp_call) -> list[dict]:
    """Open items carrying any `blocker:<version>` tag for this cut. Raises KindsUnreadable.

    Closed items are not asked. A blocker closed without a code change is not open, so
    the cut's earlier clean cycle still counts. A fix that changed code is a new cut,
    and that cut's own tag is what a later promote reads.
    """
    found: dict[str, dict] = {}
    for tag in tags:
        for status in _OPEN_STATUSES:
            offset = 0
            while True:
                page = call("search_items", {"query": "", "status": status, "tags": [tag],
                                              "fields": "lean", "limit": 100, "offset": offset})
                got = page.get("results") or []
                for row in got:
                    if isinstance(row, dict) and row.get("id"):
                        found[str(row["id"])] = row
                if not page.get("has_more") or not got:
                    break
                offset += len(got)
    return list(found.values())


def publish_final_package(repo: pathlib.Path, sha: str, package: str, version: str) -> int:
    """Upload the final `X.Y.Z` of `package` from `sha`. Does not rewrite it to `rc1`.

    A detached worktree, so the checkout promote was run from stays on its branch. The
    version in that commit has to already be the final number: a tree that says `rc1`
    is still the Beta publish, and uploading it again is not a promotion.
    """
    import shutil
    import tempfile

    _project, py_rel, _lock = _PYPI_BETA[package]
    dest = pathlib.Path(tempfile.mkdtemp(prefix="gb-promote-"))
    try:
        added = git(repo, "worktree", "add", "--detach", str(dest), sha, check=False)
        if added.returncode != 0:
            return _fail("could not check out "
                         f"{sha[:12]} to publish {version}: "
                         + (added.stderr or added.stdout).strip())
        try:
            text = (dest / py_rel).read_text(encoding="utf-8")
        except OSError as exc:
            return _fail(f"could not read {py_rel.as_posix()} at {sha[:12]}: {exc}")
        found = _PYPROJECT_VER_RE.search(text)
        have = found.group(1) if found else ""
        if have != version or _pypi_prerelease(have):
            return _fail(f"{py_rel.as_posix()} at {sha[:12]} says {have or '(empty)'}, "
                         f"not the final {version} — not publishing")
        built = subprocess.run(
            ["uv", "build", "--out-dir", str(dest / "dist"), str(dest / py_rel.parent)],
            capture_output=True, text=True)
        if built.returncode != 0:
            return _fail("uv build failed: " + (built.stderr or built.stdout).strip())
        published = subprocess.run(
            ["uv", "publish", str(dest / "dist")], capture_output=True, text=True)
        if published.returncode != 0:
            return _fail("uv publish failed: " + (published.stderr or published.stdout).strip())
    finally:
        git(repo, "worktree", "remove", "--force", str(dest), check=False)
        shutil.rmtree(dest, ignore_errors=True)
    print(f"published {package} {version} from {sha[:12]}")
    return 0


def _stable_tip(repo: pathlib.Path, git_run) -> tuple[str | None, str]:
    """The commit `refs/heads/stable` on origin points at.

    `(None, "")` means the branch is not there yet — a missing ref, not a failed read.
    `(None, reason)` means the read failed or the answer was not a commit, and a move
    must stop: an unread tip is not "stable has no patches".
    """
    proc = git_run(repo, "ls-remote", "origin", "refs/heads/stable", check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "ls-remote failed").strip()
        return None, f"could not read origin/stable — not moving it: {detail}"
    lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        return None, ""
    sha, sep, name = lines[0].partition("\t")
    sha = sha.strip().lower()
    if (len(lines) != 1 or not sep or name.strip() != "refs/heads/stable"
            or len(sha) != 40 or any(c not in "0123456789abcdef" for c in sha)):
        return None, ("origin/stable answered unreadable — not moving it: "
                      + lines[0][:120])
    return sha, ""


def _is_patch_stamp_message(message: str) -> bool:
    """True when `message` is exactly `commit_message` for a patch version.

    The patch number, the previous cut and the fleet note are read back out of
    the text and checked by calling `commit_message` again. A subject that only
    starts with `Stamp patch`, or a product-cut message, is not one.
    """
    text = (message or "").strip()
    subject, sep, rest = text.partition("\n")
    if not sep:
        return False
    matched = re.fullmatch(r"Stamp patch (\d{4}\.\d{2}\.\d+\.\d+)", subject.strip())
    if not matched:
        return False
    version = matched.group(1)
    box = parse_box_version(version)
    if box is None or box[3] < 1:
        return False
    body = rest.strip()
    base = format_box_version(box[0], box[1], box[2])
    untouched = " Fleet is versioned separately and is untouched by this stamp."
    stays = " Fleet stays "
    if body.endswith(untouched):
        fleet = ""
        head = body[:-len(untouched)]
    else:
        at = body.rfind(stays)
        if at < 0 or not body.endswith("."):
            return False
        fleet = body[at + len(stays):-1]
        if not fleet or "\n" in fleet:
            return False
        head = body[:at]
    prefix = f"Patch {box[3]} of {base}, cut from stable, so a box still on "
    suffix = " can Install from Settings. git_sha remains identity."
    if not head.startswith(prefix) or not head.endswith(suffix):
        return False
    previous = head[len(prefix):-len(suffix)]
    if not previous:
        return False
    return commit_message(version, previous, fleet).strip() == text


def _show_text(repo: pathlib.Path, git_run, spec: str) -> str | None:
    """Blob text at `spec` (`commit:path`). `None` is an unreadable blob."""
    proc = git_run(repo, "show", spec, check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout or ""


def _is_version_restamp(repo: pathlib.Path, commit: str, git_run) -> bool:
    """A pure re-stamp of a patch version, so the cut does not have to contain it.

    Both have to hold. Every changed path is one `stamp()` writes, and applying
    that function's own substitutions for the version read at `commit` to each
    version file at `commit^` reproduces the commit's files. The version is a
    patch (`box[3] >= 1`) and it is after the parent's. A dependency bump
    touches these paths and changes other lines, so it stays a patch the reset
    must keep. `commit_message` is not a signal: a matching message used to
    drop a commit that also carried a fix. An unreadable commit is not a
    restamp, because dropping it would reset past a fix the read did not show.
    """
    listed = git_run(
        repo, "diff-tree", "--no-commit-id", "--name-only", "-r", commit, check=False)
    if listed.returncode != 0:
        return False
    paths = [line.strip() for line in (listed.stdout or "").splitlines() if line.strip()]
    allowed = {path.as_posix() for path in STAMP_PATHS}
    if not paths or not set(paths) <= allowed:
        return False
    version = read_stamped_at(repo, commit, git_run=git_run)
    parent_version = read_stamped_at(repo, f"{commit}^", git_run=git_run)
    parsed = parse_box_version(version)
    previous = parse_box_version(parent_version)
    if parsed is None or previous is None or parsed[3] < 1 or parsed <= previous:
        return False
    for rel in STAMP_PATHS:
        before = _show_text(repo, git_run, f"{commit}^:{rel.as_posix()}")
        after = _show_text(repo, git_run, f"{commit}:{rel.as_posix()}")
        if before is None or after is None:
            return False
        rewritten = _text_after_stamp(rel, before, version)
        if rewritten is None or rewritten != after:
            return False
    return True


def _patches_not_in_cut(repo: pathlib.Path, tip: str, sha: str,
                        git_run) -> tuple[list[str] | None, str]:
    """Commits reachable from `tip` whose patch is not in the promoted cut `sha`.

    `git cherry <sha> <tip>` marks an equivalent patch `-` and a patch that cut does
    not have `+`. The upstream is `sha`, not `origin/main`: a fix can merge to main
    after the cut and be cherry-picked onto stable, and current main then contains
    the patch while `sha` does not. Resetting stable onto that cut would drop the
    backport. A `+` commit that only re-stamps the release version is left out: the
    box patch flow writes that commit on `stable` (`cmd_patch --stamp`), and main's
    next cut stamps a different version, so cherry always marks it `+`. Empty means
    every remaining stable-only commit is already in the cut, which is what a reset
    is allowed to drop. `None` means cherry did not answer: that is not "all in the
    cut".
    """
    proc = git_run(repo, "cherry", sha, tip, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "git cherry failed").strip()
        return None, ("could not tell whether origin/stable's patches are in "
                      f"{sha[:12]} — not resetting: {detail}")
    missing: list[str] = []
    for line in (proc.stdout or "").splitlines():
        text = line.strip()
        if not text:
            continue
        mark, sep, rest = text.partition(" ")
        commit = rest.split()[0] if rest.strip() else ""
        if mark not in ("+", "-") or not sep or not commit:
            return None, ("could not tell whether origin/stable's patches are in "
                          f"{sha[:12]} — not resetting: {text[:120]}")
        if mark == "+" and not _is_version_restamp(repo, commit, git_run):
            missing.append(commit)
    return missing, ""


def _move_stable(repo: pathlib.Path, sha: str, *, dry_run: bool, git_run) -> int:
    """Point `refs/heads/stable` at `sha`, which is a cut from `main`.

    No branch yet, or one with no commits of its own, is a fast-forward (or the push
    that creates it). A branch that has its own commits is reset to `sha` only after
    `git cherry` says each of those patches is already in `sha` — a cherry-pick back
    onto stable does not share the main commit's id, and dropping one the promoted
    commit does not have would lose the fix. A commit that only re-stamps the
    version files is not one of those patches. Current `origin/main` is the wrong
    upstream for that question: the fix can land there after the cut. The reset is
    `--force-with-lease` on the tip just read, so a stable that moved in between is
    left where it is.

    This updates the ref. It does not change branch protection, and it does not tell a
    drain to build on `stable`: drains keep cutting from the remote's default branch.
    """
    tip, unread = _stable_tip(repo, git_run)
    if unread:
        return _fail(unread)
    short = sha[:12]
    action = "create"
    if tip == sha:
        print(f"stable already at {short}")
        return 0
    if tip is not None:
        fetched = git_run(
            repo, "fetch", "origin",
            "refs/heads/stable:refs/remotes/origin/stable", check=False)
        if fetched.returncode != 0:
            detail = (fetched.stderr or fetched.stdout or "fetch failed").strip()
            return _fail(f"could not fetch origin/stable — not moving it: {detail}")
        ancestor = git_run(repo, "merge-base", "--is-ancestor", tip, sha, check=False)
        if ancestor.returncode == 0:
            action = "fast-forward"
        elif ancestor.returncode != 1:
            detail = (ancestor.stderr or ancestor.stdout or "merge-base failed").strip()
            return _fail("could not tell whether origin/stable fast-forwards to "
                         f"{short} — not moving it: {detail}")
        else:
            missing, unread_patches = _patches_not_in_cut(repo, tip, sha, git_run)
            if unread_patches:
                return _fail(unread_patches)
            if missing:
                shown = ", ".join(commit[:12] for commit in missing)
                return _fail(f"stable has {shown} which is not in {short} — not resetting")
            action = "reset"
    if dry_run:
        if action == "reset":
            print(f"would reset stable to {short} (its patches are in the cut)")
        else:
            print(f"would move stable to {short}")
        return 0
    if action == "reset":
        pushed = git_run(
            repo, "push", f"--force-with-lease=refs/heads/stable:{tip}",
            "origin", f"{sha}:refs/heads/stable", check=False)
    else:
        pushed = git_run(repo, "push", "origin", f"{sha}:refs/heads/stable", check=False)
    if pushed.returncode != 0:
        return _fail("stable did not move to "
                     f"{short}: {(pushed.stderr or pushed.stdout).strip()}")
    if action == "reset":
        print(f"reset stable to {short} (its patches are in the cut)")
    else:
        print(f"moved stable to {short}")
    return 0


def box_order_failure(tag: str, required: str | None, *, gh_run,
                      promoted: frozenset[str] = frozenset()) -> str:
    """Why a fleet or CLI cut `tag` cannot reach Stable before its box, or "".

    `required` is `RELEASED_WITH` at the cut's commit (`released_with_at`): "" when
    the file is not there (a fleet older than the check), None when it is there and
    unreadable. A gbfleet refuses every box older than that CalVer, so Stable would
    hold a fleet that refuses every Stable box until that CalVer is promoted. The box
    is on Stable when its release is neither a draft nor a pre-release, or when it is
    in `promoted` (promoted earlier in this same `promote` call). `--override` does
    not reach this: it covers the soak and the cycle check only (GRPH-P133).
    """
    if required == "":
        return ""
    if required is None:
        return (f"box first: {SERVER_COMPAT.as_posix()} at {tag} has no readable "
                "RELEASED_WITH — cannot tell which box it needs; not promoting")
    if required in promoted:
        return ""
    proc = gh_run(["release", "view", required, "--json", "tagName,isDraft,isPrerelease"])
    view = _gh_json(proc) if proc.returncode == 0 else None
    draft = view.get("isDraft") if isinstance(view, dict) else None
    pre = view.get("isPrerelease") if isinstance(view, dict) else None
    if not isinstance(draft, bool) or not isinstance(pre, bool):
        return (f"box first: {tag} needs box {required} (its RELEASED_WITH), and GitHub "
                f"did not say whether {required} is on Stable — not promoting")
    if draft or pre:
        return (f"box first: {tag} needs box {required} (its RELEASED_WITH), which is "
                f"not on Stable yet — a Stable fleet would refuse every Stable box. "
                f"Promote {required} first, or both in one call: "
                f"`promote {required} {tag}`")
    return ""


def cmd_promote(repo: pathlib.Path, version: str, *, override: str = "", dry_run: bool = False,
                fetch: bool = True, now: float | None = None, git_run=None, gh_run=gh,
                cycles=None, blockers=None, holder: str | None = None,
                publish_final=None, promoted_boxes: frozenset[str] = frozenset()) -> int:
    """Promote a Beta cut that has soaked, or refuse and name every check that failed.

    A box cut loses its pre-release mark and becomes `/releases/latest`. A fleet or CLI
    cut publishes the final `X.Y.Z` from the same commit the pre-release was built from.
    A cut from `main` also moves `stable` to that commit: a fast-forward when `stable`
    has no patches of its own, otherwise a reset once those patches are in that
    commit. A patch the commit does not contain refuses and leaves `stable` where it
    is, including a backport of a fix that landed on `main` only after the cut.
    `--override` skips the soak and the clean-cycle check, never an open blocker, and
    the reason is written on the release with who promoted it. Drains are not retargeted;
    they keep building on the remote's default branch. A fleet or CLI cut whose
    `RELEASED_WITH` box is not on Stable is refused, override or not
    (`box_order_failure`); `promoted_boxes` names boxes this same call already
    promoted.
    """
    run = git_run or git
    try:
        kind, tag, ran = promote_target(version)
    except ValueError as exc:
        return _fail(str(exc))
    if fetch:
        fetched = run(repo, "fetch", "origin", "main", check=False)
        if fetched.returncode != 0:
            return _fail("could not fetch origin/main — promote reads the remote tag, "
                         "not this working tree")
        fetched_tag = run(repo, "fetch", "origin",
                          f"refs/tags/{tag}:refs/tags/{tag}", check=False)
        if fetched_tag.returncode != 0:
            return _fail(f"could not fetch {tag} from origin")
    sha = remote_tag_commit(repo, tag, git_run=run)
    if not sha:
        return _fail(f"tag {tag} is not on origin — not promoting")
    rules, where = release_rules(repo, sha, git_run=run)
    if rules is None:
        return _fail(f"release rules: unreadable — {where}. Not promoting")
    on_main = commit_on_main(repo, sha, git_run=run)
    patch = uses_patch_soak(tag, on_main)
    published_at: float | None = None
    release_body = ""
    if kind == "box":
        view_proc = gh_run(["release", "view", tag,
                            "--json", "tagName,isDraft,isPrerelease,createdAt,body"])
        view = _gh_json(view_proc) if view_proc.returncode == 0 else None
        if not isinstance(view, dict):
            return _fail(f"could not read the GitHub release {tag} — not promoting")
        channel = release_channel(view)
        if channel == "unreadable":
            return _fail(f"{tag}: GitHub did not say whether this release is a "
                         "pre-release — not promoting")
        if channel != "beta":
            return _fail(f"{tag} is not a Beta pre-release — not promoting")
        published_at = _epoch(view.get("createdAt"))
        release_body = str(view.get("body") or "")
    else:
        stamped = run(repo, "for-each-ref", "--format=%(creatordate:unix)",
                      f"refs/tags/{tag}", check=False)
        text = (stamped.stdout or "").strip().splitlines()
        if stamped.returncode == 0 and text and text[0].isdigit():
            published_at = float(text[0])
    try:
        cycle_body = cycles() if cycles else ledger_cycles()
    except KindsUnreadable as exc:
        return _fail(f"the ledger could not be read ({exc}) — not promoting")
    if (not isinstance(cycle_body, dict) or cycle_body.get("governed") is not True
            or not isinstance(cycle_body.get("cycles"), list)):
        return _fail("drain cycles were not read — not promoting")
    tags = blocker_tags(tag, ran, kind)
    try:
        open_blockers = blockers(tags) if blockers else ledger_blockers(tags)
    except KindsUnreadable as exc:
        return _fail(f"blocker: the ledger could not be read ({exc}) — not promoting")
    if not isinstance(open_blockers, list):
        return _fail("blocker: the ledger did not return a list — not promoting")
    moment = time.time() if now is None else now
    failed = promotion_failures(
        version=tag, kind=kind, ran=ran, on_main=on_main, published_at=published_at,
        now=moment, rules=rules, cycles=cycle_body["cycles"], blockers=open_blockers,
        override=override)
    if kind != "box":
        order = box_order_failure(tag, released_with_at(repo, sha, git_run=run),
                                  gh_run=gh_run, promoted=promoted_boxes)
        if order:
            failed.append(order)
    if failed:
        return _fail("; ".join(failed))
    who = holder or default_holder()
    when = dt.datetime.fromtimestamp(moment, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    note = promotion_note(who, when, override)
    if (override or "").strip():
        print(f"promote {tag}: override skips the soak and the cycle check "
              f"({override.strip()})")
    else:
        rule = RULE_PATCH_SOAK if patch else RULE_BETA_SOAK
        print(f"promote {tag}: soak {rules[rule]}h met ({where})")
        print(f"promote {tag}: clean cycle of {ran} on a Beta host")
    print(f"promote {tag}: no open blocker")
    if kind != "box":
        print(f"promote {tag}: the box its RELEASED_WITH names is on Stable")
    if kind == "box":
        body = (release_body.rstrip() + "\n\n" + note).strip() + "\n"
        # The soak already passed. The box edit still has to keep the tarball: a
        # checksum before the edit, the same checksum after it, not a draft, and
        # afterwards not a pre-release and marked latest. A dry run stops before
        # the edit, so it can only make the checks that do not change the release.
        promoted = cmd_promote_box(tag, gh_run=gh_run, notes=body, apply=not dry_run)
        if promoted != 0:
            return promoted
        if dry_run:
            print(f"would clear the pre-release mark on {tag} and mark it latest")
            print(f"would record: {note}")
            if on_main and not patch:
                return _move_stable(repo, sha, dry_run=True, git_run=run)
            return 0
        print(f"promoted {tag} at {sha[:12]} — pre-release mark cleared, marked latest")
        print(note)
        if on_main and not patch:
            return _move_stable(repo, sha, dry_run=False, git_run=run)
        return 0
    project_name = _PYPI_BETA[kind][0]
    if dry_run:
        print(f"would publish {project_name} {tag.split('-v', 1)[-1]} from {sha[:12]} "
              f"(not {ran})")
        print(f"would record: {note}")
        if on_main and not patch:
            return _move_stable(repo, sha, dry_run=True, git_run=run)
        return 0
    final = tag.split("-v", 1)[-1]
    upload = publish_final or publish_final_package
    uploaded = upload(repo, sha, kind, final)
    if uploaded != 0:
        return uploaded if uploaded else _fail(f"did not publish {project_name} {final}")
    record = gh_run(["release", "create", tag, "--target", sha, "--latest=false",
                     "--title", tag, "--notes", note + "\n"])
    if record.returncode != 0:
        edited = gh_run(["release", "edit", tag, "--latest=false", "--prerelease=false",
                         "--notes", note + "\n"])
        if edited.returncode != 0:
            return _fail(f"published {project_name} {final}, but the promotion record "
                         "did not land: " + (edited.stderr or edited.stdout or
                                              record.stderr or record.stdout).strip())
    print(note)
    if on_main and not patch:
        return _move_stable(repo, sha, dry_run=False, git_run=run)
    return 0


def promote_order(versions: list[str]) -> list[str]:
    """Box cuts first, then fleet and CLI, each group in the order given.

    A fleet or CLI cut needs its `RELEASED_WITH` box on Stable, so `promote <box>
    <fleet>` and `promote <fleet> <box>` both promote the box first.
    """
    boxes, rest = [], []
    for v in versions:
        (boxes if parse_box_version(normalize_tag((v or "").strip())) else rest).append(v)
    return boxes + rest


def cmd_promote_many(repo: pathlib.Path, versions: list[str], **kw) -> int:
    """Promote each version, boxes first; stop at the first refusal.

    A box promoted here counts as on Stable for a fleet or CLI cut later in the same
    call (a dry run counts what it would promote).
    """
    promoted: set[str] = set()
    for v in promote_order(versions):
        rc = cmd_promote(repo, v, promoted_boxes=frozenset(promoted), **kw)
        if rc != 0:
            return rc
        box = parse_box_version(normalize_tag(v.strip()))
        if box is not None:
            promoted.add(format_box_version(*box))
    return 0


def next_box_patch(current: str, tags: set[str]) -> str:
    """The next `YYYY.MM.N.P` of the stable line `current` is stamped with."""
    box = parse_box_version(current)
    if box is None or current in PLACEHOLDERS:
        raise ValueError(
            f"{current or 'empty'} is not a box cut to patch "
            "(origin/stable must be stamped YYYY.MM.N)")
    year, month, n, patch = box
    used = [patch]
    for tag in tags:
        one = parse_box_version(tag)
        if one and one[:3] == (year, month, n):
            used.append(one[3])
    return format_box_version(year, month, n, max(used) + 1)


def next_package_patch(current: str, tags: set[str], package: str) -> str:
    """The next `X.Y.Z.postN` of the stable `package` version `current`."""
    matched = _PYPI_RELEASE_RE.fullmatch((current or "").strip())
    if not matched or matched.group("pre") or matched.group("dev"):
        raise ValueError(
            f"{current or 'empty'} is not a {package} version to patch "
            "(origin/stable must be stamped X.Y.Z or X.Y.Z.postN)")
    base = matched.group("base")
    numbers = tuple(int(part) for part in base.split("."))
    used = [int(matched.group("post") or 0)]
    for tag in tags:
        info = parse_channel_tag(tag)
        if (info and info["package"] == package and info["numbers"] == numbers
                and info["post"] is not None):
            used.append(info["post"])
    return f"{base}.post{max(used) + 1}"


def read_package_at(repo: pathlib.Path, ref: str, py_rel: pathlib.Path, *,
                    git_run=None) -> str:
    """The pyproject version at `ref`, or "" when that commit has none."""
    run = git_run or git
    proc = run(repo, "show", f"{ref}:{py_rel.as_posix()}", check=False)
    if proc.returncode != 0:
        return ""
    found = _PYPROJECT_VER_RE.search(proc.stdout or "")
    return found.group(1).strip() if found else ""


def stamp_package_patch(repo: pathlib.Path, package: str, version: str) -> list[pathlib.Path]:
    """Write `version` into the package's pyproject and lock. Fleet's matrix row too.

    Does not move `RELEASED_WITH`: a patch does not raise the box a fleet refuses.
    """
    project, py_rel, lock_rel = _PYPI_BETA[package]
    have = _read_pyproject_version(repo, py_rel)
    written = _write_package_version(repo, project, py_rel, lock_rel, version)
    if package != "fleet" or have == version or not (repo / FLEET_MATRIX).is_file():
        return written
    matrix = (repo / FLEET_MATRIX).read_text(encoding="utf-8")
    row = _GBAGENT_ROW_RE.search(matrix)
    if row and have in row.group(0):
        (repo / FLEET_MATRIX).write_text(
            matrix[:row.start()] + row.group(0).replace(have, version) + matrix[row.end():],
            encoding="utf-8")
        written.append(FLEET_MATRIX)
    return written


def cmd_patch(repo: pathlib.Path, which: str, *, stamp_files: bool, fetch: bool,
              git_run=None) -> int:
    """Print, or stamp, the next patch of `origin/stable`.

    The box gets `YYYY.MM.N.P`. Fleet and the CLI get `X.Y.Z.postN`. Absence of
    `origin/stable` is a refusal, not a cut from main.
    """
    run = git_run or git
    if fetch:
        fetched = run(repo, "fetch", "origin", "stable", check=False)
        if fetched.returncode != 0:
            return _fail("could not fetch origin/stable — a patch is cut from that branch, "
                         "and a missing branch is not a cut from main")
    resolved = run(repo, "rev-parse", "--verify", "origin/stable^{commit}", check=False)
    if resolved.returncode != 0 or not (resolved.stdout or "").strip():
        return _fail("origin/stable is not in this clone — a patch is cut from that branch, "
                     "and its absence is not a cut from main")
    if which == "box":
        current = read_stamped_at(repo, "origin/stable", git_run=run)
        try:
            version = next_box_patch(
                current, existing_tags(repo, git_run=run, include_patches=True))
        except ValueError as exc:
            return _fail(str(exc))
        if not stamp_files:
            print(version)
            return 0
        cwd = read_stamped(repo)
        if cwd != current:
            return _fail(f"this tree is stamped {cwd or 'empty'}, origin/stable is stamped "
                         f"{current or 'empty'}. Check out stable before stamping {version}")
        try:
            written = stamp(repo, version)
        except ValueError as exc:
            return _fail(str(exc))
        print(f"stamped {version}")
        for path in written:
            print(f"  {path.as_posix()}")
        print()
        print("Commit, open a PR into stable, merge, then:")
        print(f"  python3 scripts/graphban_release.py publish {version} --ref origin/stable")
        print()
        print(commit_message(version, current, fleet_version(repo)).rstrip())
        return 0
    _project, py_rel, _lock = _PYPI_BETA[which]
    current = read_package_at(repo, "origin/stable", py_rel, git_run=run)
    try:
        version = next_package_patch(
            current, _tag_names(repo, f"{which}-v*", git_run=run), which)
    except ValueError as exc:
        return _fail(str(exc))
    if not stamp_files:
        print(version)
        return 0
    try:
        have = _read_pyproject_version(repo, py_rel)
    except ValueError as exc:
        return _fail(str(exc))
    if have != current:
        return _fail(f"{py_rel.as_posix()} says {have or 'empty'}, origin/stable says "
                     f"{current or 'empty'}. Check out stable before stamping {version}")
    try:
        written = stamp_package_patch(repo, which, version)
    except ValueError as exc:
        return _fail(str(exc))
    beta = pypi_beta_version(version)
    print(f"stamped {which} {version}")
    for path in written:
        print(f"  {path.as_posix()}")
    print()
    print("Commit, open a PR into stable, merge, then:")
    print(f"  git tag {which}-v{version} && git push origin {which}-v{version}")
    print(f"The tag publishes {beta} (Beta). "
          f"`promote {which}-v{version}` publishes {version} after release.patch_soak_hours.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Stamp / publish a Graphban CalVer cut. Does not apply.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("next", help="print the next YYYY.MM.N")

    p_record = sub.add_parser(
        "record", help="record a published box, fleet or CLI release with Graphban")
    p_record.add_argument("version")

    sub.add_parser(
        "record-earlier",
        help="record every earlier release tag in this checkout with Graphban (safe to rerun)")

    p_patch = sub.add_parser(
        "patch",
        help="next patch of origin/stable: box YYYY.MM.N.P, or fleet/cli X.Y.Z.postN")
    p_patch.add_argument("which", nargs="?", default="box", choices=["box", "fleet", "cli"])
    p_patch.add_argument("--stamp", action="store_true",
                         help="write the version files on a checkout of stable")
    p_patch.add_argument("--no-fetch", action="store_true")

    p_stamp = sub.add_parser("stamp",
                             help="write version.py, pyproject, uv.lock, package.json")
    p_stamp.add_argument("version", nargs="?", default="")

    p_notes = sub.add_parser(
        "notes",
        help="print the GitHub Release body (what landed since the previous CalVer)")
    p_notes.add_argument("version", nargs="?", default="")
    p_notes.add_argument("--ref", default="origin/main")
    p_notes.add_argument("--no-fetch", action="store_true")

    p_fleet = sub.add_parser("check-fleet-tag",
                             help="refuse a fleet-v* tag whose backend changes are in no CalVer")
    p_fleet.add_argument("tag")
    p_fleet.add_argument("--ref", default="HEAD")
    p_fleet.add_argument("--pr", default="",
                         help="the bump PR number, or its branch/head sha: when that head "
                              "passes, the refusal suggests tagging it instead of cutting "
                              "another CalVer")

    p_major = sub.add_parser(
        "check-major-bump",
        help="refuse a major fleet-v*/cli-v* tag whose release notes do not say what breaks")
    p_major.add_argument("tag", help="fleet-vX.Y.Z, cli-vX.Y.Z, or the same with rcN")
    p_major.add_argument("--ref", default="HEAD",
                         help="commit whose docs/release-notes/<tag>.md is read (default HEAD)")
    p_major.add_argument("--notes", default="",
                         help="read these notes instead (a file, or - for stdin): a dry run "
                              "before the notes are merged")

    p_beta = sub.add_parser(
        "beta-pypi",
        help="set the version uv build reads: rcN stays, a promotion becomes X.Y.Z, "
             "a final with no pre-release becomes X.Y.Zrc1")
    p_beta.add_argument("tag", help="fleet-vX.Y.Z, cli-vX.Y.Z, or the same with rcN")
    p_beta.add_argument("--ref", default="HEAD")

    p_fbump = sub.add_parser("fleet-bump",
                             help="write the fleet version and the box CalVer it ships with")
    p_fbump.add_argument("version")
    p_fbump.add_argument("--ref", default="HEAD")

    p_cbump = sub.add_parser("cli-bump",
                             help="write the CLI version to cli/pyproject.toml and cli/uv.lock")
    p_cbump.add_argument("version", help="X.Y.Z or X.Y.ZrcN (a cli-v prefix is dropped)")

    p_v1 = sub.add_parser("v1-ready",
                          help="print each 1.0 exit criterion as met or unmet, with evidence")
    p_v1.add_argument("--ref", default="origin/main")
    p_v1.add_argument("--no-fetch", action="store_true")
    p_v1.add_argument("--drain-log", action="append", default=[], type=pathlib.Path,
                      help="read this drain log instead of every one on the machine")
    p_v1.add_argument("--line", default=V1_LINE)
    p_v1.add_argument("--project", default="")

    p_prom = sub.add_parser(
        "check-promotion",
        help="a final fleet/CLI version must be the same commit as its Beta pre-release")
    p_prom.add_argument("tag")
    p_prom.add_argument("--ref", default="HEAD")

    p_agree = sub.add_parser(
        "check-tag-version",
        help="the tag and pyproject agree, including an rc tag and a promotion")
    p_agree.add_argument("tag")
    p_agree.add_argument("--pyproject", required=True,
                         help="fleet/pyproject.toml or cli/pyproject.toml")
    p_agree.add_argument("--ref", default="HEAD")

    p_brew = sub.add_parser(
        "homebrew-channel",
        help="the gban formula follows a Stable CLI cut only")
    p_brew.add_argument("tag")

    p_box = sub.add_parser(
        "promote-box",
        help="refused: a box cut is promoted with `promote <version>`, which checks the soak")
    p_box.add_argument("version")

    p_pub = sub.add_parser("publish",
                           help="pack + GitHub Release for the stamped ref")
    p_pub.add_argument("version", nargs="?", default="")
    p_pub.add_argument("--ref", default="origin/main",
                       help="commit to pack (default origin/main, never cwd)")
    p_pub.add_argument("--out", default="dist-release")
    p_pub.add_argument("--no-fetch", action="store_true")
    p_pub.add_argument("--api-only", action="store_true",
                       help="pass through to the packer (tests / API-only cut)")
    p_pub.add_argument("--dry-run", action="store_true")
    p_pub.add_argument("--prior-pass", action="append", default=[], metavar="SUITE=COMMIT",
                       help="a suite skipped on this commit counts only with the earlier "
                            "commit whose green run of it is named here")
    p_pub.add_argument("--override-by", default="",
                       help="the person overriding a missing full CI pass")
    p_pub.add_argument("--override-reason", default="",
                       help="why; recorded in the release notes")

    p_promote = sub.add_parser(
        "promote",
        help="promote a soaked Beta cut to Stable, or refuse and name the check")
    p_promote.add_argument(
        "version", nargs="+",
        help="YYYY.MM.N, YYYY.MM.N.P, fleet-vX.Y.Z, fleet-vX.Y.Z.postN, or cli-v…; "
             "several are promoted box first")
    p_promote.add_argument("--override", default="",
                           help="skip the soak and the cycle check, never an open blocker")
    p_promote.add_argument("--no-fetch", action="store_true")
    p_promote.add_argument("--dry-run", action="store_true")

    args = ap.parse_args(argv)
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True)
    if top.returncode != 0:
        return _fail("not a git checkout")
    repo = pathlib.Path(top.stdout.strip())
    today = dt.date.today()

    if args.cmd == "next":
        return cmd_next(repo, today=today)
    if args.cmd == "patch":
        return cmd_patch(repo, args.which, stamp_files=args.stamp, fetch=not args.no_fetch)
    if args.cmd == "stamp":
        return cmd_stamp(repo, args.version or None, today=today, draft=draft_story)
    if args.cmd == "check-fleet-tag":
        return cmd_check_fleet_tag(repo, args.tag, ref=args.ref, today=today, pr=args.pr)
    if args.cmd == "check-major-bump":
        return cmd_check_major_bump(repo, args.tag, ref=args.ref,
                                    notes_path=args.notes or None)
    if args.cmd == "beta-pypi":
        return cmd_beta_pypi(repo, args.tag, ref=args.ref)
    if args.cmd == "fleet-bump":
        return cmd_fleet_bump(repo, args.version, ref=args.ref)
    if args.cmd == "cli-bump":
        return cmd_cli_bump(repo, args.version)
    if args.cmd == "check-promotion":
        return cmd_check_promotion(repo, args.tag, ref=args.ref)
    if args.cmd == "check-tag-version":
        return cmd_check_tag_version(repo, args.tag, pyproject=args.pyproject, ref=args.ref)
    if args.cmd == "homebrew-channel":
        return cmd_homebrew_channel(args.tag)
    if args.cmd == "promote-box":
        shown = normalize_tag(args.version)
        return _fail(
            "promote-box does not check the soak, the clean cycle, or an open blocker "
            f"— not promoting {shown}. Run `promote {shown}`")
    if args.cmd == "v1-ready":
        return cmd_v1_ready(repo, ref=args.ref, fetch=not args.no_fetch, now=time.time(),
                            named_logs=args.drain_log or None, line=args.line,
                            project=args.project)
    if args.cmd == "record":
        return cmd_record(repo, args.version)
    if args.cmd == "record-earlier":
        return cmd_record_earlier(repo)
    if args.cmd == "notes":
        return cmd_notes(
            repo, args.version or None,
            ref=args.ref, fetch=not args.no_fetch,
        )
    if args.cmd == "publish":
        try:
            prior = parse_prior_passes(args.prior_pass)
        except ValueError as e:
            return _fail(str(e))
        return cmd_publish(
            repo, args.version or None,
            ref=args.ref,
            out=pathlib.Path(args.out),
            fetch=not args.no_fetch,
            api_only=args.api_only,
            dry_run=args.dry_run,
            full_pass=check_full_pass,
            prior_passes=prior,
            override_reason=args.override_reason,
            override_by=args.override_by,
            package=package_story,
            gone_out=mark_story_out,
        )
    if args.cmd == "promote":
        return cmd_promote_many(repo, args.version, override=args.override,
                                dry_run=args.dry_run, fetch=not args.no_fetch)
    return _fail(f"unknown command {args.cmd}")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except RuntimeError as e:
        sys.exit(_fail(str(e)))
