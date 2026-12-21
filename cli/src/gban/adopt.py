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


def note_project(project: str, name: str, repo_url: str | None) -> None:
    m = active()
    if m is not None:
        m.project_created(project, name, repo_url)


def note_repo_added(project: str, repo_url: str) -> None:
    m = active()
    if m is not None:
        m.repo_added(project, repo_url)


def note_project_unmade() -> None:
    m = active()
    if m is not None:
        m.project_unmade()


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
        rec = {"config": config_s, "key": key, "project": project,
               "action": "replace" if existed else "add",
               "old": old if existed else None, "written": True}
        rec.update(_before(Path(config_s), key))
        self.data["home_entries"].append(rec)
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

    def project_created(self, project: str, name: str, repo_url: str | None) -> None:
        """This adopt made the server project (GRPH-2435). Undo keeps it, as it keeps any
        project; `--undo --delete-project` archives it (GRPH-2500)."""
        self.data["project"] = project
        self.data["project_created"] = {"id": project, "name": name, "repo_url": repo_url,
                                        "created_at": _iso()}
        self.save()

    def repo_added(self, project: str, repo_url: str) -> None:
        """This adopt appended the checkout's repository to an existing project's list
        (GRPH-2689). Undo removes that entry again; the project itself is not this adopt's."""
        self.data["project"] = project
        self.data["repo_added"] = {"id": project, "repo_url": repo_url, "added_at": _iso()}
        self.save()

    def project_unmade(self) -> None:
        """The project this adopt created was deleted again — its name was taken (GRPH-2437) —
        so there is none for undo to offer. The record of the attempt stays."""
        self.data["project"] = ""
        if isinstance(self.data.get("project_created"), dict):
            self.data["project_created"]["deleted_at"] = _iso()
        self.save()

    def settle(self, state: str, step: str | None = None, why: str = "") -> None:
        """Record what the adopt wrote: each file's sha256 now, and a hash of each home entry
        it wrote. Run after a complete apply AND after one that stopped partway, so undo can
        tell a file this adopt wrote from one somebody changed since. A file the adopt left
        absent stays null."""
        for f in self.data["files"]:
            target = self.repo / f["path"]
            f["sha256_after"] = _sha(target.read_bytes()) if target.is_file() else None
        for e in self.data["home_entries"]:
            if e.get("written"):
                value, present = read_entry(Path(e["config"]), e["key"])
                e["written_sha"] = _vsha(value) if present else None
        self.data["state"] = state
        if step is not None:
            self.data["stopped_at"] = {"step": step, "error": why}
        if state == "applied":
            self.data["applied_at"] = _iso()
        self.save()

    def finish(self) -> None:
        self.settle("applied")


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


#: The order `gban adopt --apply` takes, each a step a failure stops at (GRPH-2416).
#: The step `--apply` runs first when no project matched the directory (GRPH-2435).
PROJECT_STEP = "project"

STEPS = ("manifest", "gitignore", "setup", "playbook pack", "services", "rules import",
         "level")

#: What an adopt never moves, whatever the repo holds: named in the plan so nobody reads the
#: absence of a line as "taken care of".
_ALWAYS_OUTSIDE = (
    "the supervisor tool once installed — an undo leaves it; "
    "`uv tool uninstall graphban-fleet` removes it",
    "the server project, its rules and its history — an undo keeps them; "
    "`gban adopt --undo --delete-project` archives the project, and `gban adopt` here again "
    "brings it back",
    "prose (CLAUDE.md, AGENTS.md, CONTRIBUTING, ADRs) — not read here; your own agent reads it "
    "with /graphban-rules-import against the import run",
)


def outside(recommendation: dict | None) -> list[str]:
    """What stays outside Graphban: the fixed list, then each finding the recommendation keeps
    outside (enforced elsewhere, or guidance no primitive holds), with its file."""
    out = list(_ALWAYS_OUTSIDE)
    for k in (recommendation or {}).get("kept_outside") or []:
        where = k.get("path") or k.get("url") or "?"
        lines = f":{k['lines']}" if k.get("lines") else ""
        out.append(f"{where}{lines}: {k.get('label') or k.get('text') or ''} "
                   f"({k.get('bucket')}, stays where it is)".replace(":  (", ": ("))
    return out


