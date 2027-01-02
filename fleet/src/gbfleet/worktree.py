"""One worker, one worktree, one branch — created and removed by the supervisor.

PRD-22 D-g. Graphban keeps its hands clean here: `worktree` and `branch` stay
self-reported strings on the server, `branch_orphaned` stays informational, and
PRD-17's "touching git at all" non-goal binds the *server*. The supervisor is a client
and may run git; that is most of why it exists.

The reason never to delete a dirty worktree is that uncommitted work is unrecoverable.
So commit it, and that reason evaporates. The supervisor never judges content: at reap
it classifies, and a dirty tree becomes a WIP commit on the worker's own branch.
Nothing is destroyed, the work is in git and recoverable indefinitely, and the cost is
a branch rather than a working tree.

Nothing here deletes on a timer, in any form. A timer that removes uncommitted work is
the tool this PRD refused, running slower.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import signal
import subprocess
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import hostos

BRANCH_PREFIX = "gb/"

#: Bound on every git command that can talk to a remote, and on `_git` (push goes
#: through it). A fetch with no timeout is a waitpid the until loop never leaves
#: (GRPH-1786). Two minutes is the same bound `propose` already uses for `git fetch`.
GIT_NETWORK_TIMEOUT = 120.0

#: Credential files a vendor forces INSIDE the worktree (PRD-22 D-f). Cursor has no
#: per-invocation config flag and reads `.cursor/mcp.json` from the project directory,
#: and each child's worktree is its own project directory — so this is where a live
#: seat ends up. Every other vendor takes a path to a private temp file outside the
#: tree. Adapters extend this list (GRPH-449); it is declared here because salvage
#: must know it before any adapter exists.
SEAT_FILES: tuple[str, ...] = (
    ".cursor/mcp.json", ".grok/config.toml", ".grok/mcp.json", ".gbfleet-instruction",
    ".agents/mcp_config.json",
)

#: `.grok/mcp.json` is in that tuple but nothing writes it any more. It is kept because
#: a worktree left behind by a gbfleet from before GRPH-575 still has one, with a live
#: key in it, and salvage running from this version would otherwise commit it. Removing
#: the entry costs a credential leak in exactly the case nobody would test.

#: `.gbfleet-instruction` is in that tuple for the same reason as the Cursor config and
#: it is easier to miss: it carries the enrolment CODE, because the code is an argument
#: to `register_agent` rather than a config value, and putting it on argv would publish
#: it to every `ps` on the machine. So it goes in the worktree — which makes the tree
#: dirty, which triggers salvage, which would commit a live credential. It is excluded
#: and verified with the rest.



class GitError(RuntimeError):
    pass


class WorkspaceUnwritable(GitError):
    """The worktree pool cannot be created. Not a git bug — `--workspace` is wrong.

    The measured case (GRPH-826): Grok's sandbox cannot write gbfleet's sibling default,
    and spawn reported `git worktree add` 128. The planner retried git. The flag is
    `--workspace`.
    """


class SeatPathIsTracked(GitError):
    """The repository itself commits a file the supervisor must write a seat into.

    There is no safe way through, which is why this refuses rather than choosing one:

    * write the seat and the repository's own file is destroyed. `seat.write` truncates,
      and these paths are not only credentials — `.grok/config.toml` is where a repo
      states its `[permission]` rules, so a committed `deny` rule protecting the repo
      would be removed by the supervisor without a word. It would not even show up as a
      modification, because `SEAT_FILES` is excluded from salvage on purpose.
    * skip the seat and the child starts with no tools and no error, which is the exact
      failure GRPH-575 was about.

    Refusing is loud and takes ten seconds to fix. Either alternative is silent and
    changes what the worker is allowed to do.
    """


class ResumeFailed(RuntimeError):
    """Could not check out the branch this spawn meant to resume.

    A salvage with no item of its own may still spawn from HEAD. An item that
    already has a branch must not (GRPH-1785): the caller leaves it claimable
    instead of starting the child on some other branch.

    `fetch_failed` is a fetch that did not answer (timeout, refusal, no tracking
    ref). That is not "the branch is gone": the work may still be on the remote,
    and a caller that treats it as no prior work cuts a fresh branch over it
    (GRPH-3329). A branch git reports missing stays `fetch_failed` false.
    """

    def __init__(self, message: str, *, fetch_failed: bool = False) -> None:
        super().__init__(message)
        self.fetch_failed = fetch_failed


class BranchExists(RuntimeError):
    """Refuse to spawn onto a branch somebody else already owns.

    Never force and never auto-suffix: both silently attach a worker to somebody
    else's history, and the second one also makes the branch name stop identifying
    the agent, which is the only thing it is for.
    """


class PathOccupied(GitError):
    """The slot path is taken by something this cut will not move (GRPH-2679).

    A dirty worktree, a seat file, or a directory that is not a worktree of this
    clone stays where it is. The slot loop asks for another path. A clean
    worktree of another branch is moved aside instead, and does not raise this.
    """

    def __init__(self, path: Path, detail: str) -> None:
        self.path = Path(path)
        super().__init__(detail)


class WorktreeUnavailable(RuntimeError):
    """No slot path could be cut (GRPH-2679). The drain posts a notice; the item is not left next in silence.

    Not a `GitError`: the slot loop's broad handler would record that as a
    config failure and the only trace would be a log line.
    """

    def __init__(self, item: str, path: Path, detail: str = "") -> None:
        self.item = item
        self.path = Path(path)
        super().__init__(detail or f"{item}: no worktree at {path}")


class RemoteBranchTaken(BranchExists):
    """This name is already on the remote. The slot loop takes the next one.

    A local collision and a remote collision are the same refusal (GRPH-1088). The
    subclass is how the slot loop records WHY — a push onto the old name can
    fast-forward when the old tip is an ancestor of the new cut, so the refusal
    has to happen here, at the name. An `ls-remote` that fails is not this class:
    that is unknown, and `create` raises `GitError` so the wave stops on one line
    instead of burning every slot.
    """


@dataclass(frozen=True)
class RemoteName:
    """Whether `branch` is already a head on the remote.

    `known=False` means the question was not answered. That is not "the name is
    free". A repository with no remote is known: there is nowhere for the name
    to already be.
    """

    known: bool
    exists: bool
    remote: str = ""
    sha: str = ""
    reason: str = ""


class Disposition(str, Enum):
    """What became of a worktree at reap. Four outcomes, deliberately.

    Collapsing any pair of these is how disk fills while every log line reads fine.
    `ONLY_CREDENTIAL` in particular is NOT clean: the tree was non-empty, and the one
    thing in it was a live seat.
    """

    CLEAN = "clean"
    SALVAGED = "salvaged"
    ONLY_CREDENTIAL = "only_credential"
    LEFT_DIRTY = "left_dirty"


def _note_git_timeout(args: list[str]) -> None:
    from . import observe

    observe.emit(
        "git_timeout",
        argv=" ".join(args[:6]),
        timeout=GIT_NETWORK_TIMEOUT,
    )


#: Where the supervisor's shared ssh connections live (GRPH-2491). `None` is
#: `~/.config/gbfleet/ssh`. A directory too deep for a unix socket path is not used, and
#: git opens its own connections as before (`_SOCKET_NAME_ROOM`).
SSH_CONTROL_DIR: Path | None = None

#: How long a shared connection outlives its last git call. Long enough to span the gap
#: between two drain passes, short enough that a stopped supervisor leaves nothing behind
#: for long.
SSH_CONTROL_PERSIST = "300"

#: The longest unix socket path the kernel takes, short of its NUL: `sun_path` is 104
#: bytes on macOS (108 on Linux; the smaller one is used everywhere).
_SOCKET_PATH_MAX = 103

#: How many characters of a connection's fingerprint go in its socket's name (GRPH-3106).
#: Five base32 characters are 25 bits, and they only have to tell apart the few aliases and
#: keys one person uses for one host. Each one more is a home directory that can no longer
#: hold a socket.
_SOCKET_FINGERPRINT = 5

#: What ssh puts after the directory: `/`, the fingerprint and its `-`, the 40-character
#: `%C` hash, and the `.<16 random characters>` it binds the master socket under before renaming it into
#: place. Leaving the suffix out of the sum lets through a directory whose socket ssh
#: then refuses ("path too long for Unix domain socket"); ssh carries on without the
#: shared connection, with that line in every git call's stderr.
_SOCKET_NAME_ROOM = 1 + _SOCKET_FINGERPRINT + 1 + 40 + 17
_ssh_command_cache: dict[str, str | None] = {}


def _ssh_url(url: str) -> bool:
    """True for `ssh://…`, `git+ssh://…` and scp-like `user@host:path`. Not a local path."""
    url = url.strip()
    if "://" in url:
        return url.split("://", 1)[0].lower() in ("ssh", "git+ssh", "ssh+git")
    if not url or url.startswith(("/", ".", "~")):
        return False
    head, colon, _ = url.partition(":")
    # A Windows drive (`C:\…`) is one letter; an scp host is not.
    return bool(colon) and "/" not in head and len(head) > 1


def _ssh_destination(url: str) -> tuple[str, str] | None:
    """`(destination, port)` as git hands them to ssh for this ssh URL, or None.

    `destination` keeps the `user@` and the host as written, alias included; `port` is ""
    when the URL names none. None for a URL with no usable host, and for a host or user
    starting with `-`, which ssh would read as an option (git refuses those too).
    """
    url = url.strip()
    if "://" in url:
        authority = url.split("://", 1)[1].split("/", 1)[0]
        scp = False
    else:
        # `host:path`, `user@[::1]:path` and `[user@host:port]:path`.
        bracket = re.match(r"[^\[\]:/]*\[[^\]]*\]", url)
        authority = bracket.group(0) if bracket else url.partition(":")[0]
        scp = True
    user, at, host = authority.rpartition("@")
    if scp and authority.startswith("[") and authority.endswith("]"):
        user, at, host = authority[1:-1].rpartition("@")
        if host.count(":") > 1:
            host = f"[{host}]"
    port = ""
    if host.startswith("["):
        host, _, after = host[1:].partition("]")
        port = after.lstrip(":")
    else:
        host, _, port = host.partition(":")
    if not host or host.startswith("-") or user.startswith("-"):
        return None
    if port and not port.isdigit():
        return None
    return f"{user}{at}{host}", port


def _ssh_identity(cwd: str, destination: str, port: str) -> tuple[tuple[str, ...], str] | None:
    """`(endpoint, fingerprint)` of the connection ssh would open, or None if ssh won't say.

    `endpoint` is the resolved host name, port and user: all that `%C` knows. The
    fingerprint covers the alias and everything `ssh -G` resolves for it, the identity
    files included, so two connections with one fingerprint are interchangeable.
    `ssh -G` reads the config and connects to nothing.
    """
    command = ["ssh", "-G", *(["-p", port] if port else []), destination]
    try:
        answer = subprocess.run(
            command, cwd=cwd, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if answer.returncode != 0:
        return None
    resolved = dict(line.partition(" ")[::2] for line in answer.stdout.splitlines())
    endpoint = tuple(resolved.get(name, "") for name in ("hostname", "port", "user"))
    if not all(endpoint):
        return None
    alias = destination.rpartition("@")[2]
    digest = hashlib.sha256(f"{alias}\n{answer.stdout}".encode()).digest()
    return endpoint, base64.b32encode(digest).decode().lower()[:_SOCKET_FINGERPRINT]


def _connection_fingerprint(cwd: str, url: str) -> str | None:
    """What names the shared connection to `url` apart from others to the same host.

    None, so nothing is shared, when ssh cannot say which key it would use, or when
    another remote of this clone (a push URL with its own deploy key, say) reaches the same
    host, port and user some other way. One `GIT_SSH_COMMAND` serves every remote of the
    clone, and it cannot give those two different sockets.
    """
    wanted = _ssh_destination(url)
    if wanted is None:
        return None
    own = _ssh_identity(cwd, *wanted)
    if own is None:
        return None
    try:
        listed = subprocess.run(
            ["git", "remote", "-v"], cwd=cwd, capture_output=True, text=True, timeout=10,
        ).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return None
    others = set()
    for line in listed:
        # `<name>\t<url> (fetch)`, with `insteadOf` and `pushInsteadOf` applied.
        other = re.sub(r" \((?:fetch|push)\).*\Z", "", line.partition("\t")[2])
        if _ssh_url(other):
            others.add(_ssh_destination(other))
    for destination in others - {wanted, None}:
        found = _ssh_identity(cwd, *destination)
        if found is None or (found[0] == own[0] and found[1] != own[1]):
            return None
    return own[1]


def shared_ssh_command(cwd: Path | str) -> str | None:
    """The `GIT_SSH_COMMAND` that shares one ssh connection for `cwd`'s remote, or None.

    GRPH-2491. One cut opened a fresh ssh connection for the slot claim, another for the
    `ls-remote`, then more for the push and the release; with several drains cutting at
    once github.com stopped answering new connections ("banner exchange" timeouts). A
    ControlMaster under the supervisor's state dir lets every git call in the run ride
    one connection. None — leave git alone — when the user set `GIT_SSH_COMMAND`,
    `GIT_SSH` or `core.sshCommand` themselves, or the remote is not ssh.

    GRPH-3106. The socket is shared only by remotes ssh would reach the same way. `%C`
    hashes the resolved host, port and user, so two deploy keys behind two `Host` aliases
    of github.com had one socket, and whichever drain connected first chose the key for
    both. `_connection_fingerprint` goes in front of it.

    None on Windows too. A shared connection is a unix-domain socket: Win32-OpenSSH has
    no ControlMaster, and the ssh bundled with Git for Windows fails or hangs on one. The
    options there would turn a remote that sometimes times out into one that fails on
    every claim, read, push and release, so git keeps its own connections as before.
    """
    if hostos.WINDOWS:
        return None
    if os.environ.get("GIT_SSH_COMMAND") or os.environ.get("GIT_SSH"):
        return None
    key = str(cwd)
    if key in _ssh_command_cache:
        return _ssh_command_cache[key]
    command: str | None = None
    try:
        configured = subprocess.run(
            ["git", "config", "--get", "core.sshCommand"], cwd=key,
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
        url = subprocess.run(
            ["git", "ls-remote", "--get-url"], cwd=key,
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        configured, url = "", ""
    if not configured and _ssh_url(url):
        fingerprint = _connection_fingerprint(key, url)
        if fingerprint is not None:
            command = _control_master_command(fingerprint)
    _ssh_command_cache[key] = command
    return command


def _control_master_command(fingerprint: str) -> str | None:
    import shlex

    if SSH_CONTROL_DIR is not None:
        directory = Path(SSH_CONTROL_DIR)
    else:
        from .service import CONFIG_DIR

        directory = CONFIG_DIR / "ssh"
    if len(os.fsencode(str(directory))) + _SOCKET_NAME_ROOM > _SOCKET_PATH_MAX:
        return None
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        return None
    return (
        "ssh -o ControlMaster=auto "
        f"-o ControlPersist={SSH_CONTROL_PERSIST} "
        f"-o ControlPath={shlex.quote(str(directory / f'{fingerprint}-%C'))}"
    )


def git_env(cwd: Path | str, base: dict[str, str] | None = None) -> dict[str, str] | None:
    """The environment for a git call that may talk to `cwd`'s remote.

    `base` (default: this process's environment) with the shared ssh connection added
    when `shared_ssh_command` gives one, and the App token's `url.insteadOf` push rewrite
    when one is in use (GRPH-2632): a drain host pushes as the App over https, with no
    personal SSH key or PAT. None when there is nothing to add and no `base`, so
    `subprocess` inherits the environment as it always has.
    """
    from . import github_token, gitlab_remote

    command = shared_ssh_command(cwd)
    source = os.environ if base is None else base
    env = github_token.overlay_env(source, cwd)
    # GRPH-2862. A GitLab remote pushes with the installation holder's token.
    env = gitlab_remote.overlay_env(env, cwd)
    if command is not None:
        env = dict(env)
        env["GIT_SSH_COMMAND"] = command
    if env is source:
        return base
    return env


def _bounded_git(args: list[str], cwd: Path | str) -> subprocess.CompletedProcess[str]:
    """Run `args` and return. A timeout is a finished process with code 124, plus a log line.

    The until loop calls this on the thread that also polls. `subprocess.run` without
    a timeout is a wait that never becomes a log line.
    """
    from . import observe

    observe.touch_loop()
    try:
        return subprocess.run(
            args, cwd=str(cwd), capture_output=True, text=True,
            timeout=GIT_NETWORK_TIMEOUT, env=git_env(cwd),
        )
    except subprocess.TimeoutExpired:
        _note_git_timeout(args)
        return subprocess.CompletedProcess(
            args, 124, "", f"timed out after {GIT_NETWORK_TIMEOUT:g}s",
        )


def _git(cwd: Path | str, *args: str, check: bool = True) -> str:
    proc = _bounded_git(["git", *args], cwd)
    if proc.returncode == 124:
        if not check:
            return ""
        raise GitError(
            f"git {' '.join(args)} timed out after {GIT_NETWORK_TIMEOUT:g}s in {cwd}"
        )
    if check and proc.returncode != 0:
        raise GitError(
            f"git {' '.join(args)} failed in {cwd} ({proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.stdout


def agent_slug(agent_id: str) -> str:
    """The identifying half of a branch name — the WHOLE id, not a prefix of it.

    Truncating looks obviously right and is obviously wrong here. Server agent ids are
    `<TAG>-A<n>` (`services/keys.py:mint` via `tagging.render`: `GRPH-A7`,
    `GRPH-A1234`), so every id in a project shares a prefix and differs only in a
    trailing number. Cut at eight characters and `GRPH-A1234` becomes `grph-a12` —
    the same branch as `GRPH-A12`, reached the moment a project passes its hundredth
    agent. Two workers would then share a branch and each would be committing onto the
    other's history, which is the exact outcome D-g's refuse-never-force rule exists to
    prevent, arriving through the naming instead of through the refusal.

    Sanitising is not injective either (`GRPH-A1` and `GRPH.A1` both land on
    `grph-a1`), so the guarantee is not really in this function: `create` refuses a
    branch that already exists, and that refusal is what makes a collision loud rather
    than silent. Real ids come from one minter with one format and cannot collide here.
    """
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", agent_id).strip("-").lower()
    if not cleaned:
        raise ValueError(f"agent id {agent_id!r} has nothing usable in it")
    return cleaned


def wave_prefix(wave: str) -> str:
    """`gb/<wave>-`: the prefix every branch of this wave carries, on every host.

    Deliberately not `gb/<wave>-<host>-`. A listing or a prune under this prefix has to
    see legacy `gb/<wave>-<slot>` names and every host's `gb/<wave>-<host>-<slot>` names.
    The host id is added by `branch_name`, not by the prefix.
    """
    wave_part = re.sub(r"[^A-Za-z0-9]+", "-", wave).strip("-").lower()
    if not wave_part:
        raise ValueError(f"wave {wave!r} has nothing usable in it")
    return f"{BRANCH_PREFIX}{wave_part}-"


#: A host-qualified slot under `wave_prefix`: `<16+ even hex>-<digits>`. The same shape
#: `host_id._valid` accepts. Shorter than 16 and `gb/line-foo-1` (wave `line-foo`, slot 1)
#: would be read as wave `line`'s host `foo`.
_HOST_SLOT = re.compile(r"(?:[0-9a-f]{2}){8,}-\d+\Z")


def _host_slug(host: str) -> str:
    """The saved host id, unchanged, once it is one.

    Not truncated. Two machines that shared a prefix of the id would cut the same branch
    name, which is the collision the id is there to stop. A token that is not an id is
    refused rather than sanitised into a different name.
    """
    text = (host or "").strip().lower()
    if not _HOST_SLOT.fullmatch(f"{text}-1"):
        raise ValueError(f"host id {host!r} is not a saved host id")
    return text


def branch_name(wave: str, agent_id: str, host: str = "") -> str:
    """`gb/<wave>-<host>-<slot>` for a new cut, or `gb/<wave>-<slot>` when `host` is empty.

    `host` is the id `host_id` saved for the machine the branch is cut on (GRPH-2595).
    Empty keeps the older form so a caller that is resuming, or a test of that form,
    still names `gb/<wave>-<slot>`. A new cut passes the saved id: two machines on one
    wave name then cannot produce the same branch.

    The slot is the whole agent id or slot number, not a prefix of it. Named after the
    worker's slot, not the item: one worker owns a cluster rather than a single item.
    """
    slot = agent_slug(agent_id)
    if not host:
        return f"{wave_prefix(wave)}{slot}"
    return f"{wave_prefix(wave)}{_host_slug(host)}-{slot}"


def git_common_dir(repo: Path | str) -> Path | None:
    """The clone's common git directory, or None when `repo` is not a checkout.

    Worktrees of one clone share it. Two clones do not, which is what a per-clone
    id has to be keyed on (GRPH-2776).
    """
    try:
        done = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(repo), capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    text = (done.stdout or "").strip()
    if not text:
        return None
    common = Path(text)
    if not common.is_absolute():
        common = Path(repo) / common
    return common.resolve()


def clone_id(repo: Path | str) -> str:
    """An id for this clone, stable across restarts, different in another clone.

    The machine host id is one file for every drain on the box (GRPH-2596). Two
    clones then counted `gb/<wave>-<host>-<n>` on their own and both reached the
    same `<n>` (GRPH-2776). The id lives in the common git directory, next to the
    clone, not in the machine state directory. A clone that cannot write one still
    gets a digest of that directory, so the name still differs.
    """
    from . import host_id as host_id_mod

    common = git_common_dir(repo)
    if common is None:
        return ""
    try:
        return host_id_mod.load_or_create(common)
    except OSError:
        import hashlib
        return hashlib.sha256(str(common).encode()).hexdigest()[: host_id_mod.ID_BYTES * 2]


def qualify_host(repo: Path | str, host: str) -> str:
    """The host id plus this clone's id, or `host` unchanged when it is empty.

    A new cut passes the result to `branch_name`. Two clones on one machine then
    cannot mint the same `gb/<wave>-<host>-<n>` (GRPH-2776). Already qualified
    (this clone's id is the tail) is returned as-is, so a second call does not
    grow the name. A token that is not a host id is returned unchanged:
    `branch_name` is what refuses it.
    """
    text = (host or "").strip().lower()
    if not text:
        return ""
    clone = clone_id(repo)
    if not clone:
        return text
    if text.endswith(clone) and len(text) > len(clone):
        return text
    try:
        _host_slug(text)
    except ValueError:
        return text
    return text + clone


def planned_branches(repo: Path | str, wave: str, host: str, count: int) -> list[str]:
    """The next `count` branch names this clone would cut for `wave`.

    Read-only: a dry-run plan must not claim a slot on the remote. The clone id
    in the host is what makes two clones' plans disjoint before either cuts
    (GRPH-2776). Names this clone already has are skipped, the same way a cut
    skips `branch_exists`.
    """
    if count <= 0:
        return []
    qualified = qualify_host(repo, host) if host else ""
    names: list[str] = []
    slot = 1
    while len(names) < count and slot <= 1000:
        try:
            name = branch_name(wave, str(slot), qualified)
        except ValueError:
            return names
        slot += 1
        if branch_exists(Path(repo), name):
            continue
        names.append(name)
    return names


def is_wave_slot(name: str, wave: str) -> bool:
    """True for this wave's legacy `gb/<wave>-<n>` slot or a host-qualified one.

    `gb/<wave>-<other>-<n>` is included only when `<other>` is a host id (16 or more
    hex characters, even length). A wave named `line-foo` stays `gb/line-foo-1`, which
    is not a slot of wave `line`.
    """
    prefix = wave_prefix(wave)
    if not name.startswith(prefix):
        return False
    rest = name[len(prefix):]
    return rest.isdigit() or _HOST_SLOT.fullmatch(rest) is not None


@dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str
    repo: Path
    #: The commit this worktree was cut from, resolved to a sha at creation. Kept
    #: because "HEAD" stops meaning the same thing the moment anything else moves, and
    #: measuring what a worker changed needs a fixed point to measure from.
    base: str = ""
    #: GRPH-1440. Set by `resume_bounced`: the ref merged into a resumed branch, its sha and
    #: the new head, or the files that stopped the merge from being attempted.
    merged_ref: str = ""
    merged_ref_sha: str = ""
    behind_ref: str = ""
    behind_conflicts: list[str] = field(default_factory=list)
    #: GRPH-2448. Set by `resume_bounced`: the branch's head BEFORE the base was merged in,
    #: which is where `trunk_seen_at` starts looking for what a session last held.
    resumed_head: str = ""


def branch_exists(repo: Path, branch: str) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=str(repo),
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def branch_rev(repo: Path | str, branch: str) -> str:
    """`refs/heads/<branch>` when that head exists here, else `branch` unchanged (GRPH-3350).

    Git resolves a short name to a TAG before a branch of the same name, so a tag named
    like the branch answers every read of the bare name (`diff`, `merge-base`, `rev-list`,
    `merge-tree`) with the tag's commit, not the branch's. Qualifying the head pins the
    branch. A sha, `HEAD` or a tracking ref is not a local head and passes through as it
    was, so callers that hand this a commit or `origin/<branch>` are unaffected.
    """
    return f"refs/heads/{branch}" if branch_exists(repo, branch) else branch


@dataclass(frozen=True)
class TakenNames:
    """The `gb/<wave>-*` names a cut should not walk into (GRPH-2496, GRPH-2498).

    `names` is the SKIP list: every head the remote has under the wave's prefix, and every
    slot claim (`refs/gbfleet/slots/`) another clone holds and has not yet given up. A
    name in it is never claimed and never released, so it costs no network call at all.
    `heads` and `claims` map the names the remote answered for to the refusal text the
    slot loop records for each. A claim older than `SLOT_CLAIM_TTL` is NOT skipped: it is
    left to `create`, which takes it over (GRPH-2479), and a claim whose age could not be
    read is skipped as live. A name missing from `names` is not thereby free: `create`
    claims it with a compare-and-swap, and that stays the arbiter.

    `read` is False when the remote was asked and did not answer: then `names` holds only
    what this clone already knows, and `create` asks about each name itself. A failed read
    is never "nothing is taken". `read_at` is the `time.monotonic()` of a successful read,
    which `create` uses to decide whether the read still stands in for its own (0: never).
    """

    names: frozenset[str]
    heads: dict[str, str] = field(default_factory=dict)
    read: bool = True
    claims: dict[str, str] = field(default_factory=dict)
    read_at: float = 0.0


#: How long a successful `taken_wave_names` read stands in for `create`'s own read of the
#: name it claims (GRPH-2498). The read covered heads AND claims, so a name it showed free
#: can only have a head by now if another clone claimed, cut, pushed and released it inside
#: this window. Past it, `create` asks again — one more call, never one per name.
LISTING_FRESH_SECONDS = 120.0


def taken_wave_names(repo: Path | str, wave: str) -> TakenNames:
    """The `gb/<wave>-*` names already taken, from ONE remote read (GRPH-2496, GRPH-2498).

    One `git ls-remote` with two patterns: the wave's heads and the wave's slot claims.
    When it succeeds its answer is the whole skip set. When any claims are listed, one
    `git fetch` of those claims reads their ages, so an abandoned one is left for `create`
    to take over rather than skipped for good; that fetch failing skips every claim. The
    clone's remote-tracking heads (`refs/remotes/<remote>/gb/<wave>-*`) are used ONLY when
    the read fails, as the best this clone knows. They are never pruned, so after a
    success they would keep skipping a head somebody deleted on the remote.

    A cut used to make a claim push, a per-name read and a release push for every taken
    name, about 3 s apiece: 260 old `gb/line-N` heads cost one spawn eight minutes and
    every drain its watchdog.
    """
    prefix = wave_prefix(wave)
    remote = remote_for(repo)
    if not remote:
        # No remote: nothing can be taken elsewhere.
        return TakenNames(frozenset(), read_at=time.monotonic())
    tracking = _ref_names(repo, f"refs/remotes/{remote}/{prefix}*", f"refs/remotes/{remote}/")
    slots = f"{SLOT_REF_PREFIX}{prefix}"
    proc = _bounded_git(
        ["git", "ls-remote", remote, f"{slots}*", f"refs/heads/{prefix}*"], repo,
    )
    if proc.returncode != 0:
        # Not "nothing taken": `create` asks each name, one at a time, as before.
        return TakenNames(frozenset(tracking), read=False)
    read_at = time.monotonic()
    heads: dict[str, str] = {}
    claimed: dict[str, str] = {}
    want = "refs/heads/"
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        sha, ref = parts[0], parts[1]
        if ref.startswith(want + prefix):
            name = ref[len(want):]
            heads[name] = (
                f"{name} exists on {remote} at {sha[:12]}; refusing to cut onto a "
                "branch the remote already has"
            )
        elif ref.startswith(slots):
            claimed[ref[len(SLOT_REF_PREFIX):]] = sha
    mine = {name for name in claimed
            if _git(repo, "rev-parse", "--verify", "--quiet", slot_ref(name),
                    check=False).strip() == claimed[name]}
    abandoned = _abandoned_claims(repo, remote,
                                  {n: s for n, s in claimed.items() if n not in mine})
    claims = {
        name: (f"{name} is claimed on {remote} by another clone that has not pushed it "
               f"yet ({sha[:12]}); taking the next name")
        for name, sha in claimed.items()
        if name not in abandoned and name not in mine and name not in heads
    }
    # The fresh read is authoritative for heads. Tracking refs are never pruned here
    # (fetch.prune is off), so a head deleted on the remote would stay skipped forever.
    # This clone's OWN leftover claim is not skipped: `reserve_remote_name` drops it first.
    return TakenNames(frozenset(heads) | frozenset(claims), heads=heads, read=True,
                      claims=claims, read_at=read_at)


def _abandoned_claims(repo: Path | str, remote: str, claimed: dict[str, str]) -> set[str]:
    """The names in `claimed` whose claim is older than `SLOT_CLAIM_TTL`. Never raises.

    One fetch for all of them, stored nowhere but the object database: a claim under
    `refs/gbfleet/slots/` in this clone means THIS clone wrote it. Anything that could
    not be read is not abandoned — an unread claim is a live one.
    """
    if not claimed:
        return set()
    try:
        refs = [slot_ref(name) for name in sorted(claimed)]
        if _bounded_git(["git", "fetch", "-q", "--no-tags", "--no-write-fetch-head", remote,
                         *refs], repo).returncode != 0:
            return set()
        out = _git(repo, "log", "--no-walk=unsorted", "--format=%H %ct",
                   *sorted(set(claimed.values())), check=False)
    except (OSError, subprocess.SubprocessError, GitError):
        return set()
    stamps = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            stamps[parts[0]] = int(parts[1])
    now = time.time()
    return {name for name, sha in claimed.items()
            if sha in stamps and now - stamps[sha] > SLOT_CLAIM_TTL}


def _ref_names(repo: Path | str, pattern: str, strip: str) -> set[str]:
    """Branch names of the local refs matching `pattern`, with `strip` removed. Never raises."""
    out = _git(repo, "for-each-ref", "--format=%(refname)", pattern, check=False)
    return {ref[len(strip):] for ref in out.splitlines() if ref.startswith(strip)}


def _path_is_worktree(repo: Path, path: Path) -> bool:
    """True when git lists `path` as a worktree of `repo`."""
    try:
        want = path.resolve()
    except OSError:
        want = path
    registered = registered_worktrees(repo)
    if want in registered:
        return True
    key = worktree_key(path)
    return any(worktree_key(got) == key for got in registered)


def _aside_path(path: Path, branch: str) -> Path:
    """A sibling directory that is not a slot path, so the branch stays checked out."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", branch).strip("-") or "branch"
    slug = slug[-40:]
    parent = path.parent
    candidate = parent / f"{path.name}-held-{slug}"
    n = 2
    while candidate.exists():
        candidate = parent / f"{path.name}-held-{slug}-{n}"
        n += 1
        if n > 100:
            raise PathOccupied(path, f"{path}: no free aside path under {parent}")
    return candidate


def prepare_slot_path(repo: Path, path: Path) -> str:
    """Free `path` for `git worktree add`, or refuse without changing it (GRPH-2679).

    "" when `path` is absent or an empty directory. The path a clean worktree was
    moved to, when one was sitting here on another branch — the branch is kept.
    `PathOccupied` when the path is dirty, holds a seat file, or is not a worktree
    of this clone: nothing was moved or deleted.
    """
    path = Path(path)
    if not path.exists():
        return ""
    if path.is_dir():
        try:
            empty = not any(path.iterdir())
        except OSError as exc:
            raise PathOccupied(
                path, f"{path} already exists and cannot be read ({exc})") from exc
        if empty:
            return ""
    if not _path_is_worktree(repo, path):
        raise PathOccupied(
            path, f"{path} already exists and is not a worktree of this clone")
    if is_dirty(path):
        raise PathOccupied(path, f"{path} is a dirty worktree; not moving it")
    branch = _git(path, "symbolic-ref", "--short", "-q", "HEAD", check=False).strip()
    if not branch:
        head = _git(path, "rev-parse", "--short", "HEAD", check=False).strip()
        branch = f"detached-{head or 'unknown'}"
    dest = _aside_path(path, branch)
    try:
        _git(repo, "worktree", "move", str(path), str(dest))
    except GitError as exc:
        raise PathOccupied(
            path, f"{path}: could not move the clean worktree aside ({exc})") from exc
    return str(dest)


def slots_strictly_behind(repo: Path | str, prefix: str, base: str) -> set[str]:
    """Local `prefix*` branches whose tip is an ancestor of `base` and not `base` itself.

    One `for-each-ref`. A slot cut before a dependency merged sits here: no commits
    of its own, tip older than the trunk the cycle just fetched (GRPH-2778). A tip
    equal to `base` is not behind — a full slot space of leftovers at the trunk still
    stalls until the prune (GRPH-2234). A branch with its own commits is not merged
    into `base` and is not listed.
    """
    prefix = (prefix or "").strip()
    base = (base or "").strip()
    if not prefix or not base:
        return set()
    base_sha = _git(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}",
                    check=False).strip()
    if not base_sha:
        return set()
    out = _git(
        repo, "for-each-ref", f"--merged={base}",
        "--format=%(refname:short) %(objectname)", f"refs/heads/{prefix}*",
        check=False,
    )
    names: set[str] = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        name, sha = parts
        if sha != base_sha and name.startswith(prefix):
            names.add(name)
    return names


