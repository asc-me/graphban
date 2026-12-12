"""`gban adopt`: move a repo onto Graphban, with one manifest of everything it changes (GRPH-P123).

The manifest is written BEFORE anything else changes: `.graphban/adopt/<UTC time>/manifest.json`,
gitignored. It is the index `gban setup` never had — setup left `.bak-<stamp>` copies beside each
file and nothing that said which files it had touched.

What it records:

- **Repo files** it will write, edit or create: the path, whether it existed, its sha256 before,
  and a copy of the bytes in the same folder (`files/<path>`). After apply, the sha256 as written.
- **Home-folder configs** (`~/.claude.json`, `~/.grok/config.toml`, `~/.codex/config.toml`):
  only the entries it adds or replaces, keyed by project, with any replaced entry's old value.
  The rest of those files belongs to other repositories and is never copied here.
- Every line it appends to `.gitignore`, every service it installs (name and unit path), the
  server URL, the project id, and the id of the credential it mints.

`gban setup`, run inside an adopt, writes into the same manifest through `active()` and makes no
`.bak-<stamp>` copies: the manifest already holds what they would have.

This module imports nothing from `gban` at load time. `setup`, `gitignore` and `playbooks` call
into it, and a cycle would make every one of them fail to import.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import time
from pathlib import Path

ROOT = Path(".graphban") / "adopt"
MANIFEST = "manifest.json"
COPIES = "files"
#: The gitignore line that keeps every manifest (and the credential bytes its copies hold) out of
#: `git add`. `gitignore.PATTERNS` carries it, so `gitignore.ensure` appends it.
IGNORE = ".graphban/adopt/"
VERSION = 1

_ACTIVE: list["Manifest"] = []


class Refused(Exception):
    """Adopt will not start. Nothing was changed."""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stamp(now: float | None = None) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time() if now is None else now))


def _iso(now: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if now is None else now))


def manifests(repo: Path) -> list[Path]:
    root = repo / ROOT
    if not root.is_dir():
        return []
    return sorted(p / MANIFEST for p in root.iterdir() if (p / MANIFEST).is_file())


def current(repo: Path) -> Path | None:
    """The manifest of an adopt that has not been undone, or None.

    An unreadable manifest counts as adopted: refusing on a file we cannot read is safe, and
    adopting over one would lose the only record of what the first adopt changed.
    """
    for path in reversed(manifests(repo)):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return path
        if not isinstance(data, dict) or not data.get("undone_at"):
            return path
    return None


def active() -> "Manifest | None":
    """The manifest of the adopt this process is applying, if any."""
    return _ACTIVE[-1] if _ACTIVE else None


@contextlib.contextmanager
def activate(manifest: "Manifest"):
    _ACTIVE.append(manifest)
    try:
        yield manifest
    finally:
        _ACTIVE.remove(manifest)


# ---- the hooks setup, gitignore and playbooks call --------------------------------------------
#
# Each is a no-op outside an adopt, so `gban setup` on its own behaves as it always has.

def touch(path: Path) -> None:
    """Snapshot a repo file before it is written. Raises OSError when the snapshot cannot be
    saved, so the caller's write is refused rather than made unrecorded."""
    m = active()
    if m is not None:
        m.snapshot(path)


def note_gitignore(lines: list[str]) -> None:
    m = active()
    if m is not None:
        m.gitignore_lines(lines)


def note_entry(config: Path, key: list[str], project: str, old: object, existed: bool) -> None:
    m = active()
    if m is not None:
        m.entry(config, key, project, old, existed)


def note_service(name: str, unit: Path | str) -> None:
    m = active()
    if m is not None:
        m.service(name, unit)


def note_credential(minted: object, reused: bool = False) -> None:
    m = active()
    if m is not None:
        m.credential(minted, reused)


def saved_as() -> Path | None:
    """What setup names instead of a `.bak-<stamp>` path inside an adopt: the manifest."""
    m = active()
    return m.path if m is not None else None


# ---- the manifest -------------------------------------------------------------------------------