def expect_of(rec: dict | None) -> dict:
    """What the person is shown and `adopt-trial` must still find (GRPH-2438): the level's
    profile and each tightening's rule id and params — the server's `rules_recommend.expect_of`,
    for a server whose preview does not carry `expect`."""
    rec = rec or {}
    level = rec.get("level")
    return {"profile": level.get("profile") if isinstance(level, dict) else level,
            "tightenings": sorted(({"rule_id": t.get("rule_id"), "params": t.get("params") or {}}
                                   for t in rec.get("tightenings") or []),
                                  key=lambda t: (str(t["rule_id"]), repr(t["params"])))}


def plan(repo: Path, scope: str = "user", home: Path | None = None,
         grok: Path | None = None, pack: object = None, services: list[dict] | None = None,
         recommendation: dict | None = None, project: dict | None = None) -> dict:
    """Every repo file and home entry the adopt expects to write, read without changing anything.

    A file found only during apply (a pack file the server sends) is snapshotted when it is
    reached, through `touch`, before it is written. `pack` is the server's `/api/playbooks`
    answer: each of its paths that holds the repo's own file is listed in `kept`. `services`
    (`setup.services_plan`) and `recommendation` (the server's `/rules/import-runs/preview`,
    which writes nothing — GRPH-2438) are carried as given; `outside` is derived from the second. `project` says which
    server project the adopt lands on: `{"action": "use", "id", "how"}`, or `{"action":
    "create", "name", "repo_url"}` when none matched — then `--apply` creates it first — or
    `{"action": "unarchive", "id", "how"}` when the only match is archived (GRPH-2500): then
    `--apply` unarchives it first, and no new project is made. `{"action": "add_repo", "id",
    "how", "repo_url"}` when `--project` names an existing project and no project lists this
    checkout's remote (GRPH-2689): `--apply` appends the repository to that project's list.
    """
    from gban import gitignore, playbooks, setup as setup_mod

    files = [".gitignore", setup_mod.SETTINGS_REL, playbooks.RECEIPT.as_posix()]
    slugs = setup_mod.shipped_slugs()
    skill_files: list[str] = []
    for slug in slugs:
        skill_files += [p.relative_to(repo).as_posix() for p in setup_mod.skill_dests(repo, slug)]
    files += skill_files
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
        clash = _clash(dest, repo)
        for name in (setup_mod.LEDGER_SERVER, setup_mod.FLEET_SERVER):
            key, old, existed = setup_mod.entry_value(dest, repo, name)
            entries.append({"config": str(dest.path), "key": key, "project": str(repo.resolve()),
                            "action": "replace" if existed else "add",
                            "old": old if existed else None, "written": False,
                            "harness": dest.harness,
                            "replaces": clash if existed else None})
    seen: list[str] = []
    for f in files:
        if f not in seen:
            seen.append(f)
    files_of_pack = pack_files(pack) if pack is not None else None
    repo_files = [{"path": f, "state": "edited" if (repo / f).is_file() else "new"}
                  for f in seen]
    for f in repo_files:
        f["skill"] = f["path"] in skill_files
    return {"files": seen,
            "repo_files": repo_files,
            "skills": skills_summary(slugs, [f for f in repo_files if f["skill"]]),
            "home_entries": entries,
            "services": list(services or []),
            "recommendation": recommendation,
            "outside": outside(recommendation),
            "project": project,
            "steps": (list(STEPS[:1]) + [PROJECT_STEP] + list(STEPS[1:])
                      if (project or {}).get("action") in ("create", "unarchive", "add_repo")
                      else list(STEPS)),
            "gitignore_lines": gitignore.missing(repo) if gitignore.usable(repo) else [],
            "detected": detect(repo),
            "kept": kept(repo, files_of_pack) if files_of_pack is not None else [],
            "pack_read": files_of_pack is not None}