def fast_forward_slot(repo: Path | str, path: Path, branch: str, base: str) -> Worktree:
    """Move an empty local slot onto `base` and check it out.

    The ref moves only as a fast-forward, compare-and-swap on its current tip, and
    only when nothing has it checked out. A slot with its own commits is not a
    fast-forward and raises. The child then starts at the origin/main the cycle
    just fetched, on the slot it already had, instead of on that slot's old tip
    (GRPH-2778).
    """
    repo = Path(repo)
    path = Path(path)
    branch = (branch or "").strip()
    base = (base or "").strip()
    if not branch or not base:
        raise GitError("no branch or base to fast-forward a slot onto")
    if worktree_holding(repo, branch) is not None:
        raise GitError(f"{branch} is checked out; not moving it")
    base_sha = _git(repo, "rev-parse", "--verify", f"{base}^{{commit}}").strip()
    old = _git(repo, "rev-parse", "--verify", f"refs/heads/{branch}").strip()
    if old == base_sha:
        raise GitError(f"{branch} is already at {base_sha[:12]}")
    if not is_ancestor(repo, old, base_sha):
        raise GitError(f"{branch} at {old[:12]} is not a fast-forward onto {base_sha[:12]}")
    tracked = _tracked_at(repo, base_sha, SEAT_FILES)
    if tracked:
        raise SeatPathIsTracked(
            f"{repo} commits {tracked} at {base_sha[:12]}, and the supervisor has to "
            f"write a child's seat to that path. Not checking {branch} out there."
        )
    # The remote claim happens before the ref moves. A name the remote already has
    # is an earlier run's branch; moving the local slot and then refusing would
    # leave it at a tip nobody checked out.
    try:
        reserve_remote_name(repo, branch, base_sha)
        named = _read_remote_name(repo, branch)
        if not named.known:
            raise GitError(
                f"could not ask {named.remote} whether {branch} already exists "
                f"({named.reason}); not checking out a name that might be published"
            )
        if named.exists:
            raise RemoteBranchTaken(
                f"{branch} exists on {named.remote} at {named.sha[:12]}; not checking "
                "a local slot out onto a branch the remote already has"
            )
        proc = subprocess.run(
            ["git", "update-ref", f"refs/heads/{branch}", base_sha, old],
            cwd=str(repo), capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise GitError(
                f"{branch}: could not fast-forward onto {base_sha[:12]} "
                f"({(proc.stderr or proc.stdout).strip()})"
            )
        prepare_slot_path(repo, path)
        _git(repo, "worktree", "add", "-q", str(path), branch)
    except BaseException:
        release_remote_name(repo, branch)
        raise
    return Worktree(path=path, branch=branch, repo=repo, base=base_sha)


def create(
    repo: Path, path: Path, wave: str, agent_id: str, base: str = "HEAD",
    listed: TakenNames | None = None, host: str = "",
) -> Worktree:
    """Cut `gb/<wave>-<host>-<slot>` from `base` into `path`, claiming the name first.

    `host` empty cuts the older `gb/<wave>-<slot>` form. A supervisor's new cut passes
    the saved host id. `listed` (GRPH-2498) is the caller's `taken_wave_names` for this
    wave. When it read the remote successfully, under `LISTING_FRESH_SECONDS` ago, and
    does not list this name, it stands in for the per-name read after the claim: a cut
    is then one claim push.
    """
    branch = branch_name(wave, agent_id, host)
    if branch_exists(repo, branch):
        raise BranchExists(
            f"{branch} already exists in {repo}. Refusing to spawn: forcing would "
            "attach this worker to somebody else's history, and auto-suffixing would "
            "make the branch stop identifying the agent. Reap or rename it first."
        )
    base_sha = _git(repo, "rev-parse", base).strip()

    # Checked against the base COMMIT, before the worktree exists. Checking afterwards
    # would leave a worktree behind on the failure path, and checking the working tree
    # rather than the commit would miss it on a clean checkout — which is every child.
    tracked = _tracked_at(repo, base_sha, SEAT_FILES)
    if tracked:
        raise SeatPathIsTracked(
            f"{repo} commits {tracked} at {base_sha[:12]}, and the supervisor has to "
            f"write a child's seat to that path. Writing it would truncate the "
            f"repository's own file — including any `[permission]` deny rules it sets "
            f"for its agents — and salvage excludes these paths, so nothing would ever "
            f"report the loss. Not writing it leaves the child with no tools and no "
            f"error.\n"
            f"Remedy: stop committing {tracked} (user-scope config does the same job — "
            f"`grok mcp add --scope user`), or run the fleet against a checkout that "
            f"does not."
        )

    # GRPH-2679. An older checkout can sit on this slot's path under another
    # branch (`gb/<wave>-N` at `<wave>-N`, while this cut is `gb/<wave>-<host>-N`).
    # `git worktree add` then fails "already exists" on every cycle. A clean
    # checkout is moved aside and its branch kept; a dirty one is refused so
    # the caller can pick another path, and is not modified.
    prepare_slot_path(repo, Path(path))

    # GRPH-2479. The `ls-remote` below is a read, and a branch only reaches the remote at
    # its first push — so two clones cutting at once both read "free" and both took
    # `gb/wave-216`. The name is claimed first, as a slot ref the remote creates only if
    # it is absent: that compare-and-swap is the one step the remote arbitrates, and the
    # second clone's claim is refused. The claim comes BEFORE the read on purpose. The
    # holder drops it only once its branch is on the remote, so a clone that gets the
    # claim and then reads the heads sees every branch an earlier holder published.
    try:
        reserve_remote_name(repo, branch, base_sha)
        # A name the remote already has is an earlier run's branch (GRPH-1088). Cutting
        # it and pushing later fast-forwards that ref when the old tip is an ancestor —
        # `push_branch` is right to allow that for a branch this process just published,
        # so the refusal is choosing a different name. A fresh listing that read heads and
        # claims together already answered this (GRPH-2498): a head published since would
        # need a claim made, used and dropped inside the window, and our claim just landed.
        if _listing_answers(listed, branch):
            named = RemoteName(known=True, exists=False)
        else:
            named = _read_remote_name(repo, branch)
        if not named.known:
            raise GitError(
                f"could not ask {named.remote} whether {branch} already exists "
                f"({named.reason}); not cutting a name that might be an earlier run's"
            )
        if named.exists:
            raise RemoteBranchTaken(
                f"{branch} exists on {named.remote} at {named.sha[:12]}; refusing to "
                "cut onto a branch the remote already has"
            )
        _git(repo, "worktree", "add", "-q", "-b", branch, str(path), base_sha)
    except BaseException:
        # Nothing was cut under the name, so nothing holds it. A refused claim left no
        # record in this clone and this makes no network call; a claim whose answer never
        # arrived did (`reserve_remote_name`), and is dropped if it landed.
        release_remote_name(repo, branch)
        raise
    return Worktree(path=Path(path), branch=branch, repo=Path(repo), base=base_sha)


def _listing_answers(listed: TakenNames | None, branch: str) -> bool:
    """True when `listed` is a successful, fresh read that showed `branch` free."""
    return (listed is not None and listed.read and listed.read_at > 0
            and time.monotonic() - listed.read_at <= LISTING_FRESH_SECONDS
            and branch not in listed.names)


#: What ssh prints when a connection never got as far as the remote answering
#: (GRPH-2491). A banner-exchange timeout is github.com not answering a NEW connection
#: — not a refusal — and asking again a moment later usually gets an answer.
_CONNECTION_MARKERS = (
    "kex_exchange_identification", "banner exchange", "connection timed out",
    "operation timed out", "connection reset", "connection closed by remote host",
    "ssh_exchange_identification",
)

#: Sleeps between attempts at a remote read or claim in `create`: three retries,
#: growing. A test sets it to zeros.
REMOTE_RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0, 10.0)


#: GRPH-3037. Sleeps between asking the remote again after it answered "denied to deploy
#: key". GitHub refuses a deploy key that may write now and then (four times in ~72,000
#: lines of one drain log, the next six dry runs over the same key all passing), so one
#: such answer is not proof the key is read-only. Bounded: a key that really is read-only
#: is refused on every attempt and still stops the drain (GRPH-2640) after
#: `len(DEPLOY_KEY_RETRY_DELAYS) + 1` asks. The push preflight and the slot claim share it.
#: A test sets it to zeros.
DEPLOY_KEY_RETRY_DELAYS: tuple[float, ...] = (3.0, 10.0)


def deploy_key_refused(text: str) -> bool:
    """True when the remote refused a push as a deploy key without write access.

    GitHub's words: "Permission to <repo> denied to deploy key". Worth asking again within
    `DEPLOY_KEY_RETRY_DELAYS`: the same answer has been seen for a key that may write.
    """
    return "denied to deploy key" in (text or "").lower()


def connection_failed(text: str) -> bool:
    """True when `text` is ssh failing to reach the remote, never the remote refusing.

    A refusal (`[rejected]`, `already exists`, permission denied) is an answer, and asking
    again gets the same one; only a connection that was never answered is worth retrying.
    """
    low = (text or "").lower()
    if push_rejected(low) or "permission denied" in low:
        return False
    return any(marker in low for marker in _CONNECTION_MARKERS)


def _pause(seconds: float) -> None:
    from . import observe

    observe.touch_loop()
    time.sleep(seconds)


def _note_retry(branch: str, attempt: int, why: str) -> None:
    from . import observe

    said = ("remote refused the deploy key" if deploy_key_refused(why)
            else "remote did not answer")
    observe.emit("git_remote_retry", branch=branch, attempt=attempt,
                 detail=f"{branch}: {said} ({why[:160]}); asking again")


def _claim_remote_ref(repo: Path | str, remote: str, ref: str, claim: str,
                      branch: str) -> tuple[bool, str]:
    """`_create_remote_ref` for a slot claim, pushed again while the connection fails.

    The SAME `claim` commit every time, never a fresh one. A connection that drops after
    the push was sent (`Connection reset`, `closed by remote host`) can leave the claim
    on the remote with no answer. Pushing that commit again is answered "up to date" —
    git sends nothing for a ref that already has the sha, and no other clone can have
    made this one — so the retry reads the claim as held. A fresh commit there would be
    refused by this clone's own claim and read as another clone's: the name skipped, and
    the slot held until `SLOT_CLAIM_TTL` with nobody to drop it. A refusal (`[rejected]`,
    permission denied) is returned on the first answer.

    "denied to deploy key" is the one refusal asked again, within `DEPLOY_KEY_RETRY_DELAYS`
    (GRPH-3037): GitHub has answered it for a key that may write, and the next push over
    the same key went through. Its own budget, apart from the connection retries.
    """
    connection = iter(REMOTE_RETRY_DELAYS)
    deploy_key = iter(DEPLOY_KEY_RETRY_DELAYS)
    attempt = 0
    while True:
        attempt += 1
        ok, err = _create_remote_ref(repo, remote, ref, claim)
        if ok:
            return ok, err
        if connection_failed(err):
            delay = next(connection, None)
        elif deploy_key_refused(err):
            delay = next(deploy_key, None)
        else:
            return ok, err
        if delay is None:
            return ok, err
        _note_retry(branch, attempt, err)
        _pause(delay)


def _read_remote_name(repo: Path | str, branch: str) -> RemoteName:
    """`remote_name`, asked again while the answer is a connection that never got one."""
    for attempt, delay in enumerate((*REMOTE_RETRY_DELAYS, None), start=1):
        named = remote_name(repo, branch)
        if named.known or delay is None or not connection_failed(named.reason):
            return named
        _note_retry(branch, attempt, named.reason)
        _pause(delay)
    return named  # pragma: no cover — the loop always returns


#: Where a slot name is claimed on the remote before its branch exists there (GRPH-2479).
#: Not under `refs/heads/`: a claim is not a branch. It carries no work, no reviewer
#: should see it in a branch list, and "is this branch on the remote" must go on meaning
#: "its commits were published" everywhere that asks.
SLOT_REF_PREFIX = "refs/gbfleet/slots/"


#: What `git push` prints when the remote ref is not an ancestor of what was pushed, or
#: when a lease (`--force-with-lease=<ref>:`) found the ref already there.
_REJECTED_MARKERS = ("non-fast-forward", "fetch first", "stale info", "[rejected]",
                     "already exists")


def push_rejected(text: str) -> bool:
    """True when a push failure is the remote refusing to move a ref somebody else owns.

    Not a network failure, not a permission failure: those leave the name's owner
    unknown, and moving the work to another name on an unknown is how it would end up
    under two names for no reason.
    """
    low = (text or "").lower()
    return any(marker in low for marker in _REJECTED_MARKERS)


#: GRPH-2824. GitHub's answer to a push that changes a workflow file with a token that may
#: not: "refusing to allow a Personal Access Token to create or update workflow `<file>`
#: without `workflow` scope". An OAuth token is refused in the same words; a GitHub App is
#: refused for the `workflows` permission.
_WORKFLOW_SCOPE = re.compile(
    r"refusing to allow .{0,80}? to create or update workflow .{0,300}? without "
    r"[`'\"]?workflows?[`'\"]? (?:scope|permission)", re.IGNORECASE | re.DOTALL)
#: The line git prints for a refused ref: `! [remote rejected] a -> b (why)`.
_REFUSED_REF = re.compile(r"^\s*!\s*(\[[^\]]*rejected\]).*?\s\((.+)\)\s*$", re.MULTILINE)
#: Lines that carry the remote URL and no cause.
_PUSH_NOISE = re.compile(r"^\s*(?:To \S+|error: failed to push some refs to .*)\s*$", re.MULTILINE)
#: `_git`'s own prefix: the command and the directory, which pushed the cause past the cut.
_GIT_PREFIX = re.compile(r"\Agit push .*? failed in .*? \(-?\d+\): ", re.DOTALL)
#: How much of a refusal is kept on the item.
_REFUSAL_CHARS = 300


def needs_workflow_scope(text: str) -> bool:
    """True when a push was refused because the token may not change workflow files.

    The same token is refused the same way on every retry, whoever built the branch, so
    this waits on a person and not on another push (GRPH-2824).
    """
    return bool(_WORKFLOW_SCOPE.search(text or ""))


def push_refusal(text: str) -> str:
    """The part of a failed push's output that says why, short enough to store (GRPH-2824).

    The remote's parenthesised cause comes first. Cutting the raw text at 200 characters
    kept the command and the URL and ended at `! [remote`, before the cause.
    """
    body = _GIT_PREFIX.sub("", (text or "").strip())
    causes = [f"{m.group(1)} ({m.group(2)})" for m in _REFUSED_REF.finditer(body)]
    rest = _PUSH_NOISE.sub("", _REFUSED_REF.sub("", body))
    return " ".join(" ".join([*causes, rest]).split())[:_REFUSAL_CHARS]


def _create_remote_ref(repo: Path | str, remote: str, ref: str, sha: str) -> tuple[bool, str]:
    """`(ok, error)`: create the full ref name `ref` at `sha` on `remote`, only if absent.

    `--force-with-lease=<ref>:` with an empty expected value is git's "must not exist":
    the remote compares and swaps, so of two clones creating one name at once exactly
    one wins, whatever sha each pushes.
    """
    proc = _bounded_git(
        ["git", "push", "-q", f"--force-with-lease={ref}:", remote, f"{sha}:{ref}"], repo,
    )
    if proc.returncode == 0:
        return True, ""
    return False, push_refusal(proc.stderr or proc.stdout) or "push failed"


def slot_ref(branch: str) -> str:
    return f"{SLOT_REF_PREFIX}{branch}"


def _claim_commit(repo: Path | str, branch: str, base_sha: str) -> str:
    """A commit no other claim has: the base's tree, the base as parent, a random token.

    The claim cannot be the base commit itself. Two clones cutting from one base would
    push the same sha, and git sends nothing for a ref that already has the sha it is
    asked to have — the second push is "up to date", the lease is never consulted, and
    both clones are told they hold the name. Measured against a real remote; it is the
    incident again, one layer down.
    """
    proc = subprocess.run(
        ["git", "commit-tree", "--no-gpg-sign", f"{base_sha}^{{tree}}", "-p", base_sha,
         "-m", f"gbfleet: slot claim {branch} {uuid.uuid4().hex}"],
        cwd=str(repo), capture_output=True, text=True, env=_identity_env(repo),
    )
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        raise GitError(
            f"could not write a claim for {branch} in {repo}: "
            f"{(proc.stderr or proc.stdout).strip()[:200]}"
        )
    return sha


#: How long a claim holds a name that no branch was ever pushed under (GRPH-2479). A clone
#: deleted with unpushed work, or a supervisor killed between the cut and the reap, leaves
#: a claim nobody can drop: only the clone that wrote it knows it is its own. Past this
#: age another clone takes the name. Long on purpose — the claim guards the time between
#: a cut and its first push, which is hours — and safe to get wrong: a holder that was
#: only slow has its later push refused and moved to a free name (`move_to_free_name`).
SLOT_CLAIM_TTL = 7 * 24 * 3600.0


def _abandoned_claim(repo: Path | str, remote: str, branch: str) -> str:
    """The sha of the claim on `branch` when it is older than `SLOT_CLAIM_TTL`, else "".

    "" for anything that could not be read. An unread claim is not an abandoned one.
    """
    ref = slot_ref(branch)
    listed = _bounded_git(["git", "ls-remote", remote, ref], repo)
    if listed.returncode != 0:
        return ""
    sha = next((parts[0] for line in listed.stdout.splitlines()
                if len(parts := line.split()) >= 2 and parts[1] == ref), "")
    if not sha:
        return ""
    if _bounded_git(["git", "fetch", "-q", "--no-tags", remote, ref], repo).returncode != 0:
        return ""
    stamp = _git(repo, "show", "-s", "--format=%ct", sha, check=False).strip()
    if not stamp.isdigit():
        return ""
    return sha if time.time() - int(stamp) > SLOT_CLAIM_TTL else ""


def reserve_remote_name(repo: Path | str, branch: str, sha: str) -> None:
    """Claim `branch` on the remote before cutting it from `sha` (GRPH-2479).

    No remote: nothing to claim, as `remote_name` reads it. A lease refusal raises
    `RemoteBranchTaken` — another clone holds the name and has not published it yet —
    unless that claim is older than `SLOT_CLAIM_TTL`, in which case it is replaced.
    Any other failure raises `GitError`: whether the name is free is unknown, and cutting
    a name that might be taken is the defect this closes. The claim is kept under the
    same ref name in this clone, which is how `release_remote_name` knows it is ours.

    A connection that was never answered is tried again (`_claim_remote_ref`, GRPH-2491).
    When it is still unanswered after the last try, whether the claim landed is unknown:
    it is kept in this clone too, so the caller's `release_remote_name` drops it from the
    remote if it did land, and it raises `GitError` as before. A record still here on the
    next claim of the name (that release went unanswered as well) is dropped first.
    """
    remote = remote_for(repo)
    if not remote:
        return
    ref = slot_ref(branch)
    if _git(repo, "rev-parse", "--verify", "--quiet", ref, check=False).strip():
        # This clone's own earlier claim on the name, from a cut whose claim and whose
        # release both went unanswered. Left on the remote it would refuse the claim
        # below as if another clone held the name.
        release_remote_name(repo, branch)
    claim = _claim_commit(repo, branch, sha)
    ok, err = _claim_remote_ref(repo, remote, ref, claim, branch)
    if not ok and push_rejected(err):
        old = _abandoned_claim(repo, remote, branch)
        if old:
            # Compare-and-swap on the claim that was read as abandoned: of two clones
            # taking it over at once, one wins and the other is refused as before.
            swapped = _bounded_git(
                ["git", "push", "-q", f"--force-with-lease={ref}:{old}", remote,
                 f"{claim}:{ref}"], repo)
            if swapped.returncode == 0:
                from . import observe

                observe.emit("slot_claim_replaced", branch=branch,
                             detail=f"{branch}: took over a claim older than "
                                    f"{SLOT_CLAIM_TTL / 86400:g} days ({old[:12]})")
                ok = True
    if ok:
        _git(repo, "update-ref", ref, claim)
        return
    if push_rejected(err):
        raise RemoteBranchTaken(
            f"{branch} is claimed on {remote} by another clone that has not pushed it "
            f"yet ({err[:160]}); taking the next name"
        )
    if connection_failed(err):
        _git(repo, "update-ref", ref, claim, check=False)
    raise GitError(
        f"could not ask {remote} to claim {branch} ({err}); not cutting a name another "
        "clone might be cutting too"
    )


def release_remote_name(repo: Path | str, branch: str) -> bool:
    """Drop THIS clone's claim on `branch`. True when the remote deleted it (GRPH-2479).

    Called when the branch itself has reached the remote (the head holds the name now),
    when a tree ends with nothing built (nothing will ever be pushed under it), and when
    a cut failed after the claim. A clone that holds no claim does nothing and makes no
    network call. The delete is a compare-and-swap on the claim this clone wrote, so a
    claim somebody else has made since is left alone. Never raises: a claim that could
    not be dropped costs one slot name, and the work it guarded is already safe.
    """
    try:
        ref = slot_ref(branch)
        claim = _git(repo, "rev-parse", "--verify", "--quiet", ref, check=False).strip()
        if not claim:
            return False
        remote = remote_for(repo)
        if not remote:
            return False
        proc = _bounded_git(
            ["git", "push", "-q", f"--force-with-lease={ref}:{claim}", remote, f":{ref}"],
            repo,
        )
        gone = proc.returncode == 0
        if gone or push_rejected(proc.stderr or proc.stdout or ""):
            # Dropped, or the remote no longer has what this clone wrote. Either way the
            # local record is spent. A network failure keeps it, for the next attempt.
            _git(repo, "update-ref", "-d", ref, check=False)
        return gone
    except (OSError, subprocess.SubprocessError, GitError):
        return False


