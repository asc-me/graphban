"""Where `gban` keeps its two facts, and why they are two files (PRD-40 D3, D10).

`~/.graphban/` is shared with `graphban`, the operator's database-side tool, and the sharing
stops at the directory. `gban` reads `gban.json` (`url`, `project`) and `session.json` (a refresh
token) and **never opens `config.json`**, which is `graphban`'s and may hold a database link.

A third file, `supervisor.json`, holds the project-scoped **agent** keys `gban setup` minted
(`gb_sk_…`). It is not the login session. `gban fleet` / `gban doctor` hand that key to
`gbfleet`; feeding the refresh token instead is how a working session produces "session
expired" on the supervisor (GRPH-782).

The grill made that stricter than the draft. Reading `config.json` and ignoring the keys it did
not recognise would have been true and insufficient: the risk is not misreading a database
password, it is that password living in a file which now has a second consumer and a second
reason to be copied onto another machine. `graphban` runs in a container against a database;
`gban` runs on a laptop against HTTP; the credential that must not cross that line lives in its
own file, so copying a config never carries it.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

#: The directory both tools use. Shared deliberately — a person has one Graphban.
HOME_ENV = "GRAPHBAN_HOME"

#: `gban`'s own settings. NOT `config.json`, which belongs to `graphban` (D10).
SETTINGS_FILE = "gban.json"

#: The refresh token, alone in its own file so that copying settings never carries it.
SESSION_FILE = "session.json"

#: Project-scoped agent keys `gban setup` minted. Next to the session, never inside it —
#: a refresh token and a `gb_sk_…` are different credentials, and mixing them is the
#: remaining hole GRPH-782 was reopened for.
SUPERVISOR_KEYS_FILE = "supervisor.json"

#: `graphban`'s file. Named here only so the test that asserts `gban` never opens it has
#: something to name, and so a reader knows the omission is deliberate.
NOT_OURS = "config.json"

#: What a minted agent key looks like. `gbfleet` wants this; a user refresh token is not it.
AGENT_KEY_PREFIX = "gb_sk_"

URL_ENV = "GRAPHBAN_URL"
PROJECT_ENV = "GRAPHBAN_PROJECT"
API_KEY_ENV = "GRAPHBAN_API_KEY"

#: Owner read/write and nothing else. A credential at rest gets the same mode the seat files
#: in `gbfleet` get, for the same reason.
PRIVATE = stat.S_IRUSR | stat.S_IWUSR


def home() -> Path:
    return Path(os.environ.get(HOME_ENV) or (Path.home() / ".graphban"))


def _read(path: Path) -> dict:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # A missing file and an unreadable one are the same to a caller that has a default,
        # and neither is worth a traceback in front of somebody trying to log in.
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _write(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic (GRPH-2299 D6): a temp file in the same directory, created private BEFORE anything
    # is written to it, then renamed over the target. A reader sees the old file or the new one,
    # never a half-written key, and the credential is never on disk under a wider mode.
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, PRIVATE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=1, sort_keys=True)
            fh.write("\n")
        _make_private(tmp)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    _make_private(path)
    return path


def _make_private(path: Path) -> None:
    """Owner-only, including on Windows where `chmod 0600` is a no-op (GRPH-855)."""
    os.chmod(path, PRIVATE)
    if os.name != "nt":
        return
    user = os.environ.get("USERNAME") or ""
    if not user:
        return
    subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(F)"],
        capture_output=True, text=True, timeout=30,
    )
    listing = subprocess.run(
        ["icacls", str(path)], capture_output=True, text=True, timeout=30,
    )
    if listing.returncode != 0:
        return
    me = user.casefold()
    prefix = str(path)
    for line in listing.stdout.splitlines():
        if ":(" not in line:
            continue
        principal = line.split(":(")[0].strip()
        if principal.lower().startswith(prefix.lower()):
            principal = principal[len(prefix):].strip()
        if not principal:
            continue
        if principal.rsplit("\\", 1)[-1].casefold() == me:
            continue
        subprocess.run(
            ["icacls", str(path), "/remove", principal],
            capture_output=True, text=True, timeout=30,
        )


def is_private(path: Path) -> bool:
    """Whether `path` is owner-only. POSIX is the mode bits; Windows is the ACL.

    Asserting `st_mode == 0o600` goes red on NTFS for a reason that has nothing to do
    with whether anyone else can read the file (GRPH-855).
    """
    path = Path(path)
    if os.name != "nt":
        try:
            return stat.S_IMODE(path.stat().st_mode) == PRIVATE
        except OSError:
            return False
    user = (os.environ.get("USERNAME") or "").casefold()
    listing = subprocess.run(
        ["icacls", str(path)], capture_output=True, text=True, timeout=30,
    )
    if listing.returncode != 0:
        return False
    prefix = str(path)
    saw_owner = False
    for line in listing.stdout.splitlines():
        if ":(" not in line:
            continue
        principal = line.split(":(")[0].strip()
        if principal.lower().startswith(prefix.lower()):
            principal = principal[len(prefix):].strip()
        if not principal:
            continue
        account = principal.rsplit("\\", 1)[-1].casefold()
        if account == user:
            saw_owner = True
            continue
        return False
    return saw_owner


def settings() -> dict:
    return _read(home() / SETTINGS_FILE)


def save_settings(**values: str) -> Path:
    merged = {k: v for k, v in {**settings(), **values}.items() if v}
    return _write(home() / SETTINGS_FILE, merged)


def session() -> dict:
    return _read(home() / SESSION_FILE)


def save_session(refresh_token: str, *, user: str = "") -> Path:
    return _write(home() / SESSION_FILE,
                  {"refresh_token": refresh_token, "user": user})


def clear_session() -> bool:
    path = home() / SESSION_FILE
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def _agent_key(value: str) -> str:
    value = (value or "").strip()
    return value if value.startswith(AGENT_KEY_PREFIX) else ""


def save_supervisor_key(project: str, key: str, *, remotes: list[str] | None = None,
                        names: list[str] | None = None, repo: str = "") -> Path | None:
    """Store the project-scoped agent key `gban setup` minted. Refuses a refresh token.

    Keys stay one per project: a second repository adds its project's key and leaves the
    others in place. Beside the key goes what `gban mcp` needs to find the project from a
    directory without asking the server: the repository's git remotes and names, accumulated
    across setups (a project may be set up from several checkouts).
    """
    key = _agent_key(key)
    if not project or not key:
        return None
    blob = _read(home() / SUPERVISOR_KEYS_FILE)
    keys = blob.get("keys") if isinstance(blob.get("keys"), dict) else {}
    keys[project] = key
    where = blob.get("projects") if isinstance(blob.get("projects"), dict) else {}
    row = where.get(project) if isinstance(where.get(project), dict) else {}
    for field, more in (("remotes", remotes), ("names", names)):
        have = [str(x) for x in (row.get(field) or [])]
        row[field] = have + [x for x in (more or []) if x and x not in have]
    if repo:
        have = [str(x) for x in (row.get("repos") or [])]
        row["repos"] = have + ([repo] if repo not in have else [])
    where[project] = row
    return _write(home() / SUPERVISOR_KEYS_FILE, {**blob, "keys": keys, "projects": where})


def replace_agent_key(old: str, new: str) -> list[str]:
    """Write a renewed key where the idled-out one was (GRPH-P137): every project whose
    stored key is `old` now holds `new`. Returns those projects; empty when `old` was not
    stored here (it came from the environment), and then nothing is written."""
    old, new = _agent_key(old), _agent_key(new)
    if not old or not new:
        return []
    blob = _read(home() / SUPERVISOR_KEYS_FILE)
    keys = blob.get("keys") if isinstance(blob.get("keys"), dict) else {}
    hit = [project for project, value in keys.items() if value == old]
    if not hit:
        return []
    for project in hit:
        keys[project] = new
    _write(home() / SUPERVISOR_KEYS_FILE, {**blob, "keys": keys})
    return hit


def supervisor_projects() -> dict[str, dict]:
    """`{project: {remotes, names, repos}}` for every project setup stored a key for."""
    blob = _read(home() / SUPERVISOR_KEYS_FILE)
    where = blob.get("projects") if isinstance(blob.get("projects"), dict) else {}
    return {p: r for p, r in where.items() if isinstance(r, dict)}


def stored_supervisor_key(project: str) -> str:
    """The agent key setup stored for this project, or empty. Never reads `session.json`."""
    if not project:
        return ""
    blob = _read(home() / SUPERVISOR_KEYS_FILE)
    keys = blob.get("keys") if isinstance(blob.get("keys"), dict) else {}
    return _agent_key(str(keys.get(project) or ""))


def stored_supervisor_keys() -> dict[str, str]:
    """`{project: key}` for every agent key setup stored."""
    blob = _read(home() / SUPERVISOR_KEYS_FILE)
    keys = blob.get("keys") if isinstance(blob.get("keys"), dict) else {}
    return {p: k for p, k in ((p, _agent_key(str(v or ""))) for p, v in keys.items()) if p and k}


def key_print(key: str) -> str:
    """A key's fingerprint for the adoption bookkeeping below. Never the key itself."""
    import hashlib

    return hashlib.sha256(key.encode()).hexdigest()[:16]