def skills_summary(slugs: list[str], files: list[dict]) -> dict:
    """The shipped skills as one count (GRPH-2442): how many, in which folders, and how many of
    their files are edited and new. The plan prints it as one line; `--verbose` lists the files."""
    from gban import setup as setup_mod
    return {"count": len(slugs), "folders": list(setup_mod.SKILL_DEST_DIRS),
            "files": len(files), "edited": sum(1 for f in files if f["state"] == "edited"),
            "new": sum(1 for f in files if f["state"] == "new")}


def skills_line(skills: dict) -> str:
    """'16 skills in .claude/skills and .agents/skills (32 files: 30 edited, 2 new)'."""
    n, folders = skills.get("count", 0), list(skills.get("folders") or [])
    where = (" and ".join(folders) if len(folders) <= 2 else
             ", ".join(folders[:-1]) + " and " + folders[-1])
    parts = [f"{skills[k]} {k}" for k in ("edited", "new") if skills.get(k)]
    return (f"{n} skill{'s' if n != 1 else ''} in {where} ({skills.get('files', 0)} files"
            + (": " + ", ".join(parts) if parts else "") + ")")


def _clash(dest, repo: Path) -> dict | None:
    """A Grok or Codex entry that points at ANOTHER repo's project (GRPH-2442). Those files hold
    one entry per machine, so replacing it repoints that repo here: `{repo, project}` of what it
    points at now, or None when it is this repo's or there is no entry."""
    from gban import setup as setup_mod
    if dest.harness not in ("grok", "codex"):
        return None
    old = setup_mod.existing_target(dest, repo)
    if old is None:
        return None
    was_repo, was_project = old
    try:
        same = bool(was_repo) and Path(was_repo).resolve() == repo.resolve()
    except (OSError, ValueError):
        same = was_repo == str(repo)
    return None if same else {"repo": was_repo or None, "project": was_project or None}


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
            "files": [], "home_entries": [{**e, **_before(Path(e["config"]), e["key"])}
                                          for e in planned.get("home_entries", [])],
            "gitignore_lines": [], "planned_gitignore_lines": list(
                planned.get("gitignore_lines", [])),
            "services": [], "credential": None, "project_created": None,
            "undone_at": None}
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


# ---- home-config entries, read and put back ------------------------------------------------------
#
# A home config is shared with other repositories, so the manifest never copies one. What it keeps
# per entry is the old value, a hash of the value this adopt wrote, and — for a TOML table — the
# table's own text and where it sat, so undo puts back the bytes and not a re-rendering.

#: The two tables `gban setup` replaces in a TOML config, every time, whichever it records.
_OURS = ("graphban", "gbfleet")


def _newline(path: Path) -> str | None:
    """The line ending a text file uses on disk: `\r\n` if it has one, else `\n`. None when
    the file cannot be read or holds no line ending yet."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\r\n" in data:
        return "\r\n"
    return "\n" if b"\n" in data else None


def _write_text(path: Path, text: str, newline: str | None) -> None:
    """Write `text` (held with `\n` in memory) using `newline` on disk. Undo reads a file with
    its line endings folded to `\n`; `Path.write_text` would then write the platform's ending,
    which turns an LF file into CRLF on Windows and loses a CRLF file's endings everywhere
    else. None is the platform's ending, for a file that has none of its own yet."""
    with open(path, "w", encoding="utf-8", newline=newline) as fh:
        fh.write(text)


def _vsha(value: object) -> str:
    return _sha(json.dumps(value, sort_keys=True, default=str).encode("utf-8"))


def _is_toml(config: Path) -> bool:
    return config.suffix == ".toml"