def release_unused_name(repo: Path | str, branch: str) -> bool:
    """Drop this clone's claim on `branch` when nothing was ever committed under it.

    Measured from the claim, not from a worktree's `base`: a resumed tree's base is the
    branch's own earlier tip, so "nothing beyond its base" there can be a branch full of
    work that was never pushed — exactly what the claim is still guarding. The claim's
    parent is the commit the branch was cut from, and only a branch still sitting on it
    (or gone) built nothing. Never raises.
    """
    try:
        claim = _git(repo, "rev-parse", "--verify", "--quiet", slot_ref(branch),
                     check=False).strip()
        if not claim:
            return False
        cut = _git(repo, "rev-parse", "--verify", "--quiet", f"{claim}^", check=False).strip()
        tip = _commit_sha(repo, f"refs/heads/{branch}")
        if tip and tip != cut:
            return False
    except (OSError, subprocess.SubprocessError, GitError):
        return False
    return release_remote_name(repo, branch)


def remote_holds(repo: Path | str, branch: str, sha: str) -> bool | None:
    """Whether the remote's `branch` already contains `sha`. None when it cannot be read.

    The remote tip is fetched first: an ancestry check against a sha this clone has never
    seen answers False, and False here would move an item's own branch.
    """
    there = remote_name(repo, branch)
    if not there.known:
        return None
    if not there.exists:
        return False
    if there.sha == sha:
        return True
    proc = _bounded_git(["git", "fetch", "-q", there.remote, f"refs/heads/{branch}"], repo)
    if proc.returncode != 0:
        return None
    return is_ancestor(Path(repo), sha, there.sha)


def move_to_free_name(repo: Path | str, branch: str, item: str = "") -> Pushed:
    """Publish `branch`'s tip under a name nobody owns, and say which (GRPH-2479).

    For a push the remote refused because the name already carries another item's work.
    Forcing would destroy that work; waiting for a person stranded GRPH-2455 for hours.
    The tip goes to `<branch>--<item>--moved` (then with the tip's sha, then numbered),
    created with a must-not-exist lease so this cannot land on somebody else's ref
    either. A name already holding exactly this tip is reused, so a retry is a no-op.
    `Pushed.branch` is the new name and `moved_from` the old one; the local `branch` is
    left where it is.
    """
    remote = remote_for(repo)
    if not remote:
        return Pushed(branch=branch, skipped=True, reason="this repository has no remote")
    sha = _git(repo, "rev-parse", "--verify", f"{branch}^{{commit}}").strip()
    if remote_holds(repo, branch, sha):
        # The remote is AHEAD and already carries this tip — the child pushed more from its
        # own checkout. That is this item's branch, not somebody else's.
        return Pushed(branch=branch, remote=remote, ok=True)
    label = re.sub(r"[^A-Za-z0-9]+", "-", item or "work").strip("-") or "work"
    stem = f"{branch}{ITEM_BRANCH_SEP}{label}--moved"
    names = [stem, f"{stem}-{sha[:8]}", *(f"{stem}-{sha[:8]}-{n}" for n in range(2, 10))]
    last = ""
    for name in names:
        local = _commit_sha(repo, name)
        if local and local != sha:
            continue
        there = remote_name(repo, name)
        if not there.known:
            return Pushed(branch=name, remote=remote,
                          reason=f"could not ask {remote} about {name}: {there.reason}")
        if there.exists and there.sha != sha:
            continue
        if not there.exists:
            ok, err = _create_remote_ref(repo, remote, f"refs/heads/{name}", sha)
            if not ok:
                last = err
                if push_rejected(err):
                    continue
                return Pushed(branch=name, remote=remote, reason=f"push refused: {err}")
        if not local:
            _git(repo, "branch", name, sha)
        return Pushed(branch=name, remote=remote, ok=True, moved_from=branch)
    return Pushed(branch=branch, remote=remote,
                  reason=f"no free name under {stem} on {remote}" + (f" ({last})" if last else ""))


def porcelain(worktree: Path) -> list[str]:
    """`git status --porcelain`, untracked included.

    Untracked is not an afterthought: work an agent left uncommitted is mostly new
    files, and a check covering only tracked modifications would discard them.
    """
    out = _git(worktree, "status", "--porcelain", "--untracked-files=all")
    return [line for line in out.splitlines() if line.strip()]


def seats_present(worktree: Path) -> list[str]:
    """Seat files actually on disk, asked of the filesystem rather than of git.

    **Measured against the repository this ships for.** D-g says a dirty check must
    include untracked files because "untracked is exactly where the seat file lives" —
    but in this repo `.cursor/mcp.json` is *gitignored*, and `--untracked-files=all`
    does not report ignored paths. So `git status` is empty for a worktree holding a
    live credential: it reads CLEAN, skips salvage, and the one outcome the four-state
    disposition exists to keep separate collapses into the reassuring one.

    Ignored is the normal case, not the exotic one — any repo whose agents use Cursor
    will have gitignored that path, because otherwise every developer sees a dirty tree.
    So seat detection cannot be routed through git's opinion of the file at all.
    """
    return [p for p in SEAT_FILES if (Path(worktree) / p).exists()]


def is_dirty(worktree: Path) -> bool:
    """Anything here that should stop this worktree being deleted without a look."""
    return bool(porcelain(worktree)) or bool(seats_present(worktree))


def seat_key(path: Path, worktree: Path) -> str | None:
    """`path`'s key in `SEAT_FILES`, or None when it is not inside `worktree`.

    `SEAT_FILES` holds forward slashes because every production comparison is against
    **git** output, which always uses them. A path derived from the FILESYSTEM does not:
    `Path.relative_to()` yields `.grok\\config.toml` on Windows, and `in SEAT_FILES` is
    then quietly False.

    Nothing was broken by that yet — the existing call sites all compare git output — but
    "correct by luck" is a poor guarantee, and the first caller to reach for
    `relative_to` gets a silent no on one platform. This is the comparison to use.
    """
    try:
        relative = Path(path).resolve().relative_to(Path(worktree).resolve())
    except ValueError:
        return None
    return relative.as_posix()


def is_seat_file(path: Path, worktree: Path) -> bool:
    """Whether `path` is one of the credential files salvage must exclude."""
    key = seat_key(path, worktree)
    return key is not None and key in SEAT_FILES


def is_seat_relative(name: str) -> bool:
    """Whether this repo-relative name is a seat file, even with Windows separators.

    Git itself reports forward slashes. A filesystem-derived or Windows-mocked name
    can carry backslashes; `set(staged) & set(SEAT_FILES)` then misses it and salvage
    would commit a live credential (GRPH-588 bounce).
    """
    return name.replace("\\", "/") in SEAT_FILES


def _tracked_at(gitdir: Path, ref: str, paths: tuple[str, ...]) -> list[str]:
    """Which of `paths` the commit `ref` tracks. Empty on a repository with no commits."""
    if not _git(gitdir, "rev-parse", "--quiet", "--verify", ref, check=False):
        return []
    listed = _git(gitdir, "ls-tree", "-r", "--name-only", ref).splitlines()
    return sorted(set(listed) & set(paths))


def _tracked_in_head(worktree: Path, paths: tuple[str, ...]) -> list[str]:
    return _tracked_at(worktree, "HEAD", paths)


@dataclass(frozen=True)
class Salvage:
    """What a WIP commit did and did not capture."""

    committed: bool
    commit: str | None
    files: list[str] = field(default_factory=list)
    #: Seat files found in the branch's HISTORY, not in this commit. Salvage cannot
    #: undo a credential the worker itself committed earlier, so it reports one rather
    #: than returning a clean result that is true only of the commit it made.
    credential_in_history: list[str] = field(default_factory=list)


def salvage(worktree: Path, message: str | None = None) -> Salvage:
    """Commit whatever is in this tree onto the worker's own branch.

    **The credential is excluded at staging and then verified**, rather than relying on
    an ignore file. Measured, not assumed: git does NOT honour
    `$GIT_DIR/info/exclude` inside a linked worktree, and the common `.git/info/exclude`
    that it does honour is shared with the developer's own checkout — so the ignore
    route either does nothing or reaches further than the supervisor should.

    Verification is in two parts because they answer different questions. The index
    check asks whether *this* commit is clean. The history check asks whether the
    BRANCH is, and a worker that ran `git add -A` itself may already have committed its
    seat. Salvage cannot undo that, so it says so.
    """
    # Stage everything, then take the seat back out. The obvious version —
    # `git add -A -- . ':(exclude).cursor/mcp.json'` — FAILS outright when the seat is
    # gitignored, which is the normal case: naming an ignored path in a pathspec makes
    # git refuse the whole command ("paths are ignored by one of your .gitignore
    # files"). So the two situations need one code path that handles both, and this is
    # it: `-A` never stages an ignored file without `-f`, and the reset removes the
    # seat in the case where it is not ignored and did get staged.
    _git(worktree, "add", "-A", "--", ".")
    _git(worktree, "reset", "-q", "--", *SEAT_FILES, check=False)

    staged = [f for f in _git(worktree, "diff", "--cached", "--name-only").splitlines() if f]

    # The verification, not the staging, is the guarantee. Staging strategies are the
    # kind of thing that quietly stops working across git versions and ignore rules;
    # this is the assertion that notices.
    leaked = sorted(f for f in staged if is_seat_relative(f))
    if leaked:
        _git(worktree, "reset", "-q")
        raise GitError(
            f"refusing to salvage: {leaked} reached the index and must not be committed"
        )

    history = _tracked_in_head(worktree, SEAT_FILES)

    if not staged:
        return Salvage(committed=False, commit=None, credential_in_history=history)

    _git(worktree, "commit", "-q", "-m", message or "WIP: salvaged by gbfleet")
    commit = _git(worktree, "rev-parse", "HEAD").strip()

    in_commit = _git(worktree, "show", "--pretty=format:", "--name-only", commit).splitlines()
    still_leaked = sorted(f for f in in_commit if f and is_seat_relative(f))
    if still_leaked:  # pragma: no cover
        raise GitError(f"salvage commit {commit} contains {still_leaked}")

    # `history` is read before the commit and reused after it deliberately. `ls-tree -r
    # HEAD` lists the whole tree, and committing staged changes preserves everything
    # else in it, so the two answers are identical by construction. Asking twice is
    # duplication — and duplication is what let a sabotage of one call site pass while
    # the other kept the test green.
    return Salvage(
        committed=True, commit=commit, files=staged, credential_in_history=history
    )


def _empty_diff_shape() -> dict:
    return {
        "files_added": 0, "files_modified": 0, "files_deleted": 0, "files_renamed": 0,
        "test_files": 0, "net_lines": 0, "layers": [],
        "added": [], "modified": [], "deleted": [], "renamed": [], "paths": [],
    }


_TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|spec)(/|$)|(^|/)test_[^/]+$|_test\.(py|ts|tsx|js)$|"
    r"\.test\.(ts|tsx|js)$|\.spec\.(ts|tsx|js)$",
    re.I,
)


def _layer_of(path: str) -> str | None:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if "/routers/" in f"/{p}/" or p.endswith("docs/api-reference.md") or p == "docs/api-reference.md":
        return "B1"
    if p.endswith("mcp_server.py") or p.endswith("tool_tiers.py"):
        return "B2"
    if "/services/" in f"/{p}/" and p.endswith(".py"):
        return "B3"
    if "/models/" in f"/{p}/" or "models/__init__" in p or "alembic/versions" in p:
        return "B4"
    if p.startswith("web/src/features") or p.startswith("web/src/lib"):
        return "B5"
    if p.startswith("web/src/components/ui") or p.endswith(".css"):
        return "B6"
    if p.startswith("fleet/src/gbfleet/") or p.startswith("cli/") or p.startswith("fleet/"):
        return "B7"
    if p.startswith(".github/") or p.startswith("docker") or p.startswith("pyproject"):
        return "B8"
    return None


def diff_shape_against(cwd: Path, base: str, head: str = "HEAD") -> dict:
    """`git diff --name-status --stat` against the worktree's base (PRD-41 S1).

    Counts are the contract; path lists travel with them so the server can derive
    capabilities without a second git. A missing base is an empty shape, not a zero
    invented from a failed command.
    """
    if not base:
        return _empty_diff_shape()
    status = _git(cwd, "diff", "--name-status", f"{base}...{head}", check=False)
    stat = _git(cwd, "diff", "--stat", f"{base}...{head}", check=False)
    added: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []
    renamed: list[str] = []
    for line in status.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        code = parts[0][:1]
        if code == "A" and len(parts) >= 2:
            added.append(parts[1])
        elif code == "M" and len(parts) >= 2:
            modified.append(parts[1])
        elif code == "D" and len(parts) >= 2:
            deleted.append(parts[1])
        elif code in ("R", "C") and len(parts) >= 3:
            renamed.append(parts[2])
        elif len(parts) >= 2:
            modified.append(parts[-1])
    insertions = deletions = 0
    if stat.strip():
        tail = stat.strip().splitlines()[-1]
        ins = re.search(r"(\d+) insertion", tail)
        dele = re.search(r"(\d+) deletion", tail)
        insertions = int(ins.group(1)) if ins else 0
        deletions = int(dele.group(1)) if dele else 0
    paths = added + modified + deleted + renamed
    layers: list[str] = []
    for path in paths:
        layer = _layer_of(path)
        if layer and layer not in layers:
            layers.append(layer)
    return {
        "files_added": len(added),
        "files_modified": len(modified),
        "files_deleted": len(deleted),
        "files_renamed": len(renamed),
        "test_files": sum(1 for p in paths if _TEST_PATH.search(p)),
        "net_lines": insertions - deletions,
        "layers": layers,
        "added": added,
        "modified": modified,
        "deleted": deleted,
        "renamed": renamed,
        "paths": paths,
    }


@dataclass(frozen=True)
class Reaped:
    disposition: Disposition
    branch: str
    salvage: Salvage | None = None
    removed: bool = False
    reason: str = ""
    #: PRD-41 S1. Always a dict; an empty one means "nothing against the base", which is
    #: a real measurement, not a missing post.
    diff_shape: dict = field(default_factory=_empty_diff_shape)
    #: GRPH-948: `(item, branch)` for every held item after the first, each salvaged onto a
    #: branch of its own. Empty when one item (or none) was held, or nothing was salvaged.
    siblings: tuple[tuple[str, str], ...] = ()
    #: Why a sibling could not be written, or "". Never silent: an item with no salvage
    #: branch of its own is an item `choose_resume` cannot find.
    split_reason: str = ""


@dataclass(frozen=True)
class Pushed:
    """What became of the attempt to put a branch where a reviewer can read it.

    `skipped` is a real outcome and is not `ok`: a branch with nothing beyond its base has
    nothing to publish, and saying "pushed" about it would make the two cases look alike.
    """

    branch: str
    remote: str = ""
    ok: bool = False
    skipped: bool = False
    reason: str = ""
    #: GRPH-2479. The remote refused to move `branch` because it carries somebody else's
    #: commits (non-fast-forward). `move_to_free_name` is the answer, not a person.
    rejected: bool = False
    #: Set by `move_to_free_name`: the name the work could not be pushed under.
    moved_from: str = ""


def commits_beyond_base(repo: Path | str, branch: str, base: str) -> int:
    """How many commits the branch carries that its base does not.

    The branch is read as `branch_rev`: a tag of the same name does not stand in for it.
    """
    out = _git(repo, "rev-list", "--count", f"{base}..{branch_rev(repo, branch)}",
               check=False).strip()
    try:
        return int(out)
    except ValueError:
        return 0


def handed_compare_ref(repo: Path | str, branch: str) -> tuple[str, str]:
    """The ref a capable host compares a handed-off branch against (GRPH-2599).

    Another host pushed `branch`. This clone has that work as `<remote>/<branch>`,
    not as a local head: `rev-list main..gb/x` fails with "unknown revision" and
    `commits_beyond_base` reads the failure as zero. Fetch the branch and compare
    `<remote>/<branch>`. The PR is still opened for the bare name.

    Returns `(ref, "")` or `("", why)`. An unreadable ref is not zero commits.
    A local branch is used only when this clone has no remote, or the fetch did
    not produce the remote ref and the local head is already here — this host's
    own checkout, not a substitute for a fetch that failed to find the other
    host's branch.

    The ref is returned fully qualified (`refs/remotes/<remote>/<branch>`, or
    `refs/heads/<branch>` for the local fallback): a tag named `<remote>/<branch>`
    or `<branch>` would otherwise answer the caller's `rev-list`/`rev-parse` with
    the tag's commit, reading the other host's work as zero (GRPH-3350).
    """
    try:
        remote = remote_for(repo)
    except (OSError, GitError) as exc:
        return "", f"could not read {branch}: {exc}"
    if remote:
        ref = f"refs/remotes/{remote}/{branch}"
        proc = _bounded_git(
            ["git", "fetch", "--quiet", remote,
             f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"],
            repo,
        )
        try:
            if proc.returncode == 0 and _commit_sha(repo, ref):
                return ref, ""
            local = branch_rev(repo, branch)
            if _commit_sha(repo, local):
                return local, ""
        except OSError as exc:
            return "", f"could not read {ref}: {exc}"
        detail = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")
        if len(detail) > 200:
            detail = detail[:200]
        return "", detail or f"could not read {ref}"
    try:
        local = branch_rev(repo, branch)
        if _commit_sha(repo, local):
            return local, ""
    except OSError as exc:
        return "", f"could not read {branch}: {exc}"
    return "", f"{branch} is not in this clone and it has no remote"


def _resolves(repo: Path | str, ref: str) -> bool:
    proc = _bounded_git(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], repo)
    return proc.returncode == 0 and bool((proc.stdout or "").strip())


class RemoteNotAsked(GitError):
    """The remote could not be asked for a branch, or could not hand over its tip. A fact
    about this machine at this moment, not about the branch (GRPH-2561)."""


def branch_ref(repo: Path | str, branch: str) -> str:
    """What to read `branch` at in this repository: its bare name when that resolves
    here, else the commit the REMOTE holds for it, fetched (GRPH-2561).

    A drain's own repository fetches only the default branch
    (`+refs/heads/main:refs/remotes/origin/main`), so a signed-off branch whose worktree
    is gone resolves neither as `gb/x` nor as `origin/gb/x` there, while the remote still
    carries it — the state GRPH-2551 was reopened from. The remote is asked rather than a
    tracking ref trusted, which is only as fresh as the last fetch that covered it; the
    tracking ref is the fallback when the remote cannot be asked. The tip is fetched by
    ref and read by sha, so no ref in this repository moves.

    `RemoteNotAsked` when the remote could not answer or the tip could not be fetched.
    A plain `GitError` when the answer is known: the branch is in neither place.
    """
    if _resolves(repo, branch):
        return branch
    there = remote_name(repo, branch)
    if not there.remote:
        raise GitError(f"{branch} is not a branch in this repository, which has no remote "
                       f"to ask for it")
    if not there.known:
        tracking = f"{there.remote}/{branch}"
        if _resolves(repo, tracking):
            return tracking
        raise RemoteNotAsked(f"{branch} is not a branch in this repository and "
                             f"{there.remote} could not be asked for it: {there.reason}")
    if not there.exists:
        raise GitError(f"{branch} is not a branch in this repository and {there.remote} "
                       f"has no such head")
    if not _resolves(repo, there.sha):
        proc = _bounded_git(["git", "fetch", "-q", "--no-tags", "--no-write-fetch-head",
                             there.remote, f"refs/heads/{branch}"], repo)
        if proc.returncode != 0 or not _resolves(repo, there.sha):
            reason = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")[:200]
            raise RemoteNotAsked(f"{branch} is on {there.remote} at {there.sha[:12]} but "
                                 f"could not be fetched: "
                                 f"{reason or 'the commit did not arrive'}")
    return there.sha


def count_beyond_base(repo: Path | str, branch: str, base: str) -> int:
    """`commits_beyond_base` that never reads a failure as zero (GRPH-2561).

    The branch is read at `branch_ref`, so one only the remote holds is still counted.
    When git cannot answer — the branch is nowhere, a non-zero exit, output that is not a
    number — `GitError` carries the reason, so the caller says "could not compare" instead
    of "no commits beyond".
    """
    ref = branch_ref(repo, branch)
    proc = _bounded_git(["git", "rev-list", "--count", f"{base}..{ref}"], repo)
    if proc.returncode != 0:
        reason = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")[:200]
        raise GitError(reason or f"git rev-list exited {proc.returncode}")
    out = (proc.stdout or "").strip()
    try:
        return int(out)
    except ValueError:
        raise GitError(f"git rev-list --count answered {out[:80]!r}, not a number") from None


def remote_name(repo: Path | str, branch: str) -> RemoteName:
    """Ask the remote whether `branch` is already a head.

    `ls-remote`'s pattern is broader than one ref, so the answer is the line whose
    ref is exactly `refs/heads/<branch>`. No remote is a known absence. A non-zero
    exit is unknown, and the reason is kept so the wave can say why it stopped.
    """
    remote = remote_for(repo)
    if not remote:
        return RemoteName(known=True, exists=False)
    proc = _bounded_git(
        ["git", "ls-remote", "--heads", remote, f"refs/heads/{branch}"], repo,
    )
    if proc.returncode != 0:
        reason = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")
        if len(reason) > 200:
            reason = reason[:200]
        return RemoteName(
            known=False, exists=False, remote=remote,
            reason=reason or "ls-remote failed",
        )
    want = f"refs/heads/{branch}"
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == want:
            return RemoteName(known=True, exists=True, remote=remote, sha=parts[0])
    return RemoteName(known=True, exists=False, remote=remote)


def worktree_key(path: str | Path) -> str:
    """One spelling for a checkout path.

    `git worktree list --porcelain` prints `C:/Users/...`. `str(Path)` on
    Windows is `C:\\Users\\...`. A substring check of one against the other
    reads a checkout that is still there as absent (GRPH-1785).
    """
    text = str(path).strip().strip('"')
    if "\\" in text or (len(text) >= 2 and text[1] == ":"):
        text = PureWindowsPath(text).as_posix()
    else:
        text = PurePosixPath(text).as_posix()
    if len(text) > 1:
        text = text.rstrip("/")
    return text


def porcelain_lists_worktree(text: str, path: str | Path) -> bool:
    """True when `git worktree list --porcelain` names `path`.

    Separators are normalised on both sides. A forward-slash line matches a
    backslash path, and the reverse.
    """
    prefix = "worktree "
    want = worktree_key(path)
    return any(
        worktree_key(line[len(prefix):]) == want
        for line in text.splitlines()
        if line.startswith(prefix)
    )


def worktree_holding(repo: Path | str, branch: str) -> Path | None:
    """The worktree in this clone that has `branch` checked out, or None.

    The primary checkout is included. A detached worktree is not: it does not
    lock the branch name, so `worktree add` of that branch can still succeed.
    """
    branch = (branch or "").strip()
    if not branch:
        return None
    current: Path | None = None
    for line in _git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            current = Path(worktree_key(line.split(" ", 1)[1]))
        elif line == f"branch refs/heads/{branch}" and current is not None:
            return current
    return None


def holds_branch_tip(repo: Path | str, branch: str, worktree: Path) -> bool:
    """True when `worktree`'s HEAD is the local tip of `branch` (GRPH-2031).

    That is what "removing it keeps every commit" rests on: whatever the
    checkout has committed, the branch ref has too. A HEAD or a ref git cannot
    read is not a match.
    """
    local = _git(worktree, "rev-parse", "--verify", "--quiet", "HEAD", check=False).strip()
    tip = _git(
        repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}",
        check=False,
    ).strip()
    return bool(local) and local == tip


def remove_worktree(repo: Path | str, path: Path) -> None:
    """Remove a linked worktree. A dirty tree is refused; never `--force`."""
    _git(repo, "worktree", "remove", str(path))


def remote_for(repo: Path | str) -> str:
    """The remote this repository pushes to, or "" when it has none.

    `origin` when it exists, else the only remote there is. Two-or-more without an `origin`
    is not guessed at: pushing a worker's branch to the wrong place is worse than not
    pushing, and the refusal names what it found.
    """
    remotes = [r for r in _git(repo, "remote", check=False).splitlines() if r.strip()]
    if "origin" in remotes:
        return "origin"
    return remotes[0] if len(remotes) == 1 else ""


def late_branch_prefix(branch: str, item: str) -> str:
    """`<branch>--<item>--late`, the name `divert_branch` publishes a salvage under.

    Empty when `item` is empty. A search with no item would match every `--late` ref,
    including another item's. `divert_branch` itself, given no item, still uses the
    label `late` (`<branch>--late--late`); that fallback is not a thing to resume.
    """
    label = re.sub(r"[^A-Za-z0-9]+", "-", (item or "").strip()).strip("-")
    if not branch or not label:
        return ""
    return f"{branch}{ITEM_BRANCH_SEP}{label}--late"


def divert_branch(repo: Path | str, branch: str, item: str = "") -> str:
    """A new branch at `branch`'s tip. `branch` itself is not moved.

    The salvage that must not be published under `branch` still has to exist somewhere
    a person can find it (GRPH-830). Forcing `branch` to stay put and forcing this name
    onto an existing commit are different acts: an existing side branch at another
    commit is somebody's work, so the name grows the tip sha rather than being reset.
    """
    # GRPH-3339. Branches are read by `refs/heads/`: a tag named like `branch` is not
    # the commit to divert, and one named like the divert is not what the divert holds.
    sha = _git(repo, "rev-parse", "--verify",
               f"{branch_rev(repo, branch)}^{{commit}}").strip()
    # No item: the historical label is `late`, so the ref is `<branch>--late--late`.
    # `late_branch_prefix` refuses that search on purpose (GRPH-2735).
    name = late_branch_prefix(branch, item) or (
        f"{branch}{ITEM_BRANCH_SEP}late--late")
    if branch_exists(repo, name):
        have = _git(repo, "rev-parse", "--verify", f"refs/heads/{name}^{{commit}}").strip()
        if have == sha:
            return name
        name = f"{name}-{sha[:8]}"
        if branch_exists(repo, name):
            have = _git(repo, "rev-parse", "--verify",
                        f"refs/heads/{name}^{{commit}}").strip()
            if have != sha:
                raise GitError(
                    f"{name} exists at {have[:12]}, not {sha[:12]}; not moving it"
                )
            return name
    _git(repo, "branch", name, sha)
    return name


def _commit_sha(repo: Path | str, ref: str) -> str:
    if not (ref or "").strip():
        return ""
    return _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}",
                check=False).strip()


def _remote_tip_in_trunk(repo: Path | str, branch: str, tip: str) -> bool:
    """True when the remote ref already points at a trunk commit, and `tip` is not it.

    Pushing `branch` would move that ref. Asked only when the ledger could not be read:
    an unfetched evidence sha is omitted from a list that was actually read, and this
    is not that question. A remote ref this clone has never fetched is not "in the
    trunk" — nothing is diverted for a ref that is not here.
    """
    remote = remote_for(repo)
    if not remote or not tip:
        return False
    remote_tip = _commit_sha(repo, f"refs/remotes/{remote}/{branch}")
    if not remote_tip or remote_tip == tip:
        return False
    trunk = default_ref(repo, remote)
    if not trunk:
        return False
    return reaches(repo, trunk, remote_tip) is True