class Manifest:
    def __init__(self, repo: Path, folder: Path, data: dict):
        self.repo = repo.resolve()
        self.dir = folder
        self.path = folder / MANIFEST
        self.data = data

    # -- writing

    def save(self) -> None:
        """Whole file or nothing: a crash mid-save leaves the previous manifest readable."""
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def _rel(self, path: Path) -> str | None:
        try:
            rel = Path(os.path.abspath(path)).relative_to(self.repo)
        except ValueError:
            try:
                rel = path.resolve().relative_to(self.repo)
            except (ValueError, OSError):
                return None
        rel_s = rel.as_posix()
        if rel_s == "." or rel_s.startswith(ROOT.as_posix() + "/") or rel_s == ROOT.as_posix():
            return None  # the manifest folder is not a file the adopt "changes"
        return rel_s

    def snapshot(self, path: Path, save: bool = True) -> None:
        rel = self._rel(path)
        if rel is None or any(f["path"] == rel for f in self.data["files"]):
            return
        target = self.repo / rel
        record: dict = {"path": rel, "existed": target.is_file(), "sha256_before": None,
                        "copy": None, "sha256_after": None}
        if target.is_file():
            data = target.read_bytes()
            copy = self.dir / COPIES / rel
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(data)
            shutil.copymode(target, copy)
            record["sha256_before"] = _sha(data)
            record["copy"] = (Path(COPIES) / rel).as_posix()
        self.data["files"].append(record)
        if save:
            self.save()

    def entry(self, config: Path, key: list[str], project: str, old: object,
              existed: bool) -> None:
        """A home-config entry this adopt adds or replaces. The first record wins: it holds the
        value from before the adopt, which a later write in the same adopt would overwrite."""
        config_s, key = str(config), [str(k) for k in key]
        for e in self.data["home_entries"]:
            if e["config"] == config_s and e["key"] == key:
                e["written"] = True
                self.save()
                return
        self.data["home_entries"].append({
            "config": config_s, "key": key, "project": project,
            "action": "replace" if existed else "add",
            "old": old if existed else None, "written": True})
        self.save()

    def gitignore_lines(self, lines: list[str]) -> None:
        have = self.data["gitignore_lines"]
        have += [l for l in lines if l not in have]
        self.save()

    def service(self, name: str, unit: Path | str) -> None:
        rec = {"name": name, "unit": str(unit)}
        if rec not in self.data["services"]:
            self.data["services"].append(rec)
        self.save()

    def credential(self, minted: object, reused: bool) -> None:
        self.data["credential"] = {"id": minted, "reused": bool(reused)}
        self.save()

    def finish(self) -> None:
        """Record each file's sha256 as written. A file the adopt left absent stays null."""
        for f in self.data["files"]:
            target = self.repo / f["path"]
            f["sha256_after"] = _sha(target.read_bytes()) if target.is_file() else None
        self.data["state"] = "applied"
        self.data["applied_at"] = _iso()
        self.save()


# ---- what adopt will touch ----------------------------------------------------------------------

# ---- what the repo already has (GRPH-2414) ----------------------------------------------------
#
# The parsers that turn this config into cited findings run on the server, over the files
# `gban rules import` ships at HEAD (`rules.structured_files`). Here adopt lists what it found,
# at HEAD and in the working tree, and compares the pack's paths with what is on disk.