def read_entry(config: Path, key: list[str]) -> tuple[object, bool]:
    """`(value, present)` for one entry, read without writing."""
    import tomllib
    try:
        text = config.read_text(encoding="utf-8")
        blob = tomllib.loads(text) if _is_toml(config) else json.loads(text)
    except (OSError, ValueError):
        return None, False
    node: object = blob
    for part in key:
        if not isinstance(node, dict) or part not in node:
            return None, False
        node = node[part]
    return node, True


def _toml_owner(line: str) -> str | None:
    """For a table header line: the server name when it is one of ours, "" for any other
    table, None for a line that is not a header."""
    stripped = line.strip()
    if not (stripped.startswith("[") and stripped.endswith("]")) or stripped.startswith("[["):
        return None
    parts = stripped[1:-1].strip().split(".")
    if len(parts) >= 2 and parts[0] == "mcp_servers" and parts[1] in _OURS:
        return parts[1]
    return ""


def _split_toml(text: str) -> list[tuple[str | None, str]]:
    """Each line with the name of the server table it belongs to (None outside ours)."""
    out, owner = [], None
    for line in text.splitlines(keepends=True):
        found = _toml_owner(line)
        if found is not None:
            owner = found or None
        out.append((owner, line))
    return out


def _capture(config: Path, key: list[str]) -> dict:
    """What undo needs to put a TOML table back byte for byte, read before it is written:
    the table's text, its line index among the lines that are not ours, and the trailing
    whitespace of the rest of the file. Empty for a JSON config."""
    if not _is_toml(config) or len(key) != 2 or key[1] not in _OURS:
        return {}
    try:
        text = config.read_text(encoding="utf-8")
    except OSError:
        return {"file_existed": False}
    lines = _split_toml(text)
    rest = "".join(line for owner, line in lines if owner is None)
    raw, at, n = [], None, 0
    for owner, line in lines:
        if owner == key[1]:
            if at is None:
                at = n
            raw.append(line)
        elif owner is None:
            n += 1
    return {"file_existed": True, "raw": "".join(raw) if raw else None, "at": at,
            "tail": rest[len(rest.rstrip()):]}


def _newline_before(config: Path, entries: list[dict]) -> str | None:
    """The line ending the config had before the adopt; the one it has now when the adopt
    created it or the manifest predates the record."""
    return next((e["newline"] for e in entries if e.get("newline")), None) or _newline(config)


def _before(config: Path, key: list[str]) -> dict:
    """What a home-entry record keeps of the config file itself, read before the adopt writes
    it: its line ending (`gban setup` rewrites the file with the platform's, and undo puts
    this one back) and, for a TOML table, `_capture`."""
    return {"newline": _newline(config), **_capture(config, key)}


def _undo_toml(config: Path, restore: list[dict], remove: list[dict]) -> None:
    text = config.read_text(encoding="utf-8")
    newline = _newline_before(config, restore + remove)
    drop = {e["key"][1] for e in restore + remove}
    lines = [(o, l) for o, l in _split_toml(text) if o not in drop]
    body = "".join(l for _, l in lines)
    if not any(o is not None for o, _ in lines):
        # Nothing of ours is left at the end of the file: its old trailing whitespace returns.
        tails = [e.get("tail") for e in restore + remove if e.get("tail") is not None]
        body = body.rstrip() + (tails[0] if tails else ("\n" if body.strip() else ""))
    out = body.splitlines(keepends=True)
    offset = 0
    for e in sorted((e for e in restore if e.get("raw")), key=lambda e: e.get("at") or 0):
        block = e["raw"].splitlines(keepends=True)
        at = min((e.get("at") or 0) + offset, len(out))
        if at == len(out) and out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        out[at:at] = block
        offset += len(block)
    for e in restore:
        if not e.get("raw"):  # recorded without its text: re-render the old value
            from gban import setup as setup_mod
            render = (setup_mod._render_codex_server if ".codex" in config.parts
                      else setup_mod._render_grok_server)
            joined = "".join(out).rstrip()
            out = [(joined + "\n\n" if joined else "") + render(e["key"][1], e["old"]) + "\n"]
    result = "".join(out)
    if not result.strip() and all(e.get("file_existed") is False for e in restore + remove):
        config.unlink()
        return
    _write_text(config, result, newline)