def salvage_push_target(repo: Path | str, branch: str, base: str,
                        landed: list[str] | None, *, item: str = "") -> tuple[str, str]:
    """Where a salvage — or a later rework — may be pushed (GRPH-1053).

    Returns `(branch_to_push, reason)`. An empty reason means `branch` itself is safe.

    `landed` is commits of this item that are already in the trunk. `None` is not an
    empty list: the evidence was not read (`NotPermitted`, the tool missing from the
    client's allowlist, the server dark). An empty list is a read that named nothing
    this clone can see, including a sha it has never fetched. Those two must not take
    the same path — the empty list still publishes `branch`, and `None` must not move
    a ref whose tip is already in the trunk.

    Two pushes lose one:

    * The cut `base` does not contain a landed commit, and neither does `branch`.
      Pushing `branch` publishes a line written before the fix, under the name the fix
      uses.
    * `branch` contains the landed commit and the tip has moved past it — a salvage
      commit, or a child that kept editing after the fix landed. Pushing fast-forwards
      the fix's branch onto that tip.

    A salvage tip that sits on earlier non-salvage commits diverts even when nothing
    has reached the trunk yet: the WIP becomes the tip a reviewer would merge, which
    is how salvage commits landed on top of real fixes. The ordinary salvage — the
    only commit beyond `base` — still pushes as `branch`. That is the commit the next
    child resumes, and diverting it would hide the only copy of the work.

    A landed commit this clone has never fetched is not in `landed`. Unknown is not
    "missing", and treating it as missing would divert every salvage on a fresh clone.
    """
    # GRPH-3339. The branch is read as `branch_rev`: with a tag of the same name the
    # short name is the tag's commit, and the divert was decided on that commit.
    rev = branch_rev(repo, branch)
    tip = _commit_sha(repo, rev)
    if not tip:
        return branch, ""
    subject = _git(repo, "log", "-1", "--format=%s", rev, check=False).strip()
    salvage_tip = is_salvage_subject(subject)
    beyond = commits_beyond_base(repo, branch, base) if base else 0
    on_real_work = salvage_tip and beyond > 1
    reason = ""
    if landed is None:
        # Not "nothing landed". The read did not happen. A ref already in the trunk
        # is not moved; an unfetched sha never arrives here, because that read
        # returned a list with the sha left out.
        if _remote_tip_in_trunk(repo, branch, tip):
            reason = ("tip would move a branch already in the trunk; "
                      "the landed-commit check did not run")
    else:
        known = [sha for raw in landed if (sha := _commit_sha(repo, raw))]
        # Landed *after* this cut: the base does not contain them. A commit the base
        # already has is history the child started from, not a fix this push would cover.
        landed_after_cut = [
            sha for sha in known
            if base and reaches(repo, base, sha) is False
        ]
        for sha in landed_after_cut:
            contained = reaches(repo, rev, sha)
            if contained is False:
                reason = f"base does not contain landed {sha[:12]}"
                break
            if contained is True and sha != tip:
                reason = f"tip moves past landed {sha[:12]}"
                break
    if not reason and on_real_work:
        reason = "salvage commit sits on top of earlier work"
    if not reason:
        return branch, ""
    return divert_branch(repo, branch, item), reason


def push_branch(repo: Path | str, branch: str, base: str) -> Pushed:
    """Put a reaped branch where the reviewer can read it (GRPH-750).

    **Salvage commits; this publishes.** They are separate steps because they answer to
    different things: committing is local bookkeeping the supervisor owes the work, and
    pushing reaches outside the machine. Keeping them apart is also what lets a vendor that
    pushes for itself (claude, cursor and qwen-code all have shells) make this a no-op rather
    than a duplicate.

    Pushed when the branch is AHEAD of its base, whoever committed it — that, not who did the
    committing, is the condition for "there is work a reviewer needs to see". Already-pushed
    is a cheap no-op on git's side.

    Uses whatever git credential the operator's own session already has. The supervisor holds
    a Graphban API key and no git credential, and inventing one here would be a second
    credential path for a thing `git push` already does correctly.
    """
    ahead = commits_beyond_base(repo, branch, base) if base else 0
    if not ahead:
        return Pushed(branch=branch, skipped=True,
                      reason="nothing beyond its base to publish")
    remote = remote_for(repo)
    if not remote:
        return Pushed(branch=branch, skipped=True,
                      reason="this repository has no remote (or several and no `origin`), so "
                             "the branch stays local and the reviewer cannot read it")
    try:
        # Full names on both sides (GRPH-3339). With a tag named like the branch, the
        # short source "matches more than one" and git refuses the push.
        _git(repo, "push", "-q", remote, f"refs/heads/{branch}:refs/heads/{branch}")
    except GitError as exc:
        # Loud, never silent. A branch that did not reach the remote is invisible to review,
        # and a supervisor that swallowed the failure would leave the reviewer to infer it
        # from an empty diff — which is exactly the defect this exists to close.
        return Pushed(branch=branch, remote=remote, reason=f"push refused: {push_refusal(str(exc))}",
                      rejected=push_rejected(str(exc)))
    # GRPH-2479. The branch itself now holds the name on the remote; the claim is spent.
    release_remote_name(repo, branch)
    return Pushed(branch=branch, remote=remote, ok=True)


@dataclass(frozen=True)
class WorktreeSweep:
    """What became of the processes still working inside a worktree at reap (GRPH-3289).

    `stopped` are the pids signalled because they were proven to come from the ended
    child: working directory inside the tree AND the child's marker in their environment
    (GRPH-3294). `uncertain` are processes left running and named because their location
    or ownership could not be established. `skipped` means the sweep stopped on a
    failed prerequisite or lookup. If a start-time recheck failed after a signal,
    `stopped` records the pids already signalled and no further signals are sent.
    `reason` also explains, on a sweep that was NOT skipped, why a named process
    was left running — an environment that could not be read (GRPH-3318).
    """

    stopped: tuple[int, ...] = ()
    uncertain: tuple[int, ...] = ()
    skipped: bool = False
    reason: str = ""


#: How long the sweep waits for the processes it signalled to actually be gone before the
#: caller removes the folder they were writing into. SIGKILL is guaranteed; this is the
#: real wait for it to land, bounded so one stuck pid cannot hang the reap.
SWEEP_EXIT_WAIT = 5.0

#: How long the sweep waits after SIGTERM before SIGKILLing what is still running
#: (GRPH-3294). Bounded so one process that ignores TERM cannot hang the reap.
SWEEP_TERM_WAIT = 2.0

#: Events name at most this many processes, with the full count beside the list
#: (GRPH-3294). One failed `lsof` named about 520 processes with full command lines
#: in a single 155 KB event.
SWEEP_EVENT_LIMIT = 20


def worktree_is_locked(path: Path | str) -> bool | None:
    """Whether git has this worktree under `git worktree lock` (GRPH-3294).

    None when git could not be asked. A path that is not a repository at all cannot
    be a locked worktree, so that answer is False rather than None — the sweep's
    other gates still apply to it.
    """
    target = Path(path).resolve()
    try:
        out = _git(Path(path), "worktree", "list", "--porcelain")
    except GitError as exc:
        if "not a git repository" in str(exc):
            return False
        return None
    current: Path | None = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            current = Path(line[len("worktree "):]).resolve()
        elif line.startswith("locked") and current == target:
            return True
    return False


def _sweep_still_running(pid: int) -> bool | None:
    """None means the PID still exists but its state could not be read."""
    if not hostos.pid_is_alive(pid):
        return False
    zombie = hostos.pid_zombie_status(pid)
    if zombie is not None:
        return not zombie
    # The parent may have reaped the process between kill(pid, 0) and ps.
    return None if hostos.pid_is_alive(pid) else False


def sweep_worktree_processes(
    path: Path | str, *, keep_pids: Iterable[int] | None = None,
    marker: str | None = None,
) -> WorktreeSweep:
    """Report processes working inside `path` before the worktree is removed.

    A process is stopped only when it is PROVEN to come from the ended child
    (GRPH-3294): its working directory is inside the tree AND its environment carries
    that child's `marker` — the random value `spawn` put there, which every process the
    child starts inherits, even into a new session. A working directory alone does not
    show who started a process: a person's shell, an editor or a live sibling's detached
    helper can all work inside the tree. No recorded marker (a child that predates this
    change), no marker in the environment, or an environment that cannot be read all
    mean not proven, and the process is left running. A process with a controlling
    terminal is left running and named even when it carries the marker: it is an
    interactive session, not a leftover (GRPH-3298).

    By default (`keep_pids` None), report a skipped sweep and leave every process
    running. Pass the live children's pids to enable signalling, including an empty
    collection when the caller knows there are no live children; those pids and their
    descendants are never signalled, nor are the sweeper itself and its ancestors.

    A locked worktree (`git worktree lock`) is not swept at all, on any pass: the record
    stays, so a sweep that signalled inside it would kill again on every later pass.
    Every `ps`/`lsof` ask is bounded; a timeout or failure signals nothing and is
    reported as skipped with a reason. A failed initial start-time lookup skips the
    sweep before any candidate is signalled. An unreadable live process environment
    demotes only that process (GRPH-3318): it is not proven, so it is left running
    and named with the reason, while processes individually proven are still
    stopped. macOS hides the environment of its own protected programs (`/bin/sh`,
    `/bin/sleep`), and one of them in the folder must not disarm the cleanup of the
    rest. A proven process's start time is read again just before each signal, so a
    reused pid is not hit. SIGTERM goes first; SIGKILL only to what is still running
    after `SWEEP_TERM_WAIT`.

    Events name processes by pid and program name only — never arguments or
    environment — and list at most `SWEEP_EVENT_LIMIT` with the full count.

    Runs for a child stopped at its wall-clock limit and one that exits on its own alike:
    both end in `reap`, which calls this.
    """
    from . import observe

    root = Path(path).resolve()
    if not hostos.cwd_sweep_supported():
        reason = "process working directories cannot be read on this platform"
        observe.emit("worktree_sweep_skipped", worktree=str(root), reason=reason)
        return WorktreeSweep(skipped=True, reason=reason)

    locked = worktree_is_locked(root)
    if locked is not False:
        reason = (
            "the worktree is locked (git worktree lock): nothing in it is signalled"
            if locked else
            "could not ask git whether the worktree is locked: nothing is signalled"
        )
        observe.emit("worktree_sweep_skipped", worktree=str(root), reason=reason)
        return WorktreeSweep(skipped=True, reason=reason)

    stopped: list[int] = []

    def _skip(reason: str, uncertain: list[int] | None = None) -> WorktreeSweep:
        fields: dict = {"worktree": str(root), "reason": reason}
        if stopped:
            fields["stopped"] = stopped[:SWEEP_EVENT_LIMIT]
            fields["stopped_count"] = len(stopped)
        if uncertain is not None:
            fields["uncertain"] = _named_processes(uncertain)
            fields["uncertain_count"] = len(uncertain)
        observe.emit("worktree_sweep_skipped", **fields)
        return WorktreeSweep(stopped=tuple(stopped), uncertain=tuple(uncertain or ()),
                             skipped=True, reason=reason)

    def _lookup_failed(pid: int, field: str) -> WorktreeSweep:
        # A recheck can fail after earlier signals. Report those and stop immediately.
        outcome = "no further signals sent" if stopped else "nothing was signalled"
        return _skip(f"the process {field} lookup (ps) failed or timed out: {outcome}", [pid])

    def _wait_for_exit(seconds: float) -> WorktreeSweep | None:
        deadline = time.monotonic() + seconds
        pending = stopped
        while pending and time.monotonic() < deadline:
            running = []
            for pid in pending:
                alive = _sweep_still_running(pid)
                if alive is None:
                    return _lookup_failed(pid, "state")
                if alive:
                    running.append(pid)
            pending = running
            if pending:
                time.sleep(0.05)
        return None

    parents = hostos.process_parents()
    if parents is None:
        return _skip("the process parent listing (ps) failed or timed out: nothing was signalled")

    # The sweeper's own pid and its ancestors are never signalled: the shell that ran
    # the sweep from inside the tree used to die with it, because only os.getpid() was
    # kept. The sweeper's DESCENDANTS are not kept for that reason: the leak this sweep
    # exists to stop is often still a child of this process (a test starts it here).
    keep = {os.getpid(), *(int(p) for p in (keep_pids or ()) if int(p) > 0)}
    roots = {p for p in keep if p != os.getpid()}
    ancestor = os.getpid()
    for _ in range(64):
        ancestor = parents.get(ancestor, 0)
        if ancestor <= 1:
            break
        keep.add(ancestor)

    listed = hostos.own_live_pids()
    if listed is None:
        return _skip("the process listing (ps) failed or timed out: nothing was signalled")
    candidates = [p for p in listed if p not in keep]
    cwds = hostos.process_cwds(candidates)
    if cwds is None:
        return _skip(
            "the working-directory listing (lsof) failed or timed out: nothing was signalled")
    uncertain: list[int] = []
    # Finish the ownership and start-time checks for all candidates before signalling
    # any of them. A failed lookup must also protect earlier candidates (GRPH-3294).
    unreadable: list[int] = []
    proven: list[tuple[int, str]] = []
    for pid in candidates:
        cwd = cwds.get(pid)
        if cwd is None:
            uncertain.append(pid)
            continue
        try:
            inside = Path(cwd).resolve().is_relative_to(root)
        except OSError:
            uncertain.append(pid)
            continue
        if not inside:
            continue
        if keep_pids is None:
            uncertain.append(pid)
            continue
        if roots:
            owned = _belongs_to_kept(pid, roots, parents)
            if owned is None:
                uncertain.append(pid)
                continue
            if owned:
                continue
        if not marker:
            uncertain.append(pid)
            continue
        carries = hostos.process_env_marker(pid)
        if carries is None:
            alive = _sweep_still_running(pid)
            if alive is None:
                return _lookup_failed(pid, "state")
            if alive:
                # Not proven is about THIS process only: it is left running and
                # named, and the proven candidates are still stopped (GRPH-3318).
                unreadable.append(pid)
                uncertain.append(pid)
            continue
        if carries != marker:
            continue  # proven NOT the ended child's: left running, not named
        tty = hostos.process_has_controlling_tty(pid)
        if tty is None:
            return _lookup_failed(pid, "controlling-terminal")
        if tty:
            # A controlling terminal means an interactive session — a person's shell
            # can carry the marker through a tmux server the child started. Left
            # running and named, even though the marker matches (GRPH-3298).
            uncertain.append(pid)
            continue
        token = hostos.process_start_token(pid)
        if token is None:
            return _lookup_failed(pid, "start-time")
        proven.append((pid, token))

    for pid, token in proven:
        # Read the start time again just before the signal: a pid reused between the
        # proof and the kill is a different process and is not signalled.
        current = hostos.process_start_token(pid)
        if current is None:
            return _lookup_failed(pid, "start-time")
        if current != token:
            uncertain.append(pid)
            continue
        hostos.end_pid(pid, signal.SIGTERM)
        stopped.append(pid)

    if stopped:
        failure = _wait_for_exit(SWEEP_TERM_WAIT)
        if failure:
            return failure
        signalled = set(stopped)
        for pid, token in proven:
            if pid not in signalled:
                continue
            alive = _sweep_still_running(pid)
            if alive is None:
                return _lookup_failed(pid, "state")
            if not alive:
                continue
            current = hostos.process_start_token(pid)
            if current is None:
                return _lookup_failed(pid, "start-time")
            if current != token:
                continue
            hostos.end_pid(pid)  # SIGKILL, only to what outlived SIGTERM
        failure = _wait_for_exit(SWEEP_EXIT_WAIT)
        if failure:
            return failure

    # A pid whose cwd could not be read may simply have exited between the enumeration
    # and the read. Only name one that is still running: "left running and uncertain" is
    # not true of a process that is already gone — and a zombie answers `kill(pid, 0)`
    # while being exactly that, so it is excluded too rather than named on every sweep.
    still_uncertain = []
    for pid in uncertain:
        alive = _sweep_still_running(pid)
        if alive is None:
            return _lookup_failed(pid, "state")
        if alive:
            still_uncertain.append(pid)
    uncertain = still_uncertain

    if keep_pids is None:
        return _skip(
            "no live child roster supplied: cannot distinguish live children from leaks",
            uncertain)
    if not marker:
        return _skip(
            "the ended child has no recorded marker: cannot prove which processes it "
            "started, so nothing was signalled", uncertain)
    reason = ""
    if any(pid in uncertain for pid in unreadable):
        reason = ("a process environment could not be read: that process is not proven "
                  "and was left running")
    if stopped or uncertain:
        fields: dict = {
            "worktree": str(root),
            "stopped": stopped[:SWEEP_EVENT_LIMIT], "stopped_count": len(stopped),
            "uncertain": _named_processes(uncertain), "uncertain_count": len(uncertain),
        }
        if reason:
            fields["reason"] = reason
        observe.emit("worktree_sweep", **fields)
    return WorktreeSweep(stopped=tuple(stopped), uncertain=tuple(uncertain), reason=reason)


def _named_processes(pids: list[int]) -> list[dict]:
    """Pid and program name only, at most `SWEEP_EVENT_LIMIT` (GRPH-3294).

    Never arguments or environment: both can hold secrets, and the count beside the
    list is what keeps a truncated list from reading as the whole of it.
    """
    return [{"pid": p, "name": hostos.process_name(p)} for p in pids[:SWEEP_EVENT_LIMIT]]


def _belongs_to_kept(pid: int, roots: set[int], parents: dict[int, int]) -> bool | None:
    """Whether `pid` is one of `roots` or descends from one.

    None when the parent chain cannot be read far enough to say — a missing
    parent, or a cycle. False when the chain ends at init (ppid <= 1) without
    meeting a root. One level is not enough: a live child's helper can itself
    have started the process whose cwd is inside the tree being swept.
    """
    current = pid
    seen: set[int] = set()
    for _ in range(64):
        if current in roots:
            return True
        if current in seen:
            return None
        seen.add(current)
        parent = parents.get(current)
        if parent is None:
            return None
        if parent <= 1:
            return False
        current = parent
    return None


def reap(
    wt: Worktree, message: str | None = None, *, keep_pids: Iterable[int] | None = None,
    marker: str | None = None,
) -> Reaped:
    """Classify, salvage if there is anything to save, then remove the worktree.

    Removal is never forced, and the leftover check above is what that actually rests
    on. Measured: `git worktree remove` without `--force` still deletes IGNORED files
    without complaint, so git's own refusal covers less than it sounds like it does —
    it protects tracked modifications and non-ignored untracked files, and nothing
    else. The explicit check is the guard; not passing `--force` is the second line.

    Either way an unexpected leftover reports `LEFT_DIRTY` and the worktree stays on
    disk for a human. Disk growing is a much smaller problem than work disappearing.

    With an explicit `keep_pids`, first stop what the ended child left running inside the tree
    (GRPH-3289): a background dev server in its own session outlives the group signal and
    would keep writing into — and so keep alive — the folder this is about to remove.
    `keep_pids` names the live children that must never be signalled, nor any
    process that descends from them. The default None reports potential leaks
    without signalling any process. `marker` is the ended child's recorded environment
    marker (GRPH-3294): only processes proven to carry it are stopped, and a child with
    no recorded marker leaves everything running.
    """
    try:
        sweep_worktree_processes(wt.path, keep_pids=keep_pids, marker=marker)
    except Exception as exc:  # noqa: BLE001 — salvage must survive a broken sweep
        # GRPH-3298: a host-wide read raised (a non-UTF-8 process name) and the
        # exception left reap before salvage, so the child's uncommitted work never
        # reached its branch. The sweep is best-effort; the salvage is the point.
        from . import observe
        observe.emit(
            "worktree_sweep_skipped", worktree=str(wt.path),
            reason=f"the process sweep raised {type(exc).__name__}; it stopped early",
        )

    result: Salvage | None = None
    disposition = Disposition.CLEAN

    if is_dirty(wt.path):
        result = salvage(wt.path, message)
        disposition = Disposition.SALVAGED if result.committed else Disposition.ONLY_CREDENTIAL

    # Walk step 8: after reap, the child's seat file is gone — including the Cursor
    # case, which is the one that lives inside the worktree.
    for rel in SEAT_FILES:
        seat = wt.path / rel
        if seat.exists():
            seat.unlink()

    leftover = porcelain(wt.path) + seats_present(wt.path)
    # GRPH-2479. A reviewer's tree, or a child that never started: nothing was built, so
    # nothing will ever be pushed under this name, and the claim `create` made goes back.
    release_unused_name(wt.repo, wt.branch)
    # Diff shape is taken AFTER salvage and BEFORE removal: uncommitted work is now on
    # the branch, and the worktree still exists to be asked.
    shape = diff_shape_against(wt.path, wt.base or "", "HEAD")
    if leftover:
        return Reaped(
            disposition=Disposition.LEFT_DIRTY,
            branch=wt.branch,
            salvage=result,
            removed=False,
            reason=f"unexpected content after salvage, not forcing removal: {leftover[:5]}",
            diff_shape=shape,
        )

    removal = subprocess.run(
        ["git", "worktree", "remove", str(wt.path)],
        cwd=str(wt.repo),
        capture_output=True,
        text=True,
    )
    if removal.returncode != 0:
        # `git worktree lock` is a deliberate human act meaning do not touch this, and
        # `--force --force` would walk straight past it. Reporting beats forcing, and
        # beats raising: the salvage above already succeeded, and turning a tidy-up
        # failure into an exception would lose that result.
        return Reaped(
            disposition=Disposition.LEFT_DIRTY,
            branch=wt.branch,
            salvage=result,
            removed=False,
            reason=f"git refused to remove the worktree: {removal.stderr.strip()}",
            diff_shape=shape,
        )
    return Reaped(disposition=disposition, branch=wt.branch, salvage=result, removed=True,
                  diff_shape=shape)


#: Salvage commits name the items they held, so the next spawn can resume the
#: right branch (P30 D9). `WIP: salvaged by gbfleet (fake) items=GRPH-1` — one item since
#: GRPH-948; the comma form is still parsed, because older salvage branches carry it.
_ITEMS_IN_SUBJECT = re.compile(r"\bitems=([A-Za-z0-9][A-Za-z0-9_,-]*)")


@dataclass(frozen=True)
class Orphan:
    """A branch a worker left behind, with no worktree checked out on it."""

    branch: str
    commit: str
    subject: str
    salvaged: bool
    #: Item keys parsed from the salvage subject. Empty when the commit pre-dates
    #: D9 or the child held nothing. Several orphans may name one item.
    item_keys: tuple[str, ...] = ()
    #: Unix committer time. Newest salvage for one item is the one to resume.
    committed_at: int = 0


def _checked_out_branches(repo: Path) -> set[str]:
    out = _git(repo, "worktree", "list", "--porcelain")
    return {
        line.split("refs/heads/", 1)[1].strip()
        for line in out.splitlines()
        if line.startswith("branch refs/heads/")
    }


def registered_worktrees(repo: Path) -> set[Path]:
    """The paths git itself lists as worktrees of `repo`, resolved.

    For anything about to DELETE a directory on the strength of a path it read out of a
    JSON file in the temp directory (GRPH-1011's `gc`, which walks rosters no supervisor
    is answerable for). `reap` runs `git status` and then `git add -A` + commit inside the
    path before it ever asks git to remove it, so a path that is not one of ours is not a
    no-op: it is a salvage commit in somebody else's checkout. Asking git first is what
    keeps the deletion scoped to trees this repository cut.

    Includes the MAIN working tree, which is the entry a caller must not act on — the
    clone is another agent's supervisor, and one lock per repository is what lets two
    agents work at once.
    """
    out = _git(repo, "worktree", "list", "--porcelain")
    prefix = "worktree "
    return {
        Path(worktree_key(line[len(prefix):])).resolve()
        for line in out.splitlines()
        if line.startswith(prefix)
    }


def orphans(repo: Path, base: str = "") -> list[Orphan]:
    """Every `gb/` branch with no worktree on it.

    `salvaged` and `item_keys` are read from the tip subject unless `base` is given; then
    every commit from `base` to the tip is read (GRPH-1022), so a salvage buried under a
    later real commit on a resumed worktree is still a salvage. `up`'s resume passes no base:
    it resumes only a branch whose tip is the salvage.

    Mechanical and complete: which branches exist, and which are unattended. What is
    deliberately NOT here is any judgement about whether a half-finished diff is worth
    continuing — resuming an item another agent has already rebuilt is how two
    divergent solutions appear. The supervisor offers; the planner decides.
    """
    attached = _checked_out_branches(repo)
    rows = _git(
        repo,
        "for-each-ref",
        "--format=%(refname:short)%09%(objectname)%09%(committerdate:unix)%09%(subject)",
        f"refs/heads/{BRANCH_PREFIX}",
    ).splitlines()

    found = []
    for row in rows:
        if not row.strip():
            continue
        branch, commit, when, subject = (row.split("\t", 3) + ["", "", "", ""])[:4]
        if branch in attached:
            continue
        salvaged, keys = is_salvage_subject(subject), _item_keys(subject)
        if base:
            history = branch_history(repo, branch, base)
            salvaged = history.carries_salvage
            keys = tuple(dict.fromkeys(k for _sha, ks in history.salvages for k in ks))
        found.append(
            Orphan(
                branch=branch,
                commit=commit,
                subject=subject,
                salvaged=salvaged,
                item_keys=keys,
                committed_at=int(when) if str(when).isdigit() else 0,
            )
        )
    return sorted(found, key=lambda o: o.branch)


def _item_keys(subject: str) -> tuple[str, ...]:
    found = _ITEMS_IN_SUBJECT.search(subject or "")
    if not found:
        return ()
    return tuple(k for k in found.group(1).split(",") if k)


def salvage_message(adapter: str, item_ids: list[str] | tuple[str, ...] = ()) -> str:
    """The salvage commit subject. Item keys make D9 resume possible.

    ONE item at most (GRPH-948). The reported salvage named three items in one commit and
    became one PR carrying all of them; `reap_held` writes one commit per item instead, and
    this refuses rather than quietly joining a list again.
    """
    if len(item_ids) > 1:
        raise ValueError(f"a salvage commit names one item, not {len(item_ids)}: {list(item_ids)}")
    msg = f"WIP: salvaged by gbfleet ({adapter})"
    if item_ids:
        msg += " items=" + item_ids[0]
    return msg


#: `gb/w-1` held GRPH-1 and GRPH-2: GRPH-2's work goes on `gb/w-1--GRPH-2`. Under the same
#: prefix, so `orphans` lists it and `choose_resume` can pick it for its own item.
ITEM_BRANCH_SEP = "--"


def item_branch(branch: str, item: str) -> str:
    """The branch that carries `item` alone, split off `branch` (GRPH-948)."""
    return f"{branch}{ITEM_BRANCH_SEP}{item}"


# ---- a branch per batch item (GRPH-2453, GRPH-P125 Batched hotspots) --------------------------
#
# One worker builds several items that share files, one after another, in ONE worktree. The
# author chose "PR per item, from main": every item has a branch of its own, cut from the
# trunk, and so a pull request, a CI run and a review of its own. The first item keeps the
# worktree's branch. Each later one gets `item_branch(<that branch>, <item>)`, cut here before
# the child starts, and the child switches to it before it builds that item.
#
# Cut from the TRUNK and never from the worktree's head. A resumed worktree's head carries the
# first item's earlier commits, and a branch cut there would put them in the next item's PR,
# which is the GRPH-948 shape this section exists to avoid. What an earlier item changes
# reaches a later one through the trunk, once it has merged: the worker merges the trunk into
# the next item's branch (`seat.batch_step_commands`).

#: How many alternative names `cut_batch_branches` tries when the first is checked out
#: somewhere else.
BATCH_NAME_TRIES = 9


@dataclass(frozen=True)
class BatchBranch:
    """The branch one batch item is built on (GRPH-2453)."""

    item: str
    branch: str
    #: The commit the branch stood at when the child was started: the trunk commit it was
    #: cut from, or the head of a branch that was already there. "" when it could not be read.
    base: str = ""
    #: True when this call created the branch. False for the first item (the worktree's own
    #: branch) and for a branch that already existed, which is never moved.
    cut: bool = False
    #: Why no branch could be made for this item, or "". The child is then told to cut it.
    reason: str = ""