#: GRPH-2722 bookkeeping in `supervisor.json`, by fingerprint: keys that need no adoption
#: (already owned, or dead on the server) and when an adoption of a key was last tried.
_SETTLED = "settled_keys"
_TRIED = "adoption_tried_at"


def key_settled(key: str) -> bool:
    blob = _read(home() / SUPERVISOR_KEYS_FILE)
    return key_print(key) in [str(x) for x in (blob.get(_SETTLED) or [])]


def settle_key(key: str) -> None:
    blob = _read(home() / SUPERVISOR_KEYS_FILE)
    have = [str(x) for x in (blob.get(_SETTLED) or [])]
    mark = key_print(key)
    if mark not in have:
        _write(home() / SUPERVISOR_KEYS_FILE, {**blob, _SETTLED: (have + [mark])[-200:]})


def adoption_tried_at(key: str) -> float:
    blob = _read(home() / SUPERVISOR_KEYS_FILE)
    tried = blob.get(_TRIED) if isinstance(blob.get(_TRIED), dict) else {}
    try:
        return float(tried.get(key_print(key)) or 0)
    except (TypeError, ValueError):
        return 0.0


def note_adoption_tried(key: str, when: float) -> None:
    blob = _read(home() / SUPERVISOR_KEYS_FILE)
    tried = blob.get(_TRIED) if isinstance(blob.get(_TRIED), dict) else {}
    _write(home() / SUPERVISOR_KEYS_FILE, {**blob, _TRIED: {**tried, key_print(key): when}})


def replace_supervisor_key(project: str, old: str, new: str) -> bool:
    """Swap `old` for `new` under `project`, only if the file still holds `old` (GRPH-2722).

    Atomic like every write here. False when another process changed the entry meanwhile —
    the file decides which key is used, and a newer write wins over this swap."""
    new = _agent_key(new)
    blob = _read(home() / SUPERVISOR_KEYS_FILE)
    keys = blob.get("keys") if isinstance(blob.get("keys"), dict) else {}
    if not new or str(keys.get(project) or "") != old:
        return False
    keys[project] = new
    have = [str(x) for x in (blob.get(_SETTLED) or [])]
    settled = have + ([key_print(new)] if key_print(new) not in have else [])
    _write(home() / SUPERVISOR_KEYS_FILE, {**blob, "keys": keys, _SETTLED: settled[-200:]})
    return True


def resolve(flag: str | None, env: str, key: str) -> str:
    """D10's precedence, in one place: flag, then environment, then the settings file.

    One function rather than three lookups at each call site, because a precedence that is
    re-implemented per option is one that will eventually differ per option.
    """
    return (flag or os.environ.get(env) or settings().get(key) or "").strip()