def _undo_json(config: Path, restore: list[dict], remove: list[dict]) -> None:
    blob = json.loads(config.read_text(encoding="utf-8"))
    newline = _newline_before(config, restore + remove)
    for e in restore:
        node = blob
        for part in e["key"][:-1]:
            node = node.setdefault(part, {})
        node[e["key"][-1]] = e["old"]
    for e in remove:
        trail = [blob]
        for part in e["key"][:-1]:
            trail.append(trail[-1][part])
        del trail[-1][e["key"][-1]]
        # The containers this entry needed go with it once empty (`projects.<repo>` for one).
        for depth in range(len(trail) - 1, 0, -1):
            if trail[depth] == {}:
                del trail[depth - 1][e["key"][depth - 1]]
            else:
                break
    # The form `gban setup` writes the file in: undo adds no reformatting of its own.
    _write_text(config, json.dumps(blob, indent=2, sort_keys=True) + "\n", newline)


# ---- undo ---------------------------------------------------------------------------------------

class NotAdopted(Exception):
    """There is no adopt to undo here."""


def load(repo: Path) -> Manifest:
    """The newest adopt not yet undone. Raises NotAdopted, or ValueError for a manifest that
    cannot be read (undo will not guess what an unreadable record changed)."""
    repo = repo.resolve()
    path = current(repo)
    if path is None:
        raise NotAdopted(f"{repo} has no adopt to undo (no manifest under {repo / ROOT})")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"the adopt manifest {path} cannot be read ({exc}); nothing was "
                         "changed") from exc
    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        raise ValueError(f"the adopt manifest {path} is not one this gban reads; nothing "
                         "was changed")
    return Manifest(repo, path.parent, data)


def _left(result: dict, what: str, **fields) -> None:
    result["left"].append({"what": what, **fields})


def _remove_empty_parents(path: Path, repo: Path) -> None:
    parent = path.parent
    while parent != repo and repo in parent.parents:
        try:
            parent.rmdir()
        except OSError:
            return
        parent = parent.parent


def _gitignore_trim(m: Manifest, rec: dict) -> dict | None:
    """`.gitignore` changed since the adopt: what it reads as once it loses only the lines the
    adopt added, or None when it holds none of them. Reads, writes nothing."""
    from gban.gitignore import HEADER
    target = m.repo / rec["path"]
    before = b""
    if rec.get("copy"):
        before = (m.dir / rec["copy"]).read_bytes()
    kept_before = set(before.decode("utf-8", "replace").splitlines())
    added = set(m.data.get("gitignore_lines") or []) | {HEADER}
    # The line ending it had before the adopt (`gitignore.ensure` rewrote it with the
    # platform's); the one it has now when the adopt created it.
    newline = (_newline(m.dir / rec["copy"]) if rec.get("copy") else None) or _newline(target)
    text = target.read_text(encoding="utf-8")
    keep: list[str] = []
    dropped = 0
    for line in text.splitlines():
        if line in kept_before or line not in added:
            keep.append(line)
            continue
        dropped += 1
        if line == HEADER and keep and keep[-1] == "":
            keep.pop()  # the blank line `gitignore.ensure` put before its block
    if not dropped:
        return None
    body = "\n".join(keep).rstrip("\n")
    return {"text": body + "\n" if body else "", "newline": newline,
            "removed": sorted(added - kept_before)}