def cut_batch_branches(repo: Path | str, branch: str, trunk: str,
                       items) -> list[BatchBranch]:
    """A branch for every item of a batch, the first on `branch`, the rest cut from `trunk`.

    `branch` is the worktree's own branch and stays the first item's. `trunk` is a commit
    (or a ref naming one). Every later item gets `item_branch(branch, item)` at that commit.

    Never moved, never forced. A branch already there under the item's name is that item's
    earlier work and is kept as it stands; the worker merges the trunk into it before it
    builds. One that another checkout has checked out cannot be switched to from this
    worktree, so the next free `<name>-N` is cut instead. A branch git refuses to create is
    returned with the reason, so the caller can say so and the child can cut it itself.
    """
    repo = Path(repo)
    held = [i for i in dict.fromkeys(items) if i]
    if not held:
        return []
    rows = [BatchBranch(item=held[0], branch=branch, base=_commit_sha(repo, branch))]
    cut_at = _commit_sha(repo, trunk)
    for item in held[1:]:
        want = item_branch(branch, item)
        if not cut_at:
            rows.append(BatchBranch(item=item, branch=want,
                                    reason=f"{trunk or 'the trunk'} names no commit here"))
            continue
        row = None
        names = [want] + [f"{want}-{n}" for n in range(2, BATCH_NAME_TRIES + 1)]
        for name in names:
            if not branch_exists(repo, name):
                try:
                    _git(repo, "branch", name, cut_at)
                except GitError as exc:
                    row = BatchBranch(item=item, branch=name, reason=str(exc)[:200])
                else:
                    row = BatchBranch(item=item, branch=name, base=cut_at, cut=True)
                break
            if worktree_holding(repo, name) is None:
                row = BatchBranch(item=item, branch=name, base=_commit_sha(repo, name))
                break
        rows.append(row or BatchBranch(
            item=item, branch=want,
            reason=f"{want} and {BATCH_NAME_TRIES - 1} names after it are checked out "
                   "in other worktrees"))
    return rows


def batch_item_on(branch: str, checked_out: str) -> str:
    """The batch item `checked_out` belongs to, when it was cut off `branch`, else "".

    `gb/w-1--GRPH-8` (or `gb/w-1--GRPH-8-2`) off `gb/w-1` is GRPH-8's. Read from the name
    because that is the only record: the supervisor knows a batch worker by its first
    registration, and so by its first item's branch.
    """
    prefix = f"{branch}{ITEM_BRANCH_SEP}"
    if not branch or not (checked_out or "").startswith(prefix):
        return ""
    found = _ITEM_ID.match(checked_out[len(prefix):])
    return f"{found.group(1)}-{found.group(2)}" if found else ""


# ---- which item a commit belongs to (GRPH-1407) -----------------------------------------------
#
# A bound worker builds its item, moves it to review, and keeps going. When it claimed and built
# a second item, that commit landed on the first item's branch: the first item's reviewer read a
# foreign commit and bounced, and the PR opened for the second item carried both. The worker's
# own commit subjects are the only attribution there is, so these read them.

_ITEM_ID = re.compile(r"(?<![A-Za-z0-9_-])([A-Z][A-Z0-9]{0,9})-(\d+)(?![A-Za-z0-9_])")


def _tag(item: str) -> str:
    head, sep, tail = (item or "").rpartition("-")
    return head if sep and tail.isdigit() else ""


def named_items(subject: str, tags) -> list[str]:
    """Item ids in `subject` whose project tag is one of `tags`, in order, once each.

    Only the project's own tag counts. `PRD-39` or a ticket from another tracker in a
    subject is prose, not an attribution.
    """
    wanted = {t for t in tags if t}
    out: list[str] = []
    for match in _ITEM_ID.finditer(subject or ""):
        ident = f"{match.group(1)}-{match.group(2)}"
        if match.group(1) in wanted and ident not in out:
            out.append(ident)
    return out


def attributed_commits(repo: Path | str, branch: str, base: str,
                       items) -> list[tuple[str, list[str]]]:
    """`[(sha, [ids named])]` for every commit on `branch` beyond `base`, oldest first.

    Ids are read with the tags of `items`. A commit naming none has an empty list.
    `[]` when the history cannot be read, which callers treat as "nothing to say".

    First parent only. gbfleet's `_merge_behind` merges the trunk INTO the branch (a
    `--no-ff` merge made on the branch, so the branch is the first parent) and leaves the
    cut sha where it was. Without `--first-parent`, `base..branch` walks into the trunk's
    side of that merge, and the trunk's subjects name other items of the same project:
    the branch read as carrying them, and its own item's tip was capped at the trunk's
    commit. The merge commit itself is on the first-parent line and names nothing.
    """
    tags = {_tag(i) for i in items}
    if not base or not any(tags):
        return []
    # `branch_rev`: a tag named like the branch must not be the history read (GRPH-3339).
    done = subprocess.run(["git", "log", "--first-parent", "--reverse", "--format=%H%x09%s",
                           f"{base}..{branch_rev(repo, branch)}"],
                          cwd=str(repo), capture_output=True, text=True)
    if done.returncode != 0:
        return []
    rows: list[tuple[str, list[str]]] = []
    for line in (done.stdout or "").splitlines():
        sha, _, subject = line.partition("\t")
        if sha:
            rows.append((sha, named_items(subject, tags)))
    return rows


def foreign_commits(repo: Path | str, branch: str, base: str,
                    item: str) -> list[tuple[str, list[str]]]:
    """Commits on `branch` attributed to an item that is not `item` (GRPH-1407).

    Attributed means the subject names another id of the same project and does not name
    `item`. A commit naming nothing is not foreign: it is the case `split_by_item` refuses
    when several items are in play, and on a one-item branch it is that item's.
    """
    return [(sha, ids) for sha, ids in attributed_commits(repo, branch, base, [item])
            if ids and item not in ids]


def carried_for_others(repo: Path | str, branch: str, base: str,
                       item: str) -> list[tuple[str, list[str]]]:
    """The commits that make `branch` another item's, when it holds none of `item`'s (GRPH-2832).

    A line or wave slot name (`gb/<line>-1`) is the same for every item built in that slot,
    and an item's `branch` field keeps the name from an earlier attempt. A resume by that
    name took the remote branch as the item's own prior work while it held only another
    item's unmerged commits, in review under its own PR, and the push would have moved
    that PR's head.

    `[(sha, ids)]` of the commits attributed to an item that is not `item`, when at least
    one is and none names `item`. `[]` otherwise: no commits beyond `base`, any commit
    naming `item` (the branch carries this item's work, mixed or not), nothing attributed,
    or a history that cannot be read. The branch is fetched when it is only on the remote.
    """
    if not branch or not item:
        return []
    repo = Path(repo)
    try:
        _ensure_local_branch(repo, branch)
    except (ResumeFailed, GitError):
        return []
    rows = attributed_commits(repo, branch, base or "HEAD", [item])
    if any(item in ids for _sha, ids in rows):
        return []
    return [(sha, ids) for sha, ids in rows if ids]


def describe_commits(rows: list[tuple[str, list[str]]], limit: int = 5) -> str:
    """`88200a0d0 (GRPH-2824), 7e79dedc1 (GRPH-2824)` — short shas with the ids they name."""
    shown = [f"{sha[:9]} ({', '.join(ids)})" if ids else sha[:9] for sha, ids in rows[:limit]]
    more = len(rows) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def first_item_run(repo: Path | str, branch: str, base: str,
                   items) -> tuple[str, str, list[str]]:
    """`(item, last_sha, later_items)`: the leading run of `branch` that belongs to ONE item.

    `item` is the first id a commit names; the run ends before the first commit that names
    another id and not `item`. `later_items` are the ids attributed after that, in order. An
    empty `later_items` means the whole branch is one item's, and the caller pushes it as
    it is. Commits naming nothing ride with the run they sit in.

    Only ids in `items` count, when `items` names any: the child's own items are the only
    ones its commits can be for, and an id from elsewhere in a subject is prose.
    """
    rows = attributed_commits(repo, branch, base, items)
    own = {i for i in items if i}
    owner, last, later = "", "", []
    for sha, ids in rows:
        if own:
            ids = [i for i in ids if i in own]
        if later:
            later += [i for i in ids if i not in later and i != owner]
            continue
        if not ids or (owner and owner in ids):
            last = sha
            continue
        if not owner:
            owner, last = ids[0], sha
            continue
        later += [i for i in ids if i not in later]
    return owner, last, later


def push_commit(repo: Path | str, sha: str, branch: str) -> Pushed:
    """Put `sha` on the remote as `branch`, leaving the local branch where it is (GRPH-1407).

    The shared branch a worker kept committing on stops at its first item's work: the next
    item's commits are not pushed under the first item's name, where its reviewer reads.
    """
    remote = remote_for(repo)
    if not remote:
        return Pushed(branch=branch, skipped=True,
                      reason="this repository has no remote (or several and no `origin`), so "
                             "the branch stays local and the reviewer cannot read it")
    try:
        _git(repo, "push", "-q", remote, f"{sha}:refs/heads/{branch}")
    except GitError as exc:
        return Pushed(branch=branch, remote=remote, reason=f"push refused: {push_refusal(str(exc))}",
                      rejected=push_rejected(str(exc)))
    release_remote_name(repo, branch)  # GRPH-2479: the head holds the name now
    return Pushed(branch=branch, remote=remote, ok=True)


def reap_held(
    wt: Worktree, adapter: str, items: list[str] | tuple[str, ...] = (),
    *, keep_pids: Iterable[int] | None = None, marker: str | None = None,
) -> Reaped:
    """`reap`, writing one salvage commit per held item and never one naming several (GRPH-948).

    The first item's commit lands on the worker's own branch, as before. Every other item gets
    the SAME tree committed onto the same parent, under its own subject, on
    `item_branch(branch, item)`. The tree is not divided: which uncommitted file belonged to
    which item is not something the supervisor can know, and guessing is how work is lost.
    Each item resumes from all of it; what it no longer does is share a commit, and so a PR,
    with the others.

    A batch worker's worktree may be on a later item's own branch (GRPH-2453). Then there is
    one salvage, on that branch and for that item, and `siblings` names it; see below.
    """
    held = [i for i in dict.fromkeys(items) if i]
    on = _git(wt.path, "rev-parse", "--abbrev-ref", "HEAD", check=False).strip()
    later = batch_item_on(wt.branch, on)
    if later:
        # GRPH-2453. A batch worker stopped while its worktree was on a LATER item's branch.
        # What is uncommitted there is that item's: the salvage lands on that branch (it is
        # the one checked out) and names that item, so `choose_resume` and a reader find it
        # under the right one. `wt.branch`, the first item's, carries no salvage and is
        # reported as it is; the later item is returned as a sibling for the caller to
        # publish and receipt. Named for the first item, this was a salvage for one item
        # sitting on another item's branch, with a receipt pointing at a branch without it.
        reaped = reap(wt, message=salvage_message(adapter, [later]), keep_pids=keep_pids,
                      marker=marker)
        if not (reaped.salvage and reaped.salvage.committed):
            return reaped
        return replace(
            reaped, salvage=None, siblings=((later, on),),
            disposition=(Disposition.CLEAN if reaped.disposition is Disposition.SALVAGED
                         else reaped.disposition))
    reaped = reap(wt, message=salvage_message(adapter, held[:1]), keep_pids=keep_pids,
                  marker=marker)
    commit = reaped.salvage.commit if reaped.salvage and reaped.salvage.committed else None
    if not commit or len(held) < 2:
        return reaped
    siblings: list[tuple[str, str]] = []
    failed: list[str] = []
    for item in held[1:]:
        name = item_branch(wt.branch, item)
        try:
            sha = _git(wt.repo, "commit-tree", f"{commit}^{{tree}}", "-p", f"{commit}^",
                       "-m", salvage_message(adapter, [item])).strip()
            # Never forced: a branch already there is somebody's work.
            _git(wt.repo, "branch", name, sha)
        except GitError as exc:
            failed.append(f"{item}: {str(exc)[:160]}")
            continue
        siblings.append((item, name))
    return replace(reaped, siblings=tuple(siblings), split_reason="; ".join(failed))


def is_salvage_subject(subject: str) -> bool:
    """True when `subject` is a salvage commit, not shipped work.

    Used so a salvage HEAD is never opened as a PR: those drafts were getting merged
    under a `WIP: salvaged by gbfleet` title. The prefix is the whole contract —
    `salvage_message` is the only writer.
    """
    return (subject or "").startswith("WIP: salvaged by gbfleet")


# ---- a branch judged by its whole history, not its tip (GRPH-1022) ----------------------------
#
# `is_salvage_subject(tip)` is the right question for a branch a reap just wrote, and the wrong
# one for a RESUMED worktree. `gb/p47c-1` read clean at its tip (GRPH-981's finished work) with
# GRPH-961's salvage buried beneath it, so the GRPH-926 suppression never fired and a PR from it
# would have carried another item's unreviewed WIP. The mirror of the bug GRPH-926 fixed: there
# a salvage hid real work, here real work launders a salvage.


@dataclass(frozen=True)
class BranchHistory:
    """Every first-parent commit between a base and a branch tip, read for salvage and items."""

    #: `(sha, subject)` oldest first, merges excluded.
    commits: tuple[tuple[str, str], ...] = ()
    #: `(sha, item keys)` of every salvage commit among them, oldest first. Keys are empty for
    #: a salvage that named no item (pre-D9, or a child that held nothing).
    salvages: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #: Every item the history names — salvage `items=` keys and ids in real subjects, in order.
    items: tuple[str, ...] = ()

    @property
    def carries_salvage(self) -> bool:
        return bool(self.salvages)

    @property
    def bare_salvage(self) -> bool:
        """Nothing but salvage commits: the case GRPH-926 never proposes."""
        return bool(self.commits) and len(self.salvages) == len(self.commits)

    @property
    def real_subjects(self) -> list[str]:
        return [s for _sha, s in self.commits if not is_salvage_subject(s)]


def branch_history(repo: Path | str, branch: str, base: str,
                   items=()) -> BranchHistory:
    """`branch` read commit by commit from `base` (GRPH-1022). Empty when unreadable.

    First parent and no merges, for the reason `attributed_commits` gives: a merge of the
    trunk into the branch would otherwise walk the trunk's subjects, which name other items.

    `items` are the items a caller is about to propose this branch for. They count as named
    even when no subject says them — `gb/p47c-1`'s tip names its PRD, not GRPH-981 — and their
    project tags are what an id in a real subject is read with, alongside the tags of every
    salvage key, so `PRD-47` in prose is never taken for an item.
    """
    if not base:
        return BranchHistory()
    done = subprocess.run(
        ["git", "log", "--first-parent", "--no-merges", "--reverse", "--format=%H%x09%s",
         f"{base}..{branch}"],
        cwd=str(repo), capture_output=True, text=True)
    if done.returncode != 0:
        return BranchHistory()
    commits: list[tuple[str, str]] = []
    salvages: list[tuple[str, tuple[str, ...]]] = []
    named: list[str] = [i for i in dict.fromkeys(items) if i]
    for line in (done.stdout or "").splitlines():
        sha, _, subject = line.partition("\t")
        if not sha:
            continue
        commits.append((sha, subject))
        if is_salvage_subject(subject):
            keys = _item_keys(subject)
            salvages.append((sha, keys))
            named += [k for k in keys if k not in named]
    tags = {_tag(i) for i in named} - {""}
    for _sha, subject in commits:
        if not is_salvage_subject(subject):
            named += [i for i in named_items(subject, tags) if i not in named]
    return BranchHistory(commits=tuple(commits), salvages=tuple(salvages), items=tuple(named))


def salvage_refusal(history: BranchHistory, items=()) -> str:
    """Why a branch carrying a salvage must not be proposed for `items`, or "" (GRPH-1022).

    Only a branch that CARRIES a salvage is judged here; real-work-only branches keep the
    GRPH-1407 split and foreign-commit checks. A salvage of the proposed item, finished by a
    later real commit, is the ordinary resume and proposes. Refused:

    * the history names more than one item — the salvage is another item's WIP riding under
      this one's title, and the reason names every item so a person knows what to split;
    * a salvage that names no item — nothing shows it is this item's work.
    """
    if not history.carries_salvage:
        return ""
    if len(history.items) > 1:
        shas = ", ".join(sha[:12] for sha, _ in history.salvages)
        return (f"carries salvage {shas} and names more than one item "
                f"({', '.join(history.items)}); one PR per item, so split it by hand")
    unnamed = [sha[:12] for sha, keys in history.salvages if not keys]
    if unnamed:
        return (f"carries salvage {', '.join(unnamed)} that names no item; "
                f"nothing shows it is {', '.join(items) or 'this branch'}'s work")
    return ""


def is_ancestor(repo: Path, ancestor: str, commit: str) -> bool:
    """True when `ancestor` is `commit` or an ancestor of it."""
    proc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, commit],
        cwd=str(repo), capture_output=True, text=True,
    )
    return proc.returncode == 0


def resume(repo: Path, path: Path, orphan: Orphan) -> Worktree:
    """`git worktree add` of an existing salvage branch (P30 D9).

    The dirty tree is already gone; salvage committed first. Missing branch, a
    branch that is not a descendant of the recorded salvage commit, or add
    failing: ResumeFailed — the caller spawns from HEAD and leaves this ref listed.
    Never force, never auto-suffix, never rebase.
    """
    repo = Path(repo)
    path = Path(path)
    if not branch_exists(repo, orphan.branch):
        raise ResumeFailed(f"{orphan.branch} is gone; not resuming")
    if orphan.commit and not is_ancestor(repo, orphan.commit, branch_rev(repo, orphan.branch)):
        raise ResumeFailed(
            f"{orphan.branch} is not a descendant of salvage {orphan.commit[:12]}; "
            "not resuming"
        )
    try:
        _git(repo, "worktree", "add", "-q", str(path), orphan.branch)
    except GitError as exc:
        raise ResumeFailed(f"{orphan.branch}: worktree add failed ({exc})") from exc
    sha = _git(repo, "rev-parse", f"refs/heads/{orphan.branch}").strip()
    return Worktree(path=path, branch=orphan.branch, repo=repo, base=sha)


def _restart_key(branch: str) -> str:
    return f"branch.{branch}.gbfleetstartover"


def _reason_digest(row: dict) -> str:
    reason = str(row.get("bounce_reason") or "").strip()
    return hashlib.sha256(reason.encode("utf-8")).hexdigest()[:16]


def starts_over(row: dict | None, repo: Path | str | None = None) -> bool:
    """Does this item's bounce ask for a fresh branch, and has it not had one yet?

    A bounce reason saying "start over" is the explicit choice to drop the recorded
    branch. The ledger never clears `bounce_reason` (GRPH-378), so the words are still
    there once the fresh branch has been cut and built on. `mark_restarted` records on
    that branch which reason it answered; with `repo`, a recorded branch that already
    answered this reason is continued like any other. The mark is in this clone's git
    config, so another host that picks the item up cuts once more; no commit is deleted.
    """
    if not row or "start over" not in str(row.get("bounce_reason") or "").lower():
        return False
    branch = str(row.get("branch") or "").strip()
    if repo is None or not branch:
        return True
    marked = _git(repo, "config", "--get", _restart_key(branch), check=False).strip()
    return marked != _reason_digest(row)


def mark_restarted(repo: Path | str, branch: str, row: dict) -> None:
    """Record that `branch` is the fresh cut `row`'s "start over" bounce asked for.

    Deleting the branch deletes the mark with it. Best effort: without the mark the next
    delegation cuts fresh again.
    """
    _git(repo, "config", _restart_key(branch), _reason_digest(row), check=False)


def bounce_branch_of(row: dict | None, repo: Path | str | None = None) -> str:
    """The recorded branch of a bounced item, or "".

    A bounce of a pushed PR is not a salvage: `bounce_reason` is what `was_bounced`
    reads, and `branch` is the head the next spawn must resume. Either missing is
    not a bounce-resume — cutting from the base is then the first-spawn path. So is a
    bounce that says "start over" (`starts_over`, GRPH-2904).
    """
    if not row:
        return ""
    if not str(row.get("bounce_reason") or "").strip():
        return ""
    if starts_over(row, repo):
        return ""
    return str(row.get("branch") or "").strip()


# A diverted salvage whose name grew the tip sha (`divert_branch`, when `--late` already
# pointed somewhere else). Eight is what that function appends; longer is still a sha.
_LATE_SHA = re.compile(r"^[0-9a-f]{8,40}$")


@dataclass(frozen=True)
class PriorResume:
    """The branch a re-delegation continues, and any `--late` divert it did not take.

    `why` is empty when `branch` is the item's own recorded ref. A divert that does not
    descend from that ref is `refused`: `(name, divert tip, recorded tip, sentence)`.
    """

    branch: str
    why: str = ""
    refused: tuple[tuple[str, str, str, str], ...] = ()


def _is_late_divert(name: str, prefix: str) -> bool:
    """True for `<prefix>` and `<prefix>-<sha>`, not for a nested `--late` of that name."""
    if name == prefix:
        return True
    if not name.startswith(prefix + "-"):
        return False
    return _LATE_SHA.fullmatch(name[len(prefix) + 1:]) is not None


# The tail `divert_branch` appends: `--<item>--late` or `--<item>--late-<sha>`.
# The label is what `late_branch_prefix` keeps (alnum, single hyphens). The sha
# is the eight-or-more hex `_LATE_SHA` accepts. `--` is `ITEM_BRANCH_SEP`, so a
# wave branch (`gb/w-4`, `gb/<wave>-<host>-<slot>`) does not match.
_LATE_DIVERT_TAIL = re.compile(
    r"--[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*--late(?:-[0-9a-f]{8,40})?$"
)


def resume_slot(branch: str) -> str:
    """The worktree slot of a branch being resumed.

    The last `-` segment of the branch the divert was cut from. A
    `<recorded>--<item>--late[-sha]` name ends in `late` or a sha, so every
    divert in one wave shared `<wave>-late-bounce` and the second item was
    ResumeBlocked (GRPH-2735). A name that is not a divert keeps its own last
    segment, which is what `gb/w-4` and `gb/w-5` already resolved to. A divert
    of a divert is stripped until the name is the branch it was cut from.
    Two branches that still share that last segment (`…-1` from two clones)
    get distinct directories from `resume_bounced_apart` (GRPH-3283).
    """
    name = (branch or "").strip()
    for _ in range(8):
        stripped = _LATE_DIVERT_TAIL.sub("", name)
        if not stripped or stripped == name:
            break
        name = stripped
    if not name:
        return ""
    return name.rsplit("-", 1)[-1]


def _ref_tip(repo: Path, name: str) -> str:
    """The commit the branch `name` points at, locally or on the already-fetched remote.

    Full ref names (GRPH-3339): a tag named `name` or `<remote>/<name>` resolves before
    the branch does, and the divert would be compared at the tag's commit.
    """
    tip = _commit_sha(repo, f"refs/heads/{name}")
    if tip:
        return tip
    remote = remote_for(repo)
    if remote:
        return _commit_sha(repo, f"refs/remotes/{remote}/{name}")
    return ""


def _known_branch_names(repo: Path) -> list[str]:
    """Local branch names, plus already-fetched remote ones, without the remote prefix."""
    raw = _git(repo, "for-each-ref", "--format=%(refname)",
               "refs/heads", "refs/remotes", check=False)
    remote = remote_for(repo)
    remote_prefix = f"refs/remotes/{remote}/" if remote else ""
    names: list[str] = []
    seen: set[str] = set()
    for line in raw.splitlines():
        ref = line.strip()
        if ref.startswith("refs/heads/"):
            name = ref[len("refs/heads/"):]
        elif remote_prefix and ref.startswith(remote_prefix):
            name = ref[len(remote_prefix):]
        else:
            continue
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def _late_diverts(repo: Path, branch: str, item: str, recorded_tip: str) -> PriorResume:
    """A `<branch>--<item>--late[-sha]` whose tip descends from `recorded_tip` (GRPH-2735).

    `divert_branch` publishes a salvage there so the item's branch, already attested, is
    not moved. The next delegation used to resume only the recorded ref, whose published
    tip is that attestation, and the salvage was dropped. The divert is taken only when
    its tip descends from the recorded tip (equal counts: that is the commit the salvage
    was published at). One that does not is named and left. Two that both descend and
    neither contains the other are left too: picking one would drop the other.
    """
    prefix = late_branch_prefix(branch, item)
    if not prefix or not recorded_tip:
        return PriorResume("")
    found: list[tuple[str, str, bool]] = []
    for name in _known_branch_names(repo):
        if not _is_late_divert(name, prefix):
            continue
        tip = _ref_tip(repo, name)
        if not tip:
            continue
        descends = tip == recorded_tip or is_ancestor(repo, recorded_tip, tip)
        found.append((name, tip, descends))
    if not found:
        return PriorResume("")

    def _contains(outer: str, inner: str) -> bool:
        return outer == inner or is_ancestor(repo, inner, outer)

    descending = [(name, tip) for name, tip, descends in found if descends]
    refused: list[tuple[str, str, str, str]] = []
    for name, tip, descends in found:
        if descends:
            continue
        refused.append((
            name, tip, recorded_tip,
            f"{name} at {tip} does not descend from {branch} at {recorded_tip}; "
            f"resuming {branch}",
        ))
    tops = [pair for pair in descending
            if all(_contains(pair[1], other[1]) for other in descending)]
    if not tops:
        for name, tip in descending:
            refused.append((
                name, tip, recorded_tip,
                f"{name} at {tip} descends from {branch} at {recorded_tip} but another "
                f"divert also does and neither contains the other; resuming {branch}",
            ))
        return PriorResume("", refused=tuple(refused))
    exact = [pair for pair in tops if pair[0] == prefix]
    name, tip = (exact or tops)[0]
    if tip == recorded_tip:
        why = (f"{name} is at {tip[:12]}, the same tip as {branch}; "
               "resuming the divert the salvage was published on")
    else:
        why = (f"{name} at {tip[:12]} descends from {branch} at {recorded_tip[:12]}; "
               "resuming the divert so its salvage is not dropped")
    return PriorResume(name, why, tuple(refused))


def prior_resume(repo: Path | str, row: dict | None, base: str, item: str = "") -> PriorResume:
    """What a re-delegation continues from (GRPH-1390, GRPH-2735).

    The recorded branch when a prior attempt left commits on it, or a `--late` divert of
    that branch whose tip descends from its tip. See `prior_branch_of` for the cases that
    return no branch. `item` is the id `divert_branch` encoded into the divert's name;
    without it only the recorded branch is considered.

    A fetch that failed raises `ResumeFailed` (`fetch_failed`). Returning no branch
    there is the first-spawn path, and a released item whose branch is on the remote
    was rebuilt from the base (GRPH-3329). That holds with a local branch too, when it
    is still at the base (GRPH-3339): one with commits is resumed as it is. A branch
    that is not on the remote still returns no branch: that prior work is absent.
    """
    if not row or str(row.get("status") or "") in ("done", "review"):
        return PriorResume("")
    if starts_over(row, repo):
        return PriorResume("")
    branch = str(row.get("branch") or "").strip()
    if not branch or not base:
        return PriorResume("")
    repo = Path(repo)
    try:
        unread = _ensure_local_branch(repo, branch)
    except ResumeFailed as exc:
        if exc.fetch_failed:
            raise
        return PriorResume("")
    # GRPH-3339. `_ensure_local_branch` returned, so the local branch exists. It is read
    # by its full name: the short one resolves a tag of the same name first, and a tag at
    # the base made a branch the fetch had just moved forward read as holding nothing.
    head = f"refs/heads/{branch}"
    recorded_tip = _commit_sha(repo, head)
    late = _late_diverts(repo, branch, item or str(row.get("id") or row.get("key") or ""),
                         recorded_tip)
    if late.branch:
        return late
    if commits_beyond_base(repo, head, _base_rev(repo, base)) <= 0:
        # The local branch is at the base. That is "no prior work" only when the remote
        # was read: a failed fetch may have left the work there.
        empty = unread_and_empty(repo, branch, base, unread)
        if empty is not None:
            raise empty
        return PriorResume("", refused=late.refused)
    return PriorResume(branch, refused=late.refused)


def _base_rev(repo: Path, base: str) -> str:
    """`base` by its full ref name, when it is a tracking ref or a local branch here.

    GRPH-3339. The base reaches the resume as `origin/main`, and git resolves a short
    name to a tag first. A tag `origin/main` at the branch's tip made the branch read as
    holding nothing beyond its base, which is the first-spawn path. A sha, `HEAD` or a
    full ref is returned as given.
    """
    name = (base or "").strip()
    if not name or name.startswith("refs/"):
        return base
    if _git(repo, "rev-parse", "--verify", "--quiet", f"refs/remotes/{name}",
            check=False).strip():
        return f"refs/remotes/{name}"
    return branch_rev(repo, name)