#: The Graphban behaviour a pack path carries, so a path left as the repo's own names what the
#: adopt leaves off. Checked in order; the first match wins.
_BEHAVIOUR = (
    (".cursor/hooks.json", ("Cursor's Graphban hooks (claim manifest, session start, stop, "
                            "edit tracking) are not registered")),
    (".cursor/hooks/gb_claim_manifest.py", "Cursor's claim hook"),
    (".cursor/hooks/gb_session_start.py", "Cursor's session-start hook"),
    (".cursor/hooks/gb_stop.py", "Cursor's stop hook"),
    (".cursor/hooks/gb_after_file_edit.py", "Cursor's edit-tracking hook"),
    (".grok/hooks/graphban-claim-manifest.json", "Grok's claim hook"),
    (".cursor/rules/*.mdc", "the Graphban Cursor rule `{name}`"),
    (".cursor/agents/*", "the Graphban `{name}` agent in Cursor"),
    (".claude/agents/*", "the Graphban `{name}` agent in Claude Code"),
    (".codex/agents/*", "the Graphban `{name}` agent in Codex"),
    (".cursor/plugins/graphban/skills/*/SKILL.md", "the Cursor plugin skill `{skill}`"),
    (".claude/skills/*/SKILL.md", "the `{skill}` skill in Claude Code"),
    (".grok/skills/*/SKILL.md", "the `{skill}` skill in Grok"),
    (".agents/skills/*/SKILL.md", "the `{skill}` skill in Codex and other agents"),
)

#: The repo's own agent and quality config adopt looks for (kept in step with
#: `rules.is_config` / `rules.is_agent_file`, which decide what the server parses).
_CONFIG_DIRS = (".cursor/rules", ".husky", ".claude/agents", ".cursor/agents", ".codex/agents")


def leaves_off(rel: str) -> str:
    """The Graphban behaviour that is off while `rel` holds the repo's own file."""
    import fnmatch
    parts = rel.split("/")
    for pat, what in _BEHAVIOUR:
        if fnmatch.fnmatchcase(rel, pat) and len(pat.split("/")) == len(parts):
            name = parts[-1].rsplit(".", 1)[0]
            skill = parts[-2] if len(parts) > 1 else name
            return what.format(name=name, skill=skill)
    return f"the Graphban copy of {rel}"


def pack_files(pack: object) -> dict[str, bytes] | None:
    """`/api/playbooks` as checkout path -> bytes, validated as `playbooks.poll` validates it;
    None for a pack that could not be read (nothing is then claimed about the pack's paths)."""
    from gban import playbooks
    files = pack.get("files") if isinstance(pack, dict) else None
    if not isinstance(files, list):
        return None
    out: dict[str, bytes] = {}
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("body"), str):
            return None
        for rel in playbooks.targets(entry):
            if not playbooks.allowed(entry.get("kind"), rel) or ".." in str(rel).split("/"):
                return None
            out[rel] = entry["body"].encode("utf-8")
    return out


def kept(repo: Path, pack: dict[str, bytes]) -> list[dict]:
    """Pack paths that hold the repo's own file: on disk, not the pack's bytes, and not a file
    Graphban wrote (the receipt's hash). `playbooks.apply` leaves each in place, so the plan
    names it `kept: yours` with what that leaves off."""
    from gban import playbooks
    owned = playbooks._read(repo).get("files") or {}
    out = []
    for rel, data in sorted(pack.items()):
        dest = repo / rel
        if dest.is_dir() or (dest.is_file() and _sha(dest.read_bytes()) not in (
                _sha(data), owned.get(rel))):
            out.append({"path": rel, "kept": "yours", "leaves_off": leaves_off(rel)})
    return out


def _is_file_exact(repo: Path, rel: str) -> bool:
    """`rel` is a file under that exact name: on a case-insensitive disk `is_file()` also says
    yes to `PULL_REQUEST_TEMPLATE.md` for `pull_request_template.md`."""
    here = repo
    for part in rel.split("/"):
        try:
            if part not in os.listdir(here):
                return False
        except OSError:
            return False
        here = here / part
    return here.is_file()


def detect(repo: Path) -> list[dict]:
    """The repo's own agent and quality config at HEAD and in the working tree:
    `[{path, head, working_tree}]`. A path only in the working tree is not cited by the
    import (its findings cite the commit) until it is committed."""
    from gban import rules

    def want(p: str) -> bool:
        return rules.is_config(p) or rules.is_agent_file(p)

    try:
        commit = rules.head_commit(repo)
        head = {p for p in rules._git(repo, "ls-tree", "-r", "--name-only", "-z",
                                      commit).split("\0") if p and want(p)}
    except rules.Unreadable:
        head = set()
    disk = {p for p in rules.CONFIG_FILES if _is_file_exact(repo, p)}
    for d in _CONFIG_DIRS:
        if (repo / d).is_dir():
            disk |= {f"{d}/{c.name}" for c in (repo / d).iterdir()
                     if c.is_file() and want(f"{d}/{c.name}")}
    return [{"path": p, "head": p in head, "working_tree": p in disk}
            for p in sorted(head | disk)]