def decide_files(m: Manifest) -> list[dict]:
    """What undo does to each repo file the adopt recorded — the one place it is decided, read
    by the preview and acted on by `undo` (GRPH-2441). `action` is `restore` (put back the
    bytes from before), `delete` (the adopt created it), `trim` (`.gitignore` changed since:
    only the adopt's lines go), `leave` (changed since the adopt wrote it) or `none` (already
    as it was). Reads, writes nothing."""
    out: list[dict] = []
    for rec in m.data["files"]:
        target = m.repo / rec["path"]
        now = _sha(target.read_bytes()) if target.is_file() else None
        before, written = rec.get("sha256_before"), rec.get("sha256_after")
        d = {"path": rec["path"], "sha256_before": before, "sha256_written": written,
             "sha256_now": now, "_rec": rec}
        if now == before:
            d["action"] = "none"  # never written, or already back
        elif (written is not None and now == written) or (written is None and now is None):
            d["action"] = "restore" if rec.get("existed") else "delete"
        elif rec["path"] == ".gitignore" and target.is_file() and (
                trim := _gitignore_trim(m, rec)) is not None:
            d.update(action="trim", _trim=trim, gitignore_removed=trim["removed"])
        else:
            d["action"] = "leave"
        out.append(d)
    return out


def decide_entries(m: Manifest) -> list[dict]:
    """What undo does to each home-config entry the adopt wrote: `restore` (the value from
    before), `remove` (the adopt added it), `leave` (changed since — another adopt, or by
    hand) or `none` (already as it was). Reads, writes nothing."""
    out: list[dict] = []
    for e in m.data.get("home_entries") or []:
        if not e.get("written"):
            continue  # planned, never reached
        value, present = read_entry(Path(e["config"]), e["key"])
        now = _vsha(value) if present else None
        old_sha = _vsha(e["old"]) if e.get("action") == "replace" else None
        written = e.get("written_sha", "?")
        d = {"entry": f"{e['config']}: {'.'.join(e['key'])}", "config": e["config"],
             "sha256_written": e.get("written_sha"), "sha256_now": now, "_rec": e}
        if now == old_sha:
            d["action"] = "none"
        elif present and now == written:
            d["action"] = "restore" if e.get("action") == "replace" else "remove"
        else:
            d["action"] = "leave"
        out.append(d)
    return out


def decide_credential(m: Manifest) -> dict | None:
    """`revoke` a credential this adopt minted; `keep` one it reused; None when it has none."""
    cred = m.data.get("credential") or {}
    if not cred.get("id"):
        return None
    return {"id": cred["id"], "action": "keep" if cred.get("reused") else "revoke"}


def _public(d: dict) -> dict:
    return {k: v for k, v in d.items() if not k.startswith("_")}


def preview(m: Manifest) -> dict:
    """Everything `undo` would do, from the same decisions it acts on; nothing is changed
    (GRPH-2441). Files and entries already as they were are not listed."""
    files = [_public(d) for d in decide_files(m) if d["action"] != "none"]
    entries = [_public(d) for d in decide_entries(m) if d["action"] != "none"]
    return {"manifest": str(m.path),
            "files": files, "entries": entries,
            "services": [{"name": s["name"], "unit": s["unit"]}
                         for s in m.data.get("services") or []],
            "credential": decide_credential(m)}


def _left(result: dict, what: str, **fields) -> None:
    result["left"].append({"what": what, **fields})


def _remove_empty_parents(path: Path, repo: Path) -> None:
    parent = path.parent
    while parent != repo and repo in parent.parents:
        try:
            parent.rmdir()
        except OSError:
            return
        parent = parent.parent