def prior_branch_of(repo: Path | str, row: dict | None, base: str, item: str = "") -> str:
    """The item's recorded branch when a prior attempt left commits on it (GRPH-1390).

    A child that committed a complete build and exited without moving the item to review
    leaves no bounce and no `WIP: salvaged` subject, so neither `bounce_branch_of` nor
    `choose_resume` sees it and the next delegation was cut from the base: the work was
    rebuilt from scratch. A recorded branch that is ahead of `base` -- local or on the
    remote -- is the head to continue from. Starting over is an explicit choice: a bounce
    reason saying "start over" returns "". Nothing beyond the base, or no such branch,
    returns "" (the first-spawn path). A fetch that failed raises `ResumeFailed`
    rather than returning "": the branch was not shown to be absent (GRPH-3329).

    A `<branch>--<item>--late[-sha]` divert whose tip descends from that head is returned
    instead (GRPH-2735). The salvage was published there so the attested ref would not
    move, and resuming the attested ref drops it. `item` is that id; a row `id` or `key`
    is the same thing when the argument is empty.
    """
    return prior_resume(repo, row, base, item).branch


def _fetch_branch(repo: Path, remote: str, branch: str) -> subprocess.CompletedProcess:
    """Fetch one tracking ref, retrying once if a stale tracking ref blocked the fetch.

    Raises `ResumeFailed` when the ref in the way cannot be removed without losing
    commits: see `_clear_ref_collision`.
    """
    args = ["git", "fetch", "--quiet", remote,
            f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"]
    proc = _bounded_git(args, repo)
    if proc.returncode != 0 and _ref_collision((proc.stderr or proc.stdout or "").lower()):
        if _clear_ref_collision(repo, remote, branch):
            return _bounded_git(args, repo)
    return proc


def _tracking_ref_appeared(repo: Path, remote: str, branch: str) -> bool:
    return bool(_git(repo, "rev-parse", "--verify", "--quiet",
                     f"refs/remotes/{remote}/{branch}", check=False).strip())


def _ref_collision(low: str) -> bool:
    """A tracking ref at a conflicting path blocks the destination's creation (GRPH-3339).

    `refs/remotes/origin/gb` left over from a deleted branch makes the fetch of `gb/x`
    fail with this, and `refs/remotes/origin/gb/x` does the same to the fetch of `gb`,
    every pass, until the stale ref is gone. The quiet form is what `--quiet` prints;
    the lock form is the same failure without it.
    """
    return ("some local refs could not be updated" in low
            or ("cannot lock ref" in low and "exists; cannot create" in low))


def _blocking_tracking_refs(repo: Path, remote: str, branch: str) -> list[str]:
    """The tracking refs git cannot hold beside `refs/remotes/<remote>/<branch>`.

    A ref name cannot be a path inside another ref name. So the blocker is the one ref
    at a parent path (`origin/gb` for `gb/x`), or every ref beneath the destination
    (`origin/gb/x`, `origin/gb/y/z` for `gb`). The two cannot both exist.
    """
    prefix = f"refs/remotes/{remote}/"
    parts = branch.split("/")
    for i in range(1, len(parts)):
        parent = prefix + "/".join(parts[:i])
        if _git(repo, "rev-parse", "--verify", "--quiet", parent, check=False).strip():
            return [parent]
    out = _git(repo, "for-each-ref", "--format=%(refname)", f"{prefix}{branch}/",
               check=False)
    return [line.strip() for line in out.splitlines() if line.strip()]


def _clear_ref_collision(repo: Path, remote: str, branch: str) -> bool:
    """Remove the stale tracking refs a fetch collided with. True when the fetch can be retried.

    GRPH-3339. The refs in the way are found by name, on either side: the parent of the
    destination, or the refs beneath it. `git remote prune` is not used. It does not see
    a ref outside the clone's refspec (a single-branch clone, or a ref fetched by name),
    and where it does see one it deletes every stale tracking ref of the remote, whatever
    commits they hold.

    A ref is deleted only when all of this holds:
    - the remote answers, still carries `branch`, and does not carry the ref's own
      branch. It cannot carry both names, so a ref it does not carry is stale;
    - every commit the ref holds is on another ref of this clone or on the remote's
      `branch`, whose objects are fetched first without writing a ref. A branch renamed
      on the remote (`gb/x` to `gb`) is the common case: the stale ref's commits are the
      new branch's own history.

    False leaves the failure temporary: the remote could not be asked, or what it said
    changed underneath. A ref holding commits found nowhere else is never deleted:
    `ResumeFailed` names it and says what to do. That is a hold (`fetch_failed`), not
    "no prior work", because the branch is on the remote and a fresh cut would leave it
    behind.
    """
    blockers = _blocking_tracking_refs(repo, remote, branch)
    if not blockers:
        return True
    prefix = f"refs/remotes/{remote}/"
    heads = {ref: f"refs/heads/{ref[len(prefix):]}" for ref in blockers}
    wanted = f"refs/heads/{branch}"
    probe = _bounded_git(
        ["git", "ls-remote", "--heads", remote, wanted, *heads.values()], repo)
    if probe.returncode != 0:
        return False
    on_remote: dict[str, str] = {}
    for line in (probe.stdout or "").splitlines():
        sha, _, name = line.partition("\t")
        on_remote[name.strip()] = sha.strip()
    tip = on_remote.get(wanted, "")
    if not tip or any(head in on_remote for head in heads.values()):
        return False
    # The objects only: `--refmap=` stops a full clone's refspec from also trying the
    # tracking ref, which is the update that collides.
    got = _bounded_git(["git", "fetch", "--quiet", "--refmap=", remote, wanted], repo)
    if got.returncode != 0 or not _commit_sha(repo, tip):
        return False
    elsewhere = [f"--exclude={ref}" for ref in blockers]
    held: dict[str, str] = {}
    only_here: list[tuple[str, int]] = []
    for ref in blockers:
        sha = _commit_sha(repo, ref)
        counted = _git(repo, "rev-list", "--count", sha, "--not", tip, *elsewhere,
                       "--all", check=False).strip() if sha else ""
        if not counted.isdigit():
            return False
        held[ref] = sha
        if int(counted):
            only_here.append((ref, int(counted)))
    if only_here:
        ref, count = only_here[0]
        more = (f" ({len(only_here) - 1} more such ref(s) under {prefix}{branch}/)"
                if len(only_here) > 1 else "")
        raise ResumeFailed(
            f"{branch} is on {remote} but could not be fetched: {ref} is in the way "
            f"(git cannot hold both names) and holds {count} commit(s) found on no other "
            f"ref{more}, so it was not deleted. Keep them with `git branch <new-name> "
            f"{ref}` and then run `git update-ref -d {ref}`, or run only the second to "
            f"drop them; not resuming",
            fetch_failed=True,
        )
    for ref, sha in held.items():
        # Old value: a ref that moved since it was measured is left where it is.
        _git(repo, "update-ref", "-d", ref, sha, check=False)
    return not _blocking_tracking_refs(repo, remote, branch)


def _fetch_refused(branch: str, remote: str,
                   proc: subprocess.CompletedProcess) -> ResumeFailed | None:
    """Why a fetch of `branch` did not give its tracking ref, or None when the branch is gone.

    None is git saying the remote does not carry the branch: the caller decides what
    that means (no prior work, or a branch that only lives here). The match reads the
    WHOLE stderr: an SSH banner can push the fatal line past any truncation. Anything
    else is a fetch that did not answer, which is temporary (`fetch_failed`).
    """
    full = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")
    low = full.lower()
    if proc.returncode != 0 and "couldn't find remote ref" in low:
        return None
    return ResumeFailed(
        f"{branch} could not be fetched from {remote} "
        f"({full[:200] or 'the tracking ref did not appear'}); not resuming",
        fetch_failed=True,
    )


_INVALID_BRANCH = ("{branch} is not a valid git branch name; fix the recorded branch "
                   "(or clear it) before this item can resume; not resuming")


def _is_branch_name(repo: Path, branch: str) -> bool:
    """True when `branch` is, letter for letter, a name a branch can have (GRPH-3339).

    `git check-ref-format --branch` alone is not that test. It reads its argument as a
    revision first, so `@{-1}` passes as the branch checked out before this one, while
    the fetch and every `refs/heads/<branch>` read use the text as written. Both must
    hold: the text is a valid ref under `refs/heads/`, and `--branch` accepts it and
    gives it back unchanged (it also refuses a leading `-` and `HEAD`).
    """
    literal = _bounded_git(["git", "check-ref-format", f"refs/heads/{branch}"], repo)
    if literal.returncode != 0:
        return False
    named = _bounded_git(["git", "check-ref-format", "--branch", branch], repo)
    return named.returncode == 0 and (named.stdout or "").strip() == branch


def _fast_forward_from_remote(repo: Path, branch: str, remote: str) -> ResumeFailed | None:
    """Move a local branch strictly behind the remote forward to the remote's tip.

    GRPH-3339. A resume used the local branch without looking at the remote, so a branch
    one commit behind started the agent on old work and the later push was rejected.
    A branch with commits the remote lacks (ahead or diverged) is never moved, and one
    checked out in a worktree is left to the flow that holds it: moving the ref under a
    checkout is not this function's to do.

    A fetch that did not answer is RETURNED as a `ResumeFailed` (`fetch_failed`), not
    raised: the local branch is usable work, and a bounced branch is still resumed from
    it with the failed fetch said out loud. What the caller must not do is read the
    local branch as the whole answer. A local branch still at the base, with the work
    on a remote that could not be reached, read as "no prior work" and the item was cut
    fresh from the base: see `unread_and_empty`. A remote that answers "no such branch"
    returns None: the branch lives only here. A stale tracking ref in the way is cleared
    and the fetch retried; one that holds commits found nowhere else raises, naming it.

    The local sha is `refs/heads/<branch>`, not the short name. A tag of the same name
    resolves first, so the ancestor check would pass on the tag and the branch would be
    moved onto the remote, dropping the local commit. The destination is that verified
    tip sha: a short `origin/<branch>` is an ambiguous object when a tag has that name.
    The update is a compare-and-swap on the sha just checked. A concurrent move of the
    branch fails the swap and is left where it is — never forced onto the tip.
    """
    if worktree_holding(repo, branch) is not None:
        return None
    proc = _fetch_branch(repo, remote, branch)
    if proc.returncode != 0 or not _tracking_ref_appeared(repo, remote, branch):
        return _fetch_refused(branch, remote, proc)
    local = _commit_sha(repo, f"refs/heads/{branch}")
    tip = _commit_sha(repo, f"refs/remotes/{remote}/{branch}")
    if local and tip and local != tip and is_ancestor(repo, local, tip):
        # Old value is the sha the ancestor check read. A mismatch means the branch
        # moved after that read; forcing it would drop the newer commit.
        _git(repo, "update-ref", f"refs/heads/{branch}", tip, local, check=False)
    return None


def unread_and_empty(repo: Path, branch: str, base: str,
                     unread: ResumeFailed | None) -> ResumeFailed | None:
    """The failed fetch to raise: the local branch holds nothing and the remote was not read.

    GRPH-3339. `unread` is what `_ensure_local_branch` returned. A local branch with
    commits beyond `base` is work to continue whatever the remote says. One with none
    proves nothing when the fetch failed: the commits may be on the remote. Starting
    there, or cutting a fresh branch because "nothing was found", leaves them behind,
    so the failure stays temporary and the next pass asks again.
    """
    if unread is None or not base:
        return None
    if commits_beyond_base(repo, f"refs/heads/{branch}", _base_rev(repo, base)) > 0:
        return None
    return unread


def _ensure_local_branch(repo: Path, branch: str) -> ResumeFailed | None:
    """Make `branch` a local ref, fetching from the remote when that is where it lives.

    The fetch names its destination ref explicitly (GRPH-3329): a single-branch clone's
    configured refspec covers only the default branch, so a bare `git fetch <remote>
    <branch>` there writes FETCH_HEAD and no tracking ref, and the resume read the branch
    as deleted. The one-shot refspec leaves the clone's configured refspec unchanged.
    A fetch that failed or timed out is reported as that, not as a branch that is gone.
    With no local branch it is raised. With one it is returned, and None otherwise: the
    local branch stands, and a caller about to conclude it holds nothing asks
    `unread_and_empty` first.

    GRPH-3339. Errors that never clear by themselves are not temporary: an invalid
    branch name is refused with what to fix, and a stale tracking ref that conflicts
    with the destination (at a parent path or beneath it) is cleared and the fetch
    retried, or named when clearing it would lose commits. The name is checked as
    written, before anything reads it: `@{-1}` or `main~1` is a revision, not a branch,
    and `refs/heads/main~1` resolves to a commit as if a branch of that name existed.
    A local branch strictly behind the remote is fast-forwarded before the agent
    starts; one with commits the remote lacks is never reset.
    """
    if not _is_branch_name(repo, branch):
        raise ResumeFailed(_INVALID_BRANCH.format(branch=branch))
    remote = remote_for(repo)
    if branch_exists(repo, branch):
        return _fast_forward_from_remote(repo, branch, remote) if remote else None
    if not remote:
        raise ResumeFailed(
            f"{branch} is gone locally and not on the remote; not resuming"
        )
    proc = _fetch_branch(repo, remote, branch)
    if proc.returncode == 0 and _tracking_ref_appeared(repo, remote, branch):
        # The full tracking ref: a tag named `<remote>/<branch>` makes the short start
        # point an ambiguous object name and git refuses to create the branch.
        _git(repo, "branch", branch, f"refs/remotes/{remote}/{branch}")
        return None
    raise _fetch_refused(branch, remote, proc) or ResumeFailed(
        f"{branch} is gone locally and not on the remote; not resuming"
    )


def path_matches(path: str, patterns: tuple[str, ...] | list[str]) -> bool:
    """True when `path` matches a shared or generated pattern.

    The same rule as `app.services.rules.matches_shared`: exact, a `/` or `/**` prefix,
    or a glob. `**/name` matches `name` at the repo root. The fleet cannot import the
    backend, so the two functions are kept in step by the tests on each side.
    """
    import fnmatch
    path = (path or "").strip().replace("\\", "/")
    if not path:
        return False
    for raw in patterns or ():
        pat = (raw or "").strip().replace("\\", "/")
        if not pat:
            continue
        if path == pat or (pat.endswith("/") and path.startswith(pat)):
            return True
        if pat.endswith("/**"):
            prefix = pat[:-3].rstrip("/")
            if prefix and (path == prefix or path.startswith(prefix + "/")):
                return True
            continue
        if pat.startswith("**/"):
            rest = pat[3:]
            if rest and (path == rest or path.endswith("/" + rest)
                         or fnmatch.fnmatchcase(path, rest)):
                return True
        if any(c in pat for c in "*?[") and fnmatch.fnmatchcase(path, pat):
            return True
    return False


def _run_generator(cwd: Path, generator: str) -> str:
    """Run the project's generator in `cwd`. "" on success, otherwise the reason."""
    import shlex
    try:
        argv = shlex.split(generator or "")
    except ValueError as exc:
        return f"generator command could not be read ({exc})"
    if not argv:
        return "no generator command"
    proc = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True)
    if proc.returncode != 0:
        lines = [ln.strip() for ln in ((proc.stderr or "") + "\n" + (proc.stdout or "")).splitlines()
                 if ln.strip()]
        return lines[-1][:200] if lines else f"exit {proc.returncode}"
    return ""


def _markers_left(cwd: Path, paths: list[str]) -> str:
    """A generated path that still contains conflict markers, or ""."""
    for rel in paths:
        file = cwd / rel
        if not file.is_file():
            return rel
        text = file.read_text(errors="replace")
        if text.startswith("<<<<<<<") or "\n<<<<<<<" in text:
            return rel
    return ""


def _complete_generated(cwd: Path, paths: list[str], generator: str) -> str:
    """Rewrite `paths` with the generator and stage them onto an in-progress merge or rebase.

    "" when they are staged and carry no conflict markers. The caller commits or continues.
    """
    reason = _run_generator(cwd, generator)
    if reason:
        return reason
    added = subprocess.run(["git", "add", "--", *paths], cwd=str(cwd),
                           capture_output=True, text=True)
    if added.returncode != 0:
        return ((added.stderr or added.stdout or "git add failed").strip())[:200]
    unmerged = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=U"],
        cwd=str(cwd), capture_output=True, text=True)
    left = [ln.strip() for ln in (unmerged.stdout or "").splitlines() if ln.strip()]
    if left:
        return "generator did not rewrite " + ", ".join(left[:5])
    marked = _markers_left(cwd, paths)
    if marked:
        return f"generator left conflict markers in {marked}"
    return ""


def resume_bounced(repo: Path, path: Path, branch: str, base: str = "", *,
                   generator: str = "", generated: tuple[str, ...] | list[str] = ()) -> Worktree:
    """Checkout the item's bounced branch and merge `base` into it (GRPH-1031).

    A bounce of a pushed PR is not a salvage: the head is on the remote, the item is
    `next`, and `create` would cut a sibling from main — which is how reviewed work
    was rebuilt and regressed. Never force, never auto-suffix, never rebase.

    A merge that would conflict is not left half done: the worktree stays at the bounced
    head and `behind_conflicts` names the files, which the child's brief repeats. The
    history is this item's own work, so the child merges and resolves. Falling back to a
    fresh cut from `base` is the defect this exists to close.
    """
    repo = Path(repo)
    path = Path(path)
    branch = (branch or "").strip()
    if not branch:
        raise ResumeFailed("no bounced branch to resume")
    if path.exists():
        raise ResumeFailed(f"{path} already exists; not resuming {branch}")
    empty = unread_and_empty(repo, branch, base, _ensure_local_branch(repo, branch))
    if empty is not None:
        # GRPH-3339. Checking out a local branch still at the base, with the bounced
        # work on a remote that did not answer, starts the child without it.
        raise empty
    try:
        _git(repo, "worktree", "add", "-q", str(path), branch)
    except GitError as exc:
        raise ResumeFailed(f"{branch}: worktree add failed ({exc})") from exc
    merge_from = (base or "HEAD").strip()
    try:
        base_sha = _git(repo, "rev-parse", merge_from).strip()
    except GitError as exc:
        raise ResumeFailed(f"{branch}: could not resolve base {merge_from} ({exc})") from exc
    # GRPH-1440. A resumed branch carries the AGENTS.md, skills and docs of the day it was
    # cut. Merge the base in before the child starts. Where the merge would conflict, do not
    # attempt it: the child starts on the branch as it stands and is told which files clash.
    head = _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}",
                check=False).strip()
    # The branch by its full name (GRPH-3339): the short one reads a same-named tag, and
    # the conflict check would be run against the tag's commit instead of the head the
    # worktree is on.
    conflicts = conflicted_paths(repo, base_sha, f"refs/heads/{branch}")
    # GRPH-2610: a conflict that is only generated files is regenerated, not left for a
    # hand merge. Any other file keeps today's path — the child is told which files clash.
    # No generator means no regeneration: an empty command must not look like a clean merge.
    generated_only = bool(generator) and bool(conflicts) and all(
        path_matches(p, generated) for p in conflicts)
    if conflicts and not generated_only:
        return Worktree(path=path, branch=branch, repo=repo, base=base_sha,
                        behind_ref=merge_from, behind_conflicts=conflicts,
                        resumed_head=head)
    # Anything but a clean merge is git failing to answer, and still must not fall through
    # to a sibling cut from the base.
    proc = subprocess.run(
        ["git", *NO_RERERE, "merge", "--no-edit", base_sha],
        cwd=str(path), capture_output=True, text=True,
    )
    if proc.returncode != 0:
        if generated_only:
            reason = _complete_generated(path, list(conflicts or []), generator)
            if not reason:
                committed = subprocess.run(
                    ["git", "commit", "--no-edit"], cwd=str(path),
                    capture_output=True, text=True, env=_identity_env(path))
                if committed.returncode == 0:
                    return Worktree(path=path, branch=branch, repo=repo, base=base_sha,
                                    merged_ref=merge_from, merged_ref_sha=base_sha,
                                    resumed_head=head)
                reason = ((committed.stderr or committed.stdout or "commit failed").strip())[:200]
            subprocess.run(["git", "merge", "--abort"], cwd=str(path),
                           capture_output=True, text=True)
            raise ResumeFailed(f"regeneration failed: {reason}")
        # GRPH-2904. `conflicts` is None when merge-tree could not be asked (a git older
        # than 2.38), so the merge itself is what finds the conflict. Read the files before
        # the abort: the child is told them, the same as when merge-tree named them.
        clashed = sorted({ln.strip() for ln in _git(
            path, "diff", "--name-only", "--diff-filter=U", check=False).splitlines()
            if ln.strip()})
        aborted = subprocess.run(["git", "merge", "--abort"], cwd=str(path),
                                 capture_output=True, text=True)
        if clashed and aborted.returncode == 0:
            return Worktree(path=path, branch=branch, repo=repo, base=base_sha,
                            behind_ref=merge_from, behind_conflicts=clashed,
                            resumed_head=head)
        raise ResumeFailed(
            f"{branch}: merge of {merge_from} failed ({proc.stderr.strip() or proc.returncode})"
        )
    return Worktree(path=path, branch=branch, repo=repo, base=base_sha,
                    merged_ref=merge_from, merged_ref_sha=base_sha, resumed_head=head)


#: How many `<wave>-<slot>-bounce-<n>` directories one slot may occupy before
#: resume says there is nowhere left (GRPH-3283). The same cap as the slot search.
_BOUNCE_DIR_LIMIT = 1000


def resume_bounced_apart(
    repo: Path, workspace: Path, wave: str, slot: str, branch: str, base: str = "", *,
    generator: str = "", generated: tuple[str, ...] | list[str] = (),
) -> Worktree:
    """Check `branch` out beside any bounce directory this slot already has (GRPH-3283).

    The directory the drain asks for is `<wave>-<slot>-bounce`. Two branches
    whose last segment is that same slot — two clones, both slot 1 — asked for
    one directory, and `resume_bounced` refused the second while the first was
    still being built. The next free `<wave>-<slot>-bounce-<n>` is used instead.

    An existing directory is not removed, moved, or written into, including one
    with uncommitted changes. `resume_bounced` still refuses a path that exists,
    so a directory that appears between the check and the add is skipped rather
    than reused. A failure that is not that refusal is the branch's own problem
    and is not retried on another path. The branch name is not suffixed.
    """
    workspace = Path(workspace)
    wave = (wave or "").strip()
    slot = (slot or "").strip()
    last = ""
    for n in range(1, _BOUNCE_DIR_LIMIT + 1):
        name = f"{wave}-{slot}-bounce" if n == 1 else f"{wave}-{slot}-bounce-{n}"
        path = workspace / name
        if path.exists():
            last = str(path)
            continue
        try:
            return resume_bounced(
                repo, path, branch, base, generator=generator, generated=generated,
            )
        except ResumeFailed as exc:
            if path.exists() and "already exists" in str(exc):
                last = str(path)
                continue
            raise
    raise ResumeFailed(
        f"no free bounce directory for {wave}-{slot}"
        + (f"; {last} exists" if last else "")
        + f"; not resuming {branch}"
    )


def choose_resume(
    found: list[Orphan],
    items: dict[str, dict],
    *,
    lease_seconds: int = 1800,
    now: int | None = None,
) -> list[Orphan]:
    """Newest salvage orphan per open unclaimed item (P30 D9).

    `items` is id -> {status, claimed_by[, claimed_at]}. Missing, done, review, or
    blocked: leave the branch listed, do not reuse. `in_progress` with a LIVE holder
    also skips — but a stale lease (claimed_at older than `lease_seconds`) or no holder
    at all is eligible, because the row is claimable on the server by the same clock
    (GRPH-850). `blocked` at death does not burn the branch — once the item is
    next/backlog and unclaimed, it is eligible.
    """
    import time as _time
    now = now if now is not None else int(_time.time())
    cutoff = now - lease_seconds
    eligible: dict[str, list[Orphan]] = {}
    for orphan in found:
        if not orphan.salvaged or not orphan.item_keys:
            continue
        for key in orphan.item_keys:
            row = items.get(key)
            if not row:
                continue
            status = str(row.get("status") or "")
            if status in ("done", "review", "blocked"):
                continue
            claimed_by = row.get("claimed_by") or ""
            if status == "in_progress":
                # Eligible only when the holder's lease has expired or no holder exists.
                # A live holder means another agent is actively working; resuming under
                # them would produce two workers on one branch.
                if claimed_by:
                    claimed_at = row.get("claimed_at")
                    if claimed_at is None:
                        continue
                    try:
                        if int(claimed_at) > cutoff:
                            continue
                    except (TypeError, ValueError):
                        continue
            elif status in ("next", "backlog"):
                if claimed_by:
                    continue
            else:
                continue
            eligible.setdefault(key, []).append(orphan)
    picked: list[Orphan] = []
    seen: set[str] = set()
    for key, group in eligible.items():
        newest = max(group, key=lambda o: o.committed_at)
        if newest.branch in seen:
            continue
        seen.add(newest.branch)
        picked.append(newest)
    return picked


def take_resume(resumes: list[Orphan], item_id: str | None) -> Orphan | None:
    """The salvage this spawn may start on, removed from `resumes`.

    A seat bound to an item takes the salvage whose subject names that item and nothing
    else. The next orphan in the list is a nearest match, and that is how one child's
    work was resumed under a different item (GRPH-1053). A subject that names several
    items is not taken for any of them: one commit attributed to each of its keys is
    the same defect.

    An unbound seat still takes the next eligible salvage. `up` does not know the item
    until the child claims it (P30 D9); refusing every resume there would cut from HEAD
    and rebuild the work the salvage exists to keep.
    """
    wanted = (item_id or "").strip()
    if wanted:
        for orphan in resumes:
            if orphan.item_keys == (wanted,):
                resumes.remove(orphan)
                return orphan
        return None
    if not resumes:
        return None
    return resumes.pop(0)


def default_ref(repo: Path | str, remote: str) -> str:
    """The remote's default branch as a ref (`origin/main`), or "" when it cannot be told.

    Read from the remote HEAD symref the clone already recorded, never guessed from a list
    of likely names: a repository whose trunk is `develop` or `master` is not unusual, and a
    guess that happened to match would make the check silently measure nothing everywhere it
    did not.
    """
    if not remote:
        return ""
    out = _git(repo, "symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD",
               check=False).strip()
    return out if out.startswith(f"{remote}/") else ""