def plan(repo: Path, scope: str = "user", home: Path | None = None,
         grok: Path | None = None, pack: object = None) -> dict:
    """Every repo file and home entry the adopt expects to write, read without changing anything.

    A file found only during apply (a pack file the server sends) is snapshotted when it is
    reached, through `touch`, before it is written. `pack` is the server's `/api/playbooks`
    answer: each of its paths that holds the repo's own file is listed in `kept`.
    """
    from gban import gitignore, playbooks, setup as setup_mod

    files = [".gitignore", setup_mod.SETTINGS_REL, playbooks.RECEIPT.as_posix()]
    for slug in setup_mod.shipped_slugs():
        files += [p.relative_to(repo).as_posix() for p in setup_mod.skill_dests(repo, slug)]
    dests, _ = setup_mod.destinations(repo, scope, home or setup_mod.claude_home(),
                                      grok or setup_mod.grok_home())
    entries = []
    for dest in dests:
        if dest.scope == "project":
            try:
                files.append(dest.path.resolve().relative_to(repo.resolve()).as_posix())
            except ValueError:
                pass
            continue
        for name in (setup_mod.LEDGER_SERVER, setup_mod.FLEET_SERVER):
            key, old, existed = setup_mod.entry_value(dest, repo, name)
            entries.append({"config": str(dest.path), "key": key, "project": str(repo.resolve()),
                            "action": "replace" if existed else "add",
                            "old": old if existed else None, "written": False})
    seen: list[str] = []
    for f in files:
        if f not in seen:
            seen.append(f)
    files_of_pack = pack_files(pack) if pack is not None else None
    return {"files": seen, "home_entries": entries,
            "gitignore_lines": gitignore.missing(repo) if gitignore.usable(repo) else [],
            "detected": detect(repo),
            "kept": kept(repo, files_of_pack) if files_of_pack is not None else [],
            "pack_read": files_of_pack is not None}


def begin(repo: Path, url: str, project: str, planned: dict,
          now: float | None = None) -> Manifest:
    """Write the manifest and every snapshot, or nothing at all.

    Raises `Refused` when the repo is already adopted, and when the manifest cannot be written —
    in which case whatever this call created is removed, so the repo is byte-identical.
    """
    repo = repo.resolve()
    found = current(repo)
    if found is not None:
        raise Refused(f"{repo} is already adopted; its manifest is {found}. "
                      "Run `gban adopt --undo` first")
    root = repo / ROOT
    made = [p for p in (repo / ".graphban", root) if not p.exists()]
    stamp = _stamp(now)
    folder = root / stamp
    n = 1
    while folder.exists():
        n += 1
        folder = root / f"{stamp}-{n}"
    data = {"version": VERSION, "created_at": _iso(now), "state": "applying",
            "repo": str(repo), "server": url.rstrip("/"), "project": project,
            "files": [], "home_entries": [dict(e) for e in planned.get("home_entries", [])],
            "gitignore_lines": [], "planned_gitignore_lines": list(
                planned.get("gitignore_lines", [])),
            "services": [], "credential": None, "undone_at": None}
    manifest = Manifest(repo, folder, data)
    try:
        folder.mkdir(parents=True)
        for rel in planned.get("files", []):
            manifest.snapshot(repo / rel, save=False)
        manifest.save()
    except OSError as exc:
        shutil.rmtree(folder, ignore_errors=True)
        for p in reversed(made):
            with contextlib.suppress(OSError):
                p.rmdir()
        raise Refused(f"could not write the adopt manifest in {folder}: {exc}. "
                      "Nothing was changed") from exc
    return manifest