def _undo_files(m: Manifest, result: dict) -> None:
    for d in decide_files(m):
        rec, action = d["_rec"], d["action"]
        target = m.repo / rec["path"]
        if action == "restore":
            copy = m.dir / rec["copy"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(copy.read_bytes())
            shutil.copymode(copy, target)
            result["restored"].append(rec["path"])
            if rec["path"] == ".gitignore":
                result["gitignore_removed"] = list(m.data.get("gitignore_lines") or [])
        elif action == "delete":
            target.unlink()
            _remove_empty_parents(target, m.repo)
            result["deleted"].append(rec["path"])
        elif action == "trim":
            trim = d["_trim"]
            _write_text(target, trim["text"], trim["newline"])
            result["gitignore_removed"] = trim["removed"]
            _left(result, "file", path=rec["path"], sha256_written=d["sha256_written"],
                  sha256_now=d["sha256_now"],
                  note="changed after the adopt; only the lines it added were removed")
        elif action == "leave":
            _left(result, "file", path=rec["path"], sha256_before=d["sha256_before"],
                  sha256_written=d["sha256_written"], sha256_now=d["sha256_now"],
                  note="changed since the adopt wrote it; left as it is")


def _undo_entries(m: Manifest, result: dict) -> None:
    by_config: dict[str, tuple[list, list]] = {}
    for d in decide_entries(m):
        if d["action"] in ("restore", "remove"):
            restore, remove = by_config.setdefault(d["config"], ([], []))
            (restore if d["action"] == "restore" else remove).append(d["_rec"])
        elif d["action"] == "leave":
            _left(result, "entry", entry=d["entry"], sha256_written=d["sha256_written"],
                  sha256_now=d["sha256_now"],
                  note="changed since this adopt wrote it (another adopt, or by hand); "
                       "left as it is")
    for config_s, (restore, remove) in by_config.items():
        config = Path(config_s)
        (_undo_toml if _is_toml(config) else _undo_json)(config, restore, remove)
        result["entries_restored"] += [f"{config_s}: {'.'.join(e['key'])}" for e in restore]
        result["entries_removed"] += [f"{config_s}: {'.'.join(e['key'])}" for e in remove]


def _uninstall_service(name: str, unit: str) -> list[str]:
    if name == "harness bridge":
        from gban import harness
        return harness.uninstall() or [unit]
    if name == "code map service":
        from gban import codemap_service
        # The unit's stem carries the label prefix (`dev.graphban.codemap.<id>`, or
        # `gban-codemap-<id>` under systemd); `uninstall` takes the bare service id.
        sid = Path(unit).stem
        for prefix in (codemap_service.LABEL_PREFIX + ".", codemap_service.UNIT_PREFIX):
            if sid.startswith(prefix):
                sid = sid[len(prefix):]
        return codemap_service.uninstall(sid) or [unit]
    raise ValueError(f"no uninstaller for {name!r}")


def _rmtree(folder: Path) -> None:
    """Remove the manifest folder. Its byte copies keep the mode of the files they copied, and
    a read-only one (a Windows read-only attribute) refuses deletion until it is made writable."""
    def retry(fn, path, exc):
        os.chmod(path, 0o700)
        fn(path)
    shutil.rmtree(folder, onexc=retry)


def undo(m: Manifest, *, revoke=None, uninstall=_uninstall_service, export=None,
         archive=None, unlink=None) -> dict:
    """Reverse one adopt. Every step is attempted; a step that fails is recorded under
    `failed` and the manifest folder stays, so the undo can be run again — everything already
    back reads as back and is skipped.

    The manifest folder is removed last, and only when every step succeeded (GRPH-2418): it
    holds the only copy of what the repo looked like before, so a partial undo keeps it and
    names it under `manifest_kept`.

    `revoke(key_id)` revokes the adopt's credential on the server; `export()` writes the
    project's rules into the agent instructions and returns the path; `archive()` archives
    the server project — never a delete, which would free its id and tag for reuse
    (GRPH-2500) — and runs only once everything else is back. `unlink(project, repo_url)`
    removes the repository this adopt appended to an existing project's list (GRPH-2689).
    All are passed in so this module never imports a server client.
    """
    result: dict = {"manifest": str(m.path), "restored": [], "deleted": [], "left": [],
                    "entries_restored": [], "entries_removed": [], "gitignore_removed": [],
                    "services_removed": [], "credential": None, "exported": None, "failed": [],
                    "project_archived": False, "repo_removed": None,
                    "manifest_removed": False, "manifest_kept": None}

    def step(name, fn):
        try:
            fn()
        except Exception as exc:  # one failed step does not stop the others
            result["failed"].append({"step": name, "error": f"{type(exc).__name__}: {exc}"})

    if export is not None:
        def do_export():
            result["exported"] = str(export())
        step("export", do_export)
    step("repo files", lambda: _undo_files(m, result))
    step("home configs", lambda: _undo_entries(m, result))
    for svc in m.data.get("services") or []:
        def do_service(svc=svc):
            result["services_removed"].append(
                {"name": svc["name"], "removed": uninstall(svc["name"], svc["unit"])})
        step(f"service {svc['name']}", do_service)
    cred = decide_credential(m) or {}
    if cred.get("action") == "revoke":
        def do_revoke():
            revoke(cred["id"])
            result["credential"] = {"id": cred["id"], "revoked": True}
        if revoke is None:
            result["failed"].append({"step": "credential", "error": "no server to revoke on"})
        else:
            step("credential", do_revoke)
    elif cred:
        result["credential"] = {"id": cred["id"], "revoked": False,
                                "note": "reused, not minted by this adopt; kept"}
    added = m.data.get("repo_added") if isinstance(m.data.get("repo_added"), dict) else None
    if added and not added.get("removed_at"):
        def do_unlink():
            unlink(added["id"], added["repo_url"])
            added["removed_at"] = _iso()
            m.save()
            result["repo_removed"] = {"project": added["id"], "repo_url": added["repo_url"]}
        if unlink is None:
            result["failed"].append({"step": "project repository",
                                     "error": "no server to remove the repository on"})
        else:
            step("project repository", do_unlink)
    if archive is not None and not result["failed"]:
        def do_archive():
            archive()
            result["project_archived"] = True
        step("archive project", do_archive)
    if result["failed"]:
        result["manifest_kept"] = str(m.dir)
        return result

    def remove_manifest():
        # Marked undone first: a folder that cannot be fully removed must not read as an
        # adopt still to undo (every step already ran), only as a folder to delete by hand.
        m.data["undone_at"] = _iso()
        m.data["undo"] = {k: result[k] for k in ("left", "credential", "exported")}
        m.save()
        _rmtree(m.dir)
        _remove_empty_parents(m.dir, m.repo)
        result["manifest_removed"] = True
    step("manifest folder", remove_manifest)
    if not result["manifest_removed"]:
        result["manifest_kept"] = str(m.dir)
    return result


# ---- --export: the project's rules in plain words -----------------------------------------------

EXPORT_START = "<!-- graphban:rules:start -->"
EXPORT_END = "<!-- graphban:rules:end -->"


def instructions_file(repo: Path) -> Path:
    """AGENTS.md if present, else CLAUDE.md, else a new AGENTS.md."""
    for name in ("AGENTS.md", "CLAUDE.md"):
        if (repo / name).is_file():
            return repo / name
    return repo / "AGENTS.md"


def render_rules(project: str, rules: list[dict]) -> str:
    lines = [EXPORT_START, f"## Rules kept from Graphban ({project})", "",
             "Written by `gban adopt --undo --export` when this repo left Graphban. Nothing "
             "enforces these any more; they are the rules the project ran under.", ""]
    for r in rules:
        title = str(r.get("title") or r.get("id") or "").strip()
        summary = " ".join(str(r.get("summary") or "").split())
        how = r.get("enforcement")
        lines.append(f"- **{title}**" + (f" — {summary}" if summary else "")
                     + (f" ({how})" if how else ""))
    if not rules:
        lines.append("- (the project had no rules)")
    lines.append(EXPORT_END)
    return "\n".join(lines) + "\n"


def write_export(repo: Path, section: str) -> Path:
    """Put `section` in the marked block of the instructions file, replacing an earlier one."""
    path = instructions_file(repo)
    newline = _newline(path)  # the file's own line ending stays; a new file takes the platform's
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    if EXPORT_START in text and EXPORT_END in text.split(EXPORT_START, 1)[1]:
        head, rest = text.split(EXPORT_START, 1)
        tail = rest.split(EXPORT_END, 1)[1].lstrip("\n")
        text = head + section + tail
    else:
        text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + section
    _write_text(path, text, newline)
    return path