def refresh_ref(repo: Path | str, remote: str, ref: str) -> bool:
    """Fetch just the default branch, so "behind" is measured against something current.

    **Without this the check is the defect it exists to catch.** A remote-tracking ref is
    only as fresh as the last fetch, and a supervisor that never fetches would measure every
    branch as zero commits behind — absence reading as clean, on a check built to stop
    exactly that.

    One ref, once per wave, best effort. Returns whether it succeeded, because "we could not
    ask" and "nothing has moved" are different facts and the caller reports them differently.
    """
    if not remote or not ref.startswith(f"{remote}/"):
        return False
    branch = ref.split("/", 1)[1]
    # Explicit destination: a single-branch clone's refspec covers only the default
    # branch, and `ref` may be a non-default base (GRPH-3329).
    proc = _bounded_git(
        ["git", "fetch", "--quiet", remote,
         f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"], repo)
    return proc.returncode == 0


class BaseBranchNotFound(GitError):
    """The `--base` branch does not exist on the remote. Refuse at startup."""


def resolve_base(repo: Path | str, remote: str, branch: str) -> str:
    """Resolve a branch name to `origin/<branch>`, fetching it and verifying it exists.

    GRPH-847. A `--base` that does not exist on the remote refuses at startup, naming the
    branch; it does not fall back to the default ref. A silent fallback would cut children
    from the wrong base and the dependency check would measure against the wrong ref —
    the exact absence-reads-as-clean failure the whole chain exists to prevent.
    """
    if not remote:
        raise BaseBranchNotFound(
            f"--base {branch}: repository has no remote to resolve it against"
        )
    ref = f"{remote}/{branch}"
    # Explicit destination: a single-branch clone's refspec covers only the default
    # branch, so a non-default `--base` fetched by bare name writes FETCH_HEAD only
    # and the tracking-ref probe below would read it as missing (GRPH-3329).
    proc = _bounded_git(
        ["git", "fetch", "--quiet", remote,
         f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"], repo)
    if proc.returncode != 0:
        raise BaseBranchNotFound(
            f"--base {branch}: could not fetch {ref} from {remote} "
            f"({proc.stderr.strip() or 'branch does not exist on the remote'})"
        )
    probe = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"refs/remotes/{ref}"],
        cwd=str(repo), capture_output=True, text=True,
    )
    if probe.returncode != 0:
        raise BaseBranchNotFound(
            f"--base {branch}: {ref} does not exist on the remote"
        )
    return ref


def behind_ref(repo: Path | str, base: str, ref: str) -> int:
    """How many commits `ref` has that `base` does not — how STALE this work is.

    Counted from the base the worktree was cut from, not from the branch tip: the question
    is what the worker did not have in front of it, and its own commits are not that.

    Zero when the ref cannot be resolved, which is the honest answer for a repository with
    no remote or an unfetched one — and the caller reports "not measured" rather than "not
    behind", because those are different facts (GRPH-786).

    The count is not a verdict on whether the branch can be proposed. A trunk that moved
    in files this branch never touches still counts, and refusing on the count alone is
    what GRPH-1087 stops. `shared_with_missed` and `merge_tree_conflicts` are that check.
    """
    if not base or not ref:
        return 0
    out = _git(repo, "rev-list", "--count", f"{base}..{ref}", check=False).strip()
    try:
        return int(out)
    except ValueError:
        return 0


def changed_paths(repo: Path | str, old: str, new: str) -> list[str] | None:
    """Paths that differ between two commits. None when git cannot answer.

    None is not an empty list. An empty list means the trees were compared and nothing
    differs; None means the comparison was not made, and a caller that treats the two
    alike will propose a branch it never looked at.
    """
    if not (old or "").strip() or not (new or "").strip():
        return None
    proc = subprocess.run(
        ["git", "diff", "--name-only", old, new],
        cwd=str(repo), capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return None
    return [line for line in proc.stdout.splitlines() if line.strip()]


def trunk_seen_at(repo: Path | str, head: str, trunk: str, when: float) -> str:
    """The commit of `trunk` that the branch at `head` held at `when`, or "" (GRPH-2448).

    `when` is unix seconds: the last turn of the session that worked on the branch. What
    that session had of the trunk is the merge base of the trunk and the branch AS IT STOOD
    THEN, not as it stands now. The drain merges the trunk into a branch before proposing
    it, after the session's last turn, so today's merge base would hide every file that
    merge brought in. The branch as it stood then is its newest first-parent commit
    committed at or before `when`: the session's own commits and merges are older than its
    last turn, and a merge the drain made afterwards is newer. First-parent, because a trunk
    commit that such a merge brought in is older than `when` and was still never in the
    session's tree.

    "" when git cannot answer. `changed_paths(repo, <this>, trunk)` is then what the trunk
    changed since: a net tree diff, so paths only and no file changed and changed back.
    """
    head, trunk = (head or "").strip(), (trunk or "").strip()
    if not head or not trunk or not when or when <= 0:
        return ""
    then = _git(repo, "rev-list", "-1", "--first-parent", f"--before={int(when)}", head,
                check=False).strip()
    if not then:
        return ""
    return _git(repo, "merge-base", then, trunk, check=False).strip()


def shared_with_missed(repo: Path | str, base: str, ref: str, branch: str) -> list[str] | None:
    """Files the missed commits (`base`..`ref`) change that `branch` also changes.

    Net tree diff, not every path a commit in the range happened to touch: a change the
    trunk made and then reverted is not a file the branch has to reconcile. None when
    either side cannot be listed — "we could not look" is not "no shared files"
    (GRPH-1087).
    """
    missed = changed_paths(repo, base, ref)
    own = changed_paths(repo, base, branch_rev(repo, branch))
    if missed is None or own is None:
        return None
    return sorted(set(missed) & set(own))


def _both_commits(repo: Path | str, *refs: str) -> bool:
    """Every ref names a commit here. merge-tree exits 1 for a ref it cannot resolve (git
    2.53: "not something we can merge"), the same status as a conflict, so an unresolvable
    ref is caught before it is asked — "could not ask" must not read as "conflicts"."""
    for ref in refs:
        if not (ref or "").strip():
            return False
        proc = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{ref.strip()}^{{commit}}"],
                              cwd=str(repo), capture_output=True, text=True)
        if proc.returncode != 0:
            return False
    return True


def merge_tree_conflicts(repo: Path | str, ref: str, branch: str) -> bool | None:
    """Does `git merge-tree --write-tree ref branch` report a conflict?

    False when git exits 0 (a clean merge). True when it exits 1 (conflicts). None on
    any other status — a missing ref, a git that cannot run the merge — because that is
    "could not be asked", and it must not read as a clean merge (GRPH-1087).

    This is the check the path intersection cannot be: a rename on one side and an edit
    of the old path on the other need not share a name in `git diff --name-only`, and
    they still conflict.
    """
    branch = branch_rev(repo, branch)
    if not _both_commits(repo, ref, branch):
        return None
    proc = subprocess.run(
        ["git", "merge-tree", "--write-tree", ref, branch],
        cwd=str(repo), capture_output=True, text=True,
    )
    if proc.returncode == 0:
        return False
    if proc.returncode == 1:
        return True
    return None


def conflicted_paths(repo: Path | str, ref: str, branch: str) -> list[str] | None:
    """The files `git merge-tree --write-tree ref branch` reports conflicted (GRPH-1236).

    Empty on a clean merge. None when merge-tree could not be asked, for the same reason
    `merge_tree_conflicts` returns None: "could not ask" is not "clean".
    """
    branch = branch_rev(repo, branch)
    if not _both_commits(repo, ref, branch):
        return None
    proc = subprocess.run(
        ["git", "merge-tree", "--write-tree", "--name-only", "--no-messages", ref, branch],
        cwd=str(repo), capture_output=True, text=True,
    )
    if proc.returncode == 0:
        return []
    if proc.returncode != 1:
        return None
    # The first line is the tree; the conflicted names follow it, one per line.
    return sorted({line.strip() for line in proc.stdout.splitlines()[1:] if line.strip()})


@dataclass
class GroupReplay:
    """A group of heads replayed onto a pinned base in isolation (GRPH-2957).

    Nothing here moves a ref. The intermediate merges are commit OBJECTS with no branch, tag
    or reflog naming them, so no original branch, trunk or check can see them, and `git gc`
    drops them. `base` and `heads` are the resolved commits, in replay order; `tree` is the
    resulting tree and `commit` the dangling commit over it. `conflicted` is None when git
    could not be asked — that is not a clean merge.
    """

    base: str = ""
    heads: tuple[str, ...] = ()
    tree: str = ""
    commit: str = ""
    conflicted: bool | None = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.conflicted is False and bool(self.tree) and bool(self.commit)


def _resolve_commit(repo: Path | str, ref: str) -> str:
    if not (ref or "").strip():
        return ""
    return _git(repo, "rev-parse", "--verify", "--quiet", f"{ref.strip()}^{{commit}}",
                check=False).strip()


def replay_group(repo: Path | str, base: str, heads: list[str] | tuple[str, ...]) -> GroupReplay:
    """Merge each of `heads`, in order, onto `base` without writing a ref (GRPH-2957).

    Each step asks `merge_tree_conflicts` first, so a conflict, or a git that cannot answer,
    stops the replay with the order so far recorded. A clean step writes its tree with
    `merge-tree --write-tree` and a parentage-only commit object (`commit-tree`), so the next
    head merges against what the earlier ones built — the order is part of the result.
    """
    pinned = _resolve_commit(repo, base)
    resolved = tuple(_resolve_commit(repo, h) for h in heads)
    out = GroupReplay(base=pinned, heads=resolved)
    if not pinned:
        out.reason = f"base {base!r} does not resolve"
        return out
    missing = [h for h, sha in zip(heads, resolved) if not sha]
    if missing:
        out.reason = f"head {missing[0]!r} does not resolve"
        return out
    current, tree = pinned, _git(repo, "rev-parse", f"{pinned}^{{tree}}").strip()
    env = _identity_env(repo)
    for sha in resolved:
        conflict = merge_tree_conflicts(repo, current, sha)
        if conflict is not False:
            out.conflicted = conflict
            out.reason = (f"{sha[:12]} conflicts with the replay so far" if conflict
                          else f"merge-tree could not be asked for {sha[:12]}")
            return out
        proc = subprocess.run(["git", "merge-tree", "--write-tree", current, sha],
                              cwd=str(repo), capture_output=True, text=True)
        tree = proc.stdout.splitlines()[0].strip() if proc.returncode == 0 and proc.stdout else ""
        made = subprocess.run(
            ["git", "commit-tree", tree, "-p", current, "-p", sha,
             "-m", "gbfleet shadow replay (no ref)"],
            cwd=str(repo), capture_output=True, text=True, env=env,
        ) if tree else None
        if made is None or made.returncode != 0 or not made.stdout.strip():
            out.reason = f"the replay could not write {sha[:12]}'s merge"
            return out
        current = made.stdout.strip()
    out.conflicted, out.tree, out.commit = False, tree, current
    return out


def group_merges_cleanly(repo: Path | str, base: str,
                         heads: list[str] | tuple[str, ...]) -> bool | None:
    """Whether `heads` replay onto `base` with no conflict (GRPH-3612): True clean, False a
    conflict, None when git could not be asked. Writes no ref."""
    out = replay_group(repo, base, heads)
    if out.conflicted is True:
        return False
    return True if out.ok else None


def verify_in_checkout(repo: Path | str, commit: str, argv: list[str], *,
                       timeout: float = 1800.0) -> bool | None:
    """Run `argv` in a throwaway DETACHED checkout of `commit` (GRPH-2957).

    True on exit 0, False on any other exit, None when the checkout could not be made or the
    run timed out — "could not verify" is not a failure of the code. The checkout has no
    branch and is removed afterwards, whatever happened.
    """
    import shutil
    import tempfile

    if not (commit or "").strip() or not argv:
        return None
    where = Path(tempfile.mkdtemp(prefix="gbfleet-shadow-"))
    tree = where / "tree"
    try:
        made = subprocess.run(["git", "worktree", "add", "--detach", str(tree), commit],
                              cwd=str(repo), capture_output=True, text=True)
        if made.returncode != 0:
            return None
        try:
            ran = subprocess.run(argv, cwd=str(tree), capture_output=True, text=True,
                                 timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return ran.returncode == 0
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", str(tree)],
                       cwd=str(repo), capture_output=True, text=True)
        shutil.rmtree(where, ignore_errors=True)


@dataclass
class Merged:
    """`ref` merged into a branch (GRPH-1236). `sha` is the new head, `ref_sha` is what merged."""

    branch: str
    ref: str
    sha: str = ""
    ref_sha: str = ""
    reason: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.sha)


def _checkout_of(repo: Path | str, branch: str) -> Path | None:
    """The worktree that has `branch` checked out, or None."""
    out = _git(repo, "worktree", "list", "--porcelain", check=False)
    path: Path | None = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = Path(worktree_key(line[len("worktree "):]))
        elif line.strip() == f"branch refs/heads/{branch}":
            return path
    return None


def _identity_env(cwd: Path | str) -> dict[str, str]:
    """Committer env for a repo with no identity of its own. A real one always wins."""
    env = dict(os.environ)
    if not _git(cwd, "config", "user.email", check=False).strip():
        env.setdefault("GIT_AUTHOR_NAME", "gbfleet")
        env.setdefault("GIT_AUTHOR_EMAIL", "gbfleet@localhost")
        env.setdefault("GIT_COMMITTER_NAME", "gbfleet")
        env.setdefault("GIT_COMMITTER_EMAIL", "gbfleet@localhost")
    return env


def merge_ref_into(repo: Path | str, branch: str, ref: str, *,
                   generator: str = "",
                   generated: tuple[str, ...] | list[str] = ()) -> Merged:
    """Merge `ref` into `branch` with a real merge commit (GRPH-1236). Never a rebase.

    The branch's own commits keep their shas, so nothing already pushed is rewritten and
    the push that follows is a fast-forward. Where the branch is checked out, this is
    `git merge --no-ff --no-edit <ref>` in that worktree, so its files follow the ref.
    A merge that fails is aborted and reported, and the branch is left where it was.

    Where nothing has the branch checked out, the same commit is built from
    `git merge-tree --write-tree` and `git commit-tree` with both parents. The ref only
    moves if it still points at the head the merge was built on.
    """
    head = _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}",
                check=False).strip()
    ref_sha = _git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}",
                   check=False).strip()
    if not head or not ref_sha:
        return Merged(branch=branch, ref=ref, reason=f"could not resolve {branch} or {ref}")
    message = f"Merge {ref} into {branch} before proposing (gbfleet)"
    tree = _checkout_of(repo, branch)
    if tree is not None and tree.exists():
        env = _identity_env(tree)
        proc = subprocess.run(
            ["git", "merge", "--no-ff", "--no-edit", "-m", message, ref_sha],
            cwd=str(tree), capture_output=True, text=True, env=env,
        )
        if proc.returncode != 0:
            conflicts = conflicted_paths(repo, ref_sha, branch) or []
            generated_only = bool(generator) and bool(conflicts) and all(
                path_matches(p, generated) for p in conflicts)
            if generated_only:
                reason = _complete_generated(tree, list(conflicts), generator)
                if not reason:
                    committed = subprocess.run(
                        ["git", "commit", "--no-edit"], cwd=str(tree),
                        capture_output=True, text=True, env=env)
                    if committed.returncode == 0:
                        sha = _git(tree, "rev-parse", "HEAD").strip()
                        return Merged(branch=branch, ref=ref, sha=sha, ref_sha=ref_sha)
                    reason = ((committed.stderr or committed.stdout or "commit failed").strip())[:200]
                subprocess.run(["git", "merge", "--abort"], cwd=str(tree),
                               capture_output=True, text=True)
                return Merged(branch=branch, ref=ref, ref_sha=ref_sha,
                              reason=f"regeneration failed: {reason}")
            subprocess.run(["git", "merge", "--abort"], cwd=str(tree),
                           capture_output=True, text=True)
            why = (proc.stderr.strip() or proc.stdout.strip())[:200]
            return Merged(branch=branch, ref=ref, ref_sha=ref_sha,
                          reason=f"git merge {ref} failed: {why}")
        sha = _git(tree, "rev-parse", "HEAD").strip()
        return Merged(branch=branch, ref=ref, sha=sha, ref_sha=ref_sha)
    written = subprocess.run(["git", "merge-tree", "--write-tree", ref_sha, head],
                             cwd=str(repo), capture_output=True, text=True)
    if written.returncode != 0:
        return Merged(branch=branch, ref=ref, ref_sha=ref_sha,
                      reason=f"merge-tree did not merge {ref} cleanly")
    oid = written.stdout.splitlines()[0].strip()
    made = subprocess.run(
        ["git", "commit-tree", oid, "-p", head, "-p", ref_sha, "-m", message],
        cwd=str(repo), capture_output=True, text=True, env=_identity_env(repo),
    )
    if made.returncode != 0:
        return Merged(branch=branch, ref=ref, ref_sha=ref_sha,
                      reason=f"commit-tree failed: {made.stderr.strip()[:200]}")
    sha = made.stdout.strip()
    try:
        _git(repo, "update-ref", f"refs/heads/{branch}", sha, head)
    except GitError as exc:
        return Merged(branch=branch, ref=ref, ref_sha=ref_sha, reason=str(exc)[:200])
    return Merged(branch=branch, ref=ref, sha=sha, ref_sha=ref_sha)


def _rebasing(cwd: Path) -> bool:
    """True while `git rebase` is in progress in `cwd`."""
    for name in ("rebase-merge", "rebase-apply"):
        proc = subprocess.run(
            ["git", "rev-parse", "--git-path", name],
            cwd=str(cwd), capture_output=True, text=True,
        )
        raw = (proc.stdout or "").strip()
        if proc.returncode != 0 or not raw:
            continue
        path = Path(raw)
        if not path.is_absolute():
            path = Path(cwd) / path
        if path.is_dir():
            return True
    return False


#: `git rerere` off for a replay or a merge. With `rerere.autoupdate` on, git stages a
#: resolution recorded in this repository and still stops, so the conflict is left with no
#: unmerged file and reads as a rebase that failed (GRPH-3217, GRPH-3222). Passed with `-c`:
#: the operator's git config is not written.
NO_RERERE = ("-c", "rerere.enabled=false")


def rebase_regenerating(repo: Path | str, branch: str, onto: str, *,
                        generator: str = "",
                        generated: tuple[str, ...] | list[str] = ()) -> tuple[str, str]:
    """Replay `branch` onto `onto`, regenerating conflicts that are only generated files.

    Returns `(new_sha, "")` when the rebase finished, and `("", reason)` when it did not.
    A failure aborts, so the branch stays at its old tip. An empty generator does not start
    a rebase. A conflict in any file that is not generated aborts the same way and is not
    rewritten: a real conflict is still resolved by hand (GRPH-1389).
    """
    import shutil
    import tempfile

    repo = Path(repo)
    generator = (generator or "").strip()
    if not generator:
        return "", "no generator command"
    old = _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}",
               check=False).strip()
    onto_sha = _git(repo, "rev-parse", "--verify", "-q", f"{onto}^{{commit}}",
                    check=False).strip()
    if not old or not onto_sha:
        return "", f"could not resolve {branch} or {onto}"
    held = _checkout_of(repo, branch)
    owned = False
    tree = held if held is not None and held.exists() else None
    if tree is None:
        tmp = Path(tempfile.mkdtemp(prefix="gbfleet-rebase-"))
        try:
            _git(repo, "worktree", "add", "-q", str(tmp), branch)
        except GitError as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            return "", f"could not check out {branch} ({exc})"
        tree = tmp
        owned = True
    else:
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=str(tree),
                               capture_output=True, text=True)
        if (dirty.stdout or "").strip():
            return "", f"{branch} is checked out with uncommitted work; not rebasing"

    def tip() -> str:
        return _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}",
                    check=False).strip()

    def abort() -> None:
        subprocess.run(["git", "rebase", "--abort"], cwd=str(tree),
                       capture_output=True, text=True)

    env = _identity_env(tree)
    env["GIT_EDITOR"] = "true"
    env["GIT_SEQUENCE_EDITOR"] = "true"

    def run(args: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *NO_RERERE, *args], cwd=str(tree), capture_output=True,
                              text=True, env=env)

    try:
        proc = run(["rebase", onto_sha])
        guard = 0
        while proc.returncode != 0 and guard < 40:
            guard += 1
            if not _rebasing(tree):
                why = (proc.stderr or proc.stdout or "rebase failed").strip()[:200]
                if tip() != old:
                    abort()
                return "", why or "rebase failed"
            unmerged = run(["diff", "--name-only", "--diff-filter=U"])
            conflicts = [ln.strip() for ln in (unmerged.stdout or "").splitlines() if ln.strip()]
            if not conflicts or not all(path_matches(p, generated) for p in conflicts):
                abort()
                shown = ", ".join(conflicts[:5]) or "files git did not name"
                return "", f"rebase conflicts in {shown}"
            reason = _complete_generated(tree, conflicts, generator)
            if reason:
                abort()
                return "", f"regeneration failed: {reason}"
            proc = run(["-c", "core.editor=true", "rebase", "--continue"])
            # A conflict in the next commit is not an empty one. Git names
            # `rebase --skip` in that hint too, and skipping it would drop the
            # commit and report a clean rebase (GRPH-2610).
            if proc.returncode != 0 and _rebasing(tree):
                still = run(["diff", "--name-only", "--diff-filter=U"])
                if any(ln.strip() for ln in (still.stdout or "").splitlines()):
                    continue
                text = ((proc.stderr or "") + "\n" + (proc.stdout or "")).lower()
                if ("no changes" in text or "nothing to commit" in text
                        or "would make it empty" in text or "now empty" in text):
                    proc = run(["rebase", "--skip"])
        if proc.returncode != 0:
            abort()
            why = (proc.stderr or proc.stdout or "rebase did not finish").strip()[:200]
            return "", f"regeneration failed: {why}"
        if _rebasing(tree):
            abort()
            return "", "regeneration failed: rebase did not finish"
        sha = tip()
        if not sha:
            return "", "rebase finished but the branch tip could not be read"
        return sha, ""
    finally:
        if _rebasing(tree):
            abort()
        if owned:
            subprocess.run(["git", "worktree", "remove", "--force", str(tree)],
                           cwd=str(repo), capture_output=True, text=True)
            shutil.rmtree(tree, ignore_errors=True)


def reaches(repo: Path | str, base: str, commit: str) -> bool | None:
    """Is `commit` already in `base`? `None` when this clone cannot tell (GRPH-798).

    THREE ANSWERS, NOT TWO, and collapsing them is the whole failure this guards. A commit
    this clone has never fetched is not an unmerged commit — it is an unknown one — and a
    check that read "I could not find it" as "it is not merged" would refuse every wave on a
    fresh clone, while one that read it as "merged" would wave through exactly the dependency
    it exists to catch.
    """
    if not base or not commit:
        return None
    proc = subprocess.run(["git", "cat-file", "-e", f"{commit}^{{commit}}"],
                          cwd=str(repo), capture_output=True, text=True)
    if proc.returncode != 0:
        return None
    proc = subprocess.run(["git", "merge-base", "--is-ancestor", commit, base],
                          cwd=str(repo), capture_output=True, text=True)
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    # Anything else is git failing to answer — a bad base ref, a corrupt object — and that is
    # not evidence either way.
    return None


def paths_unchanged(repo: Path | str, old: str, new: str,
                    paths: list[str] | tuple[str, ...] | None) -> bool:
    """True when `paths` are byte-identical at `old` and `new` (GRPH-1032).

    Empty `paths` cannot prove it. Treating "we did not look" as "nothing changed" is how a
    main-merge that also edited the item would still merge unsigned work.
    """
    clean = [p.strip() for p in (paths or []) if isinstance(p, str) and p.strip()]
    if not clean or not (old or "").strip() or not (new or "").strip():
        return False
    proc = subprocess.run(
        ["git", "diff", "--quiet", old, new, "--", *clean],
        cwd=str(repo), capture_output=True, text=True,
    )
    return proc.returncode == 0


class SlotsExhausted(BranchExists):
    """Every `gb/<wave>-N` under the cap is taken, AFTER the prune (GRPH-2234).

    A subclass, so every caller that already handles `BranchExists` still does. The
    counts are what an operator needs to tell a slot space full of live work from one
    full of leftovers the prune could not prove safe.
    """

    def __init__(self, message: str, *, local: int = 0, remote: int = 0) -> None:
        super().__init__(message)
        self.local = local
        self.remote = remote


#: What `gh` says when it holds no credential at all (GRPH-2559). Lower case; matched
#: as substrings of its stderr/stdout. A deploy key pushes over ssh and is none of these.
_GH_NO_AUTH_MARKS = (
    "gh auth login",
    "populate the gh_token environment variable",
    "not logged into any github host",
)

#: The one sentence said instead of `gh`'s own setup text (GRPH-2559). Never carries a token.
GH_NOT_LOGGED_IN = (
    "gh on this host is not logged in, so it cannot open or list a PR. A deploy key only "
    "pushes; it is not the API credential gh needs. Run `gh auth login` on this host, or "
    "set GH_TOKEN in the service environment (docs/fleet-remote.md)"
)


def gh_not_authenticated(text: str) -> bool:
    """True when `text` is `gh` refusing for want of a credential (GRPH-2559)."""
    low = (text or "").lower()
    return any(mark in low for mark in _GH_NO_AUTH_MARKS)


def gh_logged_in(repo: Path | str) -> bool | None:
    """`gh auth status` on this host: True, False (no credential), or None (unknown).

    Only the exit code and the no-credential text are read; the output, which can name a
    token, is never returned or logged. No `gh`, a timeout, or any other failure is None:
    unknown is not "not logged in".

    A confirmed login is cached for the run per host (GRPH-2635); a refusal or an
    unread probe is NOT cached, so the next check probes again — one network blip must
    not refuse PR opens for the rest of a drain, and `gh auth login` must take effect
    without a restart. A later `gh` call that fails on authentication forgets the
    cached True, and the next check probes again. A cache hit still touches the loop,
    so a quiet auth check is not a silent drain.
    """
    from . import github_budget, github_rate, github_token, observe

    observe.touch_loop()
    if github_token.gh_refusal():
        # GRPH-2874. The holder gave no token and the person's login is not its stand-in:
        # unread, not "not logged in" — `gh auth login` is not the remedy.
        return None
    # GRPH-2633. While any budget is held the probe is not asked. Unread is not "not logged
    # in": the credential is fine; the allowance is what waits. GRPH-3143: a login this run
    # already confirmed is still that login, so the uncovered-head opener may try the
    # budget that is not spent.
    if github_rate.gate(repo) is not None:
        if (github_budget.has_auth()
                and github_budget.cached_auth(github_budget.host_of(repo)) is True):
            return True
        return None
    host = github_budget.host_of(repo)
    if github_budget.cached_auth(host) is True:
        return True
    try:
        done = subprocess.run(["gh", "auth", "status"], cwd=str(repo), capture_output=True,
                              text=True, timeout=30, env=github_token.env())
    except (OSError, subprocess.SubprocessError):
        github_budget.note_call(("auth", "status"))
        return None
    github_rate.note(done, repo=repo)
    if done.returncode == 0:
        result: bool | None = True
    elif gh_not_authenticated(f"{done.stderr or ''}\n{done.stdout or ''}"):
        result = False
    else:
        result = None
    github_budget.store_auth(host, result)
    github_budget.note_call(("auth", "status"))
    return result


def gh_hold(repo: Path | str, *, limit: str | None = None) -> str:
    """The rate limit this host's `gh` waits on, with its reset, or "" (GRPH-3143).

    Empty when no budget is held, and when a wait is not what stops `gh` here: it is not
    installed, or the GitHub holder gave no token. `limit` names one budget ("rest" or
    "graphql"); None is either.
    """
    from . import github_rate, github_token, propose

    held = github_rate.gate(repo, limit=limit)
    if held is None or not propose.find() or github_token.gh_refusal():
        return ""
    line = (held.stderr or "").splitlines()[0].removeprefix("rest create failed: ")
    return f"GitHub {line}"


#: How long a capability probe may block the until loop. A real push or a `gh`
#: listing can wait on the network; this one must not (GRPH-2598).
PROBE_TIMEOUT = 5.0

#: A dry-run push that says one of these was refused the credential, not the ref.
_PUSH_AUTH_FAIL = (
    "permission denied",
    "authentication failed",
    "could not read from remote",
    "terminal prompts disabled",
    "support for password authentication was removed",
    "invalid username or token",
    "authentication required",
    "the requested url returned error: 403",
    "the requested url returned error: 401",
)

#: A dry-run that reached the remote and was refused by policy. The credential worked.
_PUSH_POLICY = (
    "protected branch",
    "hook declined",
    "pre-receive hook declined",
)


def gh_can_read_prs(repo: Path | str, *, timeout: float = PROBE_TIMEOUT) -> bool | None:
    """True only when `gh` is logged in and can list this repo's PRs.

    False when it has no credential, the checkout has no remote to ask, or the
    repo's PRs are refused (403/404). None when `gh` could not be asked: unread
    is not a capability (GRPH-2598).
    """
    from . import github_rate, github_token, observe

    observe.touch_loop()
    # GRPH-2633. The probe is a GitHub call too: while its budget is spent it is not asked
    # again before the reset, and the answer is unread, not a lost credential — the same
    # reading a real rate-limited listing gives. GRPH-2828: it lists over REST, so a spent
    # GraphQL allowance (shared by every drain on the account) no longer costs this host
    # its `gh` declaration and with it the merger lease.
    if github_rate.gate(repo, limit="rest") is not None:
        return None
    try:
        if not remote_for(repo):
            return False
    except (OSError, subprocess.SubprocessError):
        return None
    if github_token.gh_refusal():
        # GRPH-2874. No token from the holder: this host cannot read PRs as it, and does
        # not read them as the person.
        return False
    from . import github_budget, github_etags
    # GRPH-3409. An unchanged answer is a 304, which GitHub does not charge. The stored
    # ETag is kept per login and repo; with no known login nothing is stored or sent.
    endpoint = "repos/{owner}/{repo}/pulls?per_page=1"
    stored = github_etags.load(repo, "probe:pulls") if github_etags.identity() else None
    etag = stored.get("etag") if isinstance(stored, dict) else None
    extra = ["-H", f"If-None-Match: {etag}"] if github_etags.usable_etag(etag) else []
    try:
        done = subprocess.run(
            ["gh", "api", "--include", *extra, endpoint],
            cwd=str(repo), capture_output=True, text=True, timeout=timeout,
            env=github_token.env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    github_rate.note(done, repo=repo)
    github_budget.note_call(("api", endpoint))
    github_budget.note_result(done)
    status, headers, body, bare = github_budget._split_http(done.stdout or "")
    if github_budget._not_modified(status, done):
        return True
    if done.returncode == 0:
        new_etag = headers.get("etag", "")
        if github_etags.usable_etag(new_etag) and github_etags.identity():
            github_etags.save(repo, "probe:pulls", {"etag": new_etag})
        return True
    # `--include` puts the status line and headers on stdout. Match only stderr and
    # the body: a header such as `X-Ratelimit-Remaining: 4403` contains "403", and
    # reading that as a refusal dropped a working `gh` on a transient 5xx (GRPH-3409).
    said = body if not bare else (done.stdout or "")
    text = f"{done.stderr or ''}\n{said}"
    if gh_not_authenticated(text):
        return False
    low = text.lower()
    if "rate limit" in low:
        # GRPH-3143. GitHub answers a spent allowance with a 403. That is not the 403 of a
        # repo this login may not read, and reading it as one dropped a working `gh`.
        return None
    if status in (403, 404):
        return False
    if status:
        # 401 stays unread, as it was before `--include`. Any other parsed status
        # (a 5xx, a timeout GitHub named) is a call that could not be made.
        return None
    if any(mark in low for mark in ("403", "404", "forbidden", "not found")):
        return False
    return None


def can_push(repo: Path | str, *, timeout: float = PROBE_TIMEOUT) -> bool | None:
    """True when this host can authenticate a push to the repo's remote.

    A dry-run of HEAD. Exit 0, or a policy rejection (non-fast-forward, a
    protected branch, a hook), means the credential was accepted. An auth
    failure is False. No remote, or git that could not be asked, is None:
    unread is not "can push" and is not "cannot push". Never `--force`, and
    never a push that updates a ref (GRPH-2598).
    """
    from . import observe

    observe.touch_loop()
    try:
        remote = remote_for(repo)
    except (OSError, subprocess.SubprocessError):
        return None
    if not remote:
        return None
    try:
        done = subprocess.run(
            ["git", "push", "--dry-run", remote, "HEAD"],
            cwd=str(repo), capture_output=True, text=True, timeout=timeout,
            env=git_env(repo),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode == 0:
        return True
    text = f"{done.stderr or ''}\n{done.stdout or ''}"
    low = text.lower()
    if any(mark in low for mark in _PUSH_AUTH_FAIL):
        return False
    if push_rejected(text) or any(mark in low for mark in _PUSH_POLICY):
        return True
    return None


#: Why a local wave branch was kept by `prune_wave_branches`. Each is a reason the
#: branch may still be the only copy of something, or still in use.
KEPT_WORKTREE = "worktree"
KEPT_OPEN_PR = "open_pr"
KEPT_UNIQUE = "unique_commits"
#: GRPH-2597. Another host's live cluster lease names this branch. A lapsed lease does not.
KEPT_LEASE = "live_lease"
#: GRPH-2679. The checkout is dirty, so the prune left it and said so.
KEPT_DIRTY = "dirty_worktree"
#: GRPH-2679. A live child has this checkout. The prune left it.
KEPT_LIVE = "live_child"


@dataclass
class Pruned:
    """What one prune of a wave's local branches did (GRPH-2234).

    `skipped` is set when nothing was considered at all, with why: no trunk to measure
    against, or a PR listing that could not be read. That is not "nothing to prune".
    """

    removed: list[str] = field(default_factory=list)
    kept: dict[str, str] = field(default_factory=dict)
    skipped: str = ""
    #: GRPH-2679. Slot branches whose checkout was removed, and dirty ones left in place.
    worktrees_removed: list[str] = field(default_factory=list)
    left_dirty: list[str] = field(default_factory=list)

    def kept_unique(self) -> int:
        return sum(1 for why in self.kept.values() if why == KEPT_UNIQUE)


def wave_branches(repo: Path | str, wave: str) -> dict[str, str]:
    """Every LOCAL slot branch of `wave`, by name, with its tip sha.

    Legacy `gb/<wave>-<n>` and host-qualified `gb/<wave>-<host>-<n>`. Not every ref
    under the prefix: `gb/line-*` would also match another wave named `line-foo`.
    """
    prefix = wave_prefix(wave)
    out = _git(
        repo, "for-each-ref", "--format=%(refname:short) %(objectname)",
        f"refs/heads/{prefix}*", check=False,
    )
    found: dict[str, str] = {}
    for line in out.splitlines():
        name, _, sha = line.strip().partition(" ")
        if is_wave_slot(name, wave) and sha:
            found[name] = sha
    return found


def live_lease_branches(leases) -> set[str]:
    """Branch names on live drain leases (GRPH-2597).

    A row that is not live, or that names no branch, protects nothing. The row's scope
    and host are not consulted: the record's whole lease list is the set, so a host
    serving one scope still keeps a branch leased for another scope of the same record.
    """
    names: set[str] = set()
    for row in leases or []:
        if not isinstance(row, dict) or not row.get("live"):
            continue
        name = str(row.get("branch") or "").strip()
        if name:
            names.add(name)
    return names


def checkout_paths(repo: Path | str) -> dict[str, Path]:
    """Local branch name to the checkout that has it, from `git worktree list`."""
    found: dict[str, Path] = {}
    current: Path | None = None
    for line in _git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            current = Path(line.split(" ", 1)[1])
        elif current is not None and line.startswith("branch refs/heads/"):
            found[line.split("refs/heads/", 1)[1].strip()] = current
    return found


@dataclass
class WorktreesReleased:
    """Checkouts `release_finished_worktrees` removed, and the ones it left on purpose."""

    removed: list[str] = field(default_factory=list)
    dirty: list[str] = field(default_factory=list)
    held: list[str] = field(default_factory=list)


#: The seat instruction's binding sentences, and nothing else in that file. The
#: standing orders mention other ids (a PRD number, an example). Those are not
#: this checkout's work. The enrolment code sits in the same file and is not an item.
_BOUND_ITEM = re.compile(
    r"This seat is BOUND to ([A-Z][A-Z0-9]{0,9}-\d+)\b"
)
_BATCH_ORDER = re.compile(
    r"to build in this order: ([^.]+)\."
)


def instruction_items(path: Path) -> set[str]:
    """Item ids the checkout's seat instruction names. Empty when it names none.

    The file is the seat record a finished child leaves behind after the server
    has deleted the drain lease (GRPH-2679). Only the binding sentences count.
    A missing or unreadable file is "no item named", which is not "finished".
    """
    try:
        text = (Path(path) / ".gbfleet-instruction").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return set()
    found = {match.group(1) for match in _BOUND_ITEM.finditer(text)}
    order = _BATCH_ORDER.search(text)
    if order:
        found.update(
            f"{match.group(1)}-{match.group(2)}"
            for match in _ITEM_ID.finditer(order.group(1))
        )
    return found


def release_finished_worktrees(
    repo: Path | str, wave: str, *,
    leases=None,
    done_items: "Iterable[str] | None" = None,
    live_paths: "Iterable[Path] | None" = None,
    finished_branches: "Iterable[str] | None" = None,
) -> WorktreesReleased:
    """Remove this wave's checkouts whose item is done or whose lease lapsed (GRPH-2679).

    The item is not read from the lease alone. The server deletes a host's lease
    row on the next declare once the child stops listing the item, which is the
    normal end of a build, so a finished checkout often arrives here with no row.
    `finished_branches` is the ledger's item record: every item that records that
    branch is done. The seat instruction in the checkout names its item the same
    way, with no lease and no ledger. Either one is enough. No lease, no
    instruction, and a branch no done item records: the checkout stays, and that
    silence is not "it was finished".

    A porcelain-dirty checkout is left, named in `dirty`. Seat files alone are
    that same dirt when the item is not done — a credential may still be in use.
    When the item is done they are leftover credentials and the checkout is
    removed. A checkout a live child holds is left, named in `held`. A live
    lease whose item is not done stays. The branch ref is not deleted here:
    unique commits are still the only copy until `prune_wave_branches` looks.
    """
    result = WorktreesReleased()
    done = {str(item) for item in (done_items or ()) if str(item)}
    finished_names = {
        str(name).strip() for name in (finished_branches or ()) if str(name).strip()
    }
    live: set[Path] = set()
    for raw in live_paths or ():
        try:
            live.add(Path(raw).resolve())
        except OSError:
            live.add(Path(raw))
    by_branch: dict[str, list[dict]] = {}
    for row in leases or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("branch") or "").strip()
        if name:
            by_branch.setdefault(name, []).append(row)
    try:
        main = Path(repo).resolve()
    except OSError:
        main = Path(repo)
    for branch, path in sorted(checkout_paths(repo).items()):
        if not is_wave_slot(branch, wave):
            continue
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved == main:
            continue
        if resolved in live:
            result.held.append(branch)
            continue
        try:
            changed = porcelain(path)
        except GitError:
            # Unreadable is not clean. Leaving it is the safe reading.
            result.dirty.append(branch)
            continue
        if changed:
            result.dirty.append(branch)
            continue
        rows = by_branch.get(branch) or []
        lease_items = {str(row.get("item") or "").strip() for row in rows}
        lease_items.discard("")
        local = instruction_items(path)
        # The instruction is this checkout's own claim. An item it names that
        # is not done means the checkout is still that item's, whatever the
        # branch record says.
        if local and not local <= done:
            attributed = False
        else:
            attributed = (
                bool(local & done) or bool(lease_items & done)
                or branch in finished_names
            )
        # A live lease means the lease has not lapsed. One lapsed row beside a
        # live one does not make the checkout finished. A live lease whose item
        # is not done keeps the checkout even when a branch record says done.
        lapsed = bool(rows) and all(not row.get("live") for row in rows)
        live_open = (
            bool(rows) and any(row.get("live") for row in rows)
            and not (lease_items & done)
        )
        seats = seats_present(path)
        if seats and not attributed:
            result.dirty.append(branch)
            continue
        if live_open:
            continue
        if not (lapsed or attributed):
            continue
        try:
            remove_worktree(repo, path)
        except GitError:
            result.dirty.append(branch)
            continue
        result.removed.append(branch)
    return result


def prune_wave_branches(
    repo: Path | str, wave: str, trunk: str, prs: list[dict] | None,
    leased: "Iterable[str] | None" = None,
    *,
    gh_auth=gh_logged_in,
) -> Pruned:
    """Delete local `gb/<wave>-*` branches that hold nothing found nowhere else.

    GRPH-2234. A long-lived wave (a line drain) leaves one local branch per child and
    never retires, so the slot search ran out of names under 1000. A branch is deleted
    only when ALL of these hold:

    - no worktree has it checked out;
    - no live cluster lease on the drain record names it (GRPH-2597);
    - no OPEN PR has it as its head branch;
    - its tip is an ancestor of `trunk`, or a MERGED or CLOSED PR has exactly that
      commit as its head.

    Anything else is kept with its reason. The head match is commit equality, never the
    branch name: a branch that gained commits after its PR closed is the only copy of
    those commits. Only the local ref goes; a remote branch is never touched. The delete
    is a compare-and-delete on the tip that was checked, so a branch that moved in
    between is left alone.

    `prs` is the PR listing (`state`, `headRefName`, `headRefOid`), or None when it
    could not be read. Unread is not "no open PR", so then nothing is deleted. When the
    listing is unread because `gh` holds no credential (`gh_auth` says False), the skip says
    THAT (GRPH-2559): a deploy key pushes and does not log `gh` in. Any other unread
    listing stays "could not be read".

    `leased` is branch names a live cluster lease on the drain record names
    (GRPH-2597). Those local branches are kept even when the tip is already in trunk
    and no open PR has them: another host is building on that name. A lapsed lease
    is not in the set. Only the name is compared, so a lease for a branch this wave
    does not have locally changes nothing.
    """
    result = Pruned()
    protected = {str(name).strip() for name in (leased or ()) if str(name).strip()}
    if not trunk:
        result.skipped = "no trunk ref to measure against"
        return result
    if prs is None:
        try:
            logged_in = gh_auth(repo) if gh_auth is not None else None
        except Exception:  # noqa: BLE001 — unknown is "could not be read"
            logged_in = None
        if logged_in is False:
            result.skipped = f"the PR listing was not read: {GH_NOT_LOGGED_IN}"
        else:
            result.skipped = "the PR listing could not be read"
        return result
    branches = wave_branches(repo, wave)
    if not branches:
        return result
    held = _checked_out_branches(Path(repo))
    open_names: set[str] = set()
    closed_heads: set[str] = set()
    for pr in prs:
        state = str(pr.get("state") or "").upper()
        name = str(pr.get("headRefName") or "").strip()
        head = str(pr.get("headRefOid") or "").strip().lower()
        if state == "OPEN":
            if name:
                open_names.add(name)
        elif state in ("MERGED", "CLOSED") and head:
            closed_heads.add(head)
    # One call for every ancestor of trunk, not one `merge-base` per branch: a drain
    # that needs this has hundreds of them.
    in_trunk = _merged_into(repo, wave, trunk)
    doomed: dict[str, str] = {}
    for name, tip in sorted(branches.items()):
        if name in held:
            result.kept[name] = KEPT_WORKTREE
        elif name in protected:
            result.kept[name] = KEPT_LEASE
        elif name in open_names:
            result.kept[name] = KEPT_OPEN_PR
        elif tip.lower() in closed_heads or name in in_trunk:
            doomed[name] = tip
        else:
            result.kept[name] = KEPT_UNIQUE
    if not doomed:
        return result
    # Compare-and-delete on the tip that was checked, all at once. When the batch is
    # refused (one ref moved), each is tried alone so one refusal names one branch.
    # Bytes, not text: text mode on Windows writes `\r\n`, and git reads the `\r` as
    # part of the old-value sha and refuses every line.
    batch = "".join(f"delete refs/heads/{n} {t}\n" for n, t in doomed.items())
    proc = subprocess.run(
        ["git", "update-ref", "--stdin"], cwd=str(repo), input=batch.encode("utf-8"),
        capture_output=True,
    )
    if proc.returncode == 0:
        result.removed.extend(doomed)
        return result
    for name, tip in doomed.items():
        one = _bounded_git(["git", "update-ref", "-d", f"refs/heads/{name}", tip], repo)
        if one.returncode == 0:
            result.removed.append(name)
        else:
            result.kept[name] = f"delete refused: {one.stderr.strip()[:120]}"
    return result


def _merged_into(repo: Path | str, wave: str, trunk: str) -> set[str]:
    """This wave's local slot branches whose tip is `trunk` or an ancestor of it."""
    prefix = branch_name(wave, "x")[: -len("x")]
    proc = _bounded_git(
        ["git", "for-each-ref", f"--merged={trunk}", "--format=%(refname:short)",
         f"refs/heads/{prefix}*"],
        repo,
    )
    if proc.returncode != 0:
        # Unknown is not "in trunk": every branch then needs a PR head to go.
        return set()
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


# GRPH-2903: two things a builder can see before review that each cost a whole review
# cycle when it does not — a branch that conflicts with the trunk, and a bandit finding
# CI's `scans_clean` would fail. `gbfleet prereview` runs both from the child's checkout,
# while the child is alive and before its own `update_item status=review`.


@dataclass
class Prereview:
    """What `prereview` found. `not_run` is a check that could not run — never clean."""

    ref: str = ""
    conflicts: list[str] = field(default_factory=list)
    findings: list[str] = field(default_factory=list)
    not_run: list[str] = field(default_factory=list)
    #: GRPH-3208: a declared check that exited non-zero, one line per failure it named.
    failed: list[str] = field(default_factory=list)
    #: Declared checks that ran and passed, and ones no changed path called for.
    passed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return bool(self.conflicts or self.findings or self.failed)


def bandit_argv() -> list[str] | None:
    """How to run bandit here: on PATH, else in this interpreter's environment, else None."""
    import importlib.util
    import shutil
    import sys

    found = shutil.which("bandit")
    if found:
        return [found]
    if importlib.util.find_spec("bandit") is not None:
        return [sys.executable, "-m", "bandit"]
    return None


def _bandit_config(comp: Path) -> dict | None:
    """The `[tool.bandit]` table of `comp/pyproject.toml`, or None when it has none."""
    import tomllib

    cfg = comp / "pyproject.toml"
    if not cfg.is_file():
        return None
    try:
        doc = tomllib.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    table = (doc.get("tool") or {}).get("bandit")
    return table if isinstance(table, dict) else None


def _bandit_component(root: Path, rel: str) -> tuple[Path, dict] | None:
    """The nearest directory above `rel` (inside `root`) whose pyproject configures bandit."""
    parts = PurePosixPath(rel).parts[:-1]
    for depth in range(len(parts), -1, -1):
        comp = root.joinpath(*parts[:depth])
        table = _bandit_config(comp)
        if table is not None:
            return comp, table
    return None


def _excluded(rel_in_comp: str, exclude_dirs: list[str]) -> bool:
    """Does the component's `exclude_dirs` cover this path, as bandit would read it?"""
    parts = PurePosixPath(rel_in_comp).parts
    for raw in exclude_dirs or []:
        want = PurePosixPath(str(raw).strip("./").rstrip("/")).parts
        if not want:
            continue
        if parts[:len(want)] == want:
            return True
        # bandit matches a bare name as any path segment (`migrations` anywhere).
        if len(want) == 1 and want[0] in parts[:-1]:
            return True
    return False


def bandit_findings(worktree: Path | str, base: str, *,
                    bandit: list[str] | None = None) -> tuple[list[str], list[str]]:
    """Bandit on the python files changed since `base`: (findings, not_run).

    A finding reads `path:line RULE text`. Runs each component at its own config (the
    nearest `pyproject.toml` with `[tool.bandit]`, as `scripts/scan_ci.py` does) and drops
    files that config's `exclude_dirs` covers, so it raises what CI would. No bandit, output
    that cannot be read, or files bandit could not scan land in `not_run` — not read as clean.
    """
    import json

    root = Path(worktree).resolve()
    changed = changed_paths(root, base, "HEAD")
    if changed is None:
        return [], [f"bandit: could not list the files changed since {base}"]
    groups: dict[Path, list[str]] = {}
    for rel in changed:
        if not rel.endswith(".py") or not (root / rel).is_file():
            continue
        got = _bandit_component(root, rel)
        if got is None:
            continue
        comp, table = got
        inner = PurePosixPath(rel).relative_to(PurePosixPath(*comp.relative_to(root).parts)) \
            if comp != root else PurePosixPath(rel)
        if _excluded(str(inner), list(table.get("exclude_dirs") or [])):
            continue
        groups.setdefault(comp, []).append(str(inner))
    if not groups:
        return [], []
    argv = bandit if bandit is not None else bandit_argv()
    if not argv:
        return [], ["bandit: not installed here (not on PATH, not importable); "
                    "the scan CI runs was NOT checked"]
    findings: list[str] = []
    not_run: list[str] = []
    for comp, files in groups.items():
        where = comp.relative_to(root).as_posix() if comp != root else "."
        try:
            proc = subprocess.run([*argv, "-c", "pyproject.toml", "-f", "json", "-q", *files],
                                  cwd=str(comp), capture_output=True, text=True, timeout=300)
            data = json.loads(proc.stdout)
            results = data["results"]
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
            not_run.append(f"bandit in {where}: output unreadable ({type(exc).__name__})")
            continue
        for r in results:
            name = str(r.get("filename") or "").removeprefix("./")
            shown = (PurePosixPath(where) / name).as_posix() if where != "." else name
            findings.append(f"{shown}:{r.get('line_number')} {r.get('test_id')} "
                            f"{r.get('issue_text')}")
        for err in data.get("errors") or []:
            name = str((err or {}).get("filename") or "?").removeprefix("./")
            not_run.append(f"bandit in {where} could not scan {name}: "
                           f"{(err or {}).get('reason', '')}".rstrip(": "))
    return findings, not_run


def prereview(checkout: Path | str, base_ref: str = "", *,
              bandit: list[str] | None = None) -> Prereview:
    """Fetch the trunk, merge-tree HEAD against it, and bandit the changed files (GRPH-2903)."""
    root = Path(checkout)
    out = Prereview()
    remote = remote_for(root)
    ref = base_ref or default_ref(root, remote)
    out.ref = ref
    if not ref:
        out.not_run.append("trunk conflict check: no remote default branch; pass --base")
        return out
    if not refresh_ref(root, remote, ref):
        out.not_run.append(f"trunk conflict check: could not fetch {ref}")
    else:
        files = conflicted_paths(root, ref, "HEAD")
        if files is None:
            out.not_run.append(f"trunk conflict check: merge-tree against {ref} could not run")
        else:
            out.conflicts = files
    checks, bad = declared_checks(root)
    out.not_run.extend(bad)
    base = _git(root, "merge-base", "HEAD", ref, check=False).strip()
    if not base:
        out.not_run.append(f"bandit: no merge base between HEAD and {ref}")
        out.not_run.extend(f"{c.name}: no merge base between HEAD and {ref}" for c in checks)
        return out
    out.findings, more = bandit_findings(root, base, bandit=bandit)
    out.not_run.extend(more)
    if checks:
        run_declared_checks(root, base, checks, out)
    return out


# GRPH-3208: the quick checks CI fails on. Of 34 red-CI returns from 2026-12-25 to 27, 12
# were a stale committed file or the refusal ratchet — each a check that runs in seconds,
# found by a 10-minute CI run instead. gbfleet runs in other repositories too, so it knows no
# check by name: the repository declares them in `.gbagent.toml`, and gbagent's own loader
# (which reads only [tests] and [setup]) ignores the table — a drain on an older gbfleet
# still starts children with it:
#
#     [[prereview.check]]
#     name = "refusal ratchet"
#     run = "python3 scripts/refusal_ratchet.py check"   # no shell: split like argv
#     paths = ["backend/app/*"]    # fnmatch, `*` crosses `/`; omitted = every change
#     cwd = "."                    # inside the checkout; default its root
#     timeout = 120                # seconds; default 300
#
# A `{files}` argument becomes the changed files `paths` matched, relative to `cwd`. A check
# whose program is missing, that times out, or cannot start is NOT RUN, never passed.

PREREVIEW_TABLE = "prereview"
_CHECK_TIMEOUT = 300
#: A line of a check's output that names a file: `a.py:12`, `tests/t.py::test_x`, `x.ts(3,`.
_NAMES_A_FILE = re.compile(r"[\w./-]+\.\w+(?::\d+|::|\(\d+)")


@dataclass
class DeclaredCheck:
    name: str
    argv: list[str]
    cwd: str = "."
    paths: list[str] = field(default_factory=list)
    timeout: int = _CHECK_TIMEOUT


def declared_checks(root: Path | str) -> tuple[list[DeclaredCheck], list[str]]:
    """The `[[prereview.check]]` entries of `.gbagent.toml`: (checks, not_run).

    No file, or no table, is ([], []) — prereview then runs as it did before GRPH-3208. A
    table or entry it cannot read is named in not_run: a declared check that was not run.
    """
    import shlex
    import tomllib

    cfg = Path(root) / ".gbagent.toml"
    if not cfg.is_file():
        return [], []
    try:
        doc = tomllib.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        return [], [f"declared checks: .gbagent.toml unreadable ({type(exc).__name__})"]
    table = doc.get(PREREVIEW_TABLE)
    if table is None:
        return [], []
    entries = table.get("check") if isinstance(table, dict) else None
    if not isinstance(entries, list):
        return [], [f"declared checks: [{PREREVIEW_TABLE}] has no [[{PREREVIEW_TABLE}.check]] list"]
    checks: list[DeclaredCheck] = []
    bad: list[str] = []
    for i, entry in enumerate(entries):
        label = entry.get("name") if isinstance(entry, dict) else None
        label = label if isinstance(label, str) and label else f"check #{i + 1}"
        run = entry.get("run") if isinstance(entry, dict) else None
        paths = entry.get("paths", []) if isinstance(entry, dict) else None
        cwd = entry.get("cwd", ".") if isinstance(entry, dict) else None
        timeout = entry.get("timeout", _CHECK_TIMEOUT) if isinstance(entry, dict) else None
        try:
            argv = shlex.split(run) if isinstance(run, str) else []
        except ValueError:
            argv = []
        if (not argv or not isinstance(cwd, str)
                or not isinstance(paths, list) or not all(isinstance(g, str) for g in paths)
                or not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0):
            bad.append(f"{label}: malformed in .gbagent.toml (needs `run`; `paths` a list of "
                       "globs, `cwd` a string, `timeout` positive seconds)")
            continue
        checks.append(DeclaredCheck(label, argv, cwd, list(paths), timeout))
    return checks, bad


def _program(argv0: str, cwd: Path) -> str | None:
    """`argv0` as it will run from `cwd`, or None when there is no such program here."""
    import shutil

    if "/" in argv0 or "\\" in argv0:
        path = (cwd / argv0)
        return str(path) if path.is_file() else None
    return shutil.which(argv0)


def _failure_lines(name: str, output: str) -> list[str]:
    """What a failed check names: each output line naming a file, else its last lines."""
    lines = [ln.rstrip() for ln in output.splitlines() if ln.strip()]
    named = [ln for ln in lines if _NAMES_A_FILE.search(ln) or ln.lstrip().startswith(
        ("FAILED", "ERROR", "FAIL:", "error"))]
    shown = named[:20] or lines[-5:] or ["(no output)"]
    return [f"{name}: {ln.strip()}" for ln in shown]


def run_declared_checks(root: Path, base: str, checks: list[DeclaredCheck],
                        out: Prereview) -> None:
    """Run each check the changed paths call for; record passed, failed, skipped, not run."""
    from fnmatch import fnmatchcase

    root = Path(root).resolve()
    changed = changed_paths(root, base, "HEAD")
    if changed is None:
        out.not_run.extend(f"{c.name}: could not list the files changed since {base}"
                           for c in checks)
        return
    for check in checks:
        matched = [p for p in changed if any(fnmatchcase(p, g) for g in check.paths)] \
            if check.paths else list(changed)
        if not matched:
            out.skipped.append(check.name)
            continue
        cwd = (root / check.cwd).resolve()
        if not cwd.is_dir() or not cwd.is_relative_to(root):
            out.not_run.append(f"{check.name}: cwd {check.cwd!r} is not a directory in the "
                               "checkout")
            continue
        argv: list[str] = []
        for arg in check.argv:
            if arg != "{files}":
                argv.append(arg)
                continue
            argv.extend(str((root / p).relative_to(cwd)) for p in matched
                        if (root / p).is_file() and (root / p).resolve().is_relative_to(cwd))
        if "{files}" in check.argv and len(argv) == len(check.argv) - 1:
            out.skipped.append(check.name)
            continue
        program = _program(argv[0], cwd)
        if program is None:
            out.not_run.append(f"{check.name}: {argv[0]} is not here (not built, or not on "
                               "PATH); NOT checked")
            continue
        try:
            proc = subprocess.run([program, *argv[1:]], cwd=str(cwd), capture_output=True,
                                  text=True, timeout=check.timeout)
        except subprocess.TimeoutExpired:
            out.not_run.append(f"{check.name}: still running after {check.timeout}s; killed, "
                               "NOT checked")
            continue
        except OSError as exc:
            out.not_run.append(f"{check.name}: could not start ({type(exc).__name__})")
            continue
        if proc.returncode in (126, 127):
            out.not_run.append(f"{check.name}: exit {proc.returncode}, a program it calls is "
                               "missing; NOT checked")
        elif proc.returncode:
            out.failed.extend(_failure_lines(check.name,
                                             f"{proc.stdout}\n{proc.stderr}"))
        else:
            out.passed.append(check.name)
