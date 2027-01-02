"""Local JSON of live children, so a crashed supervisor can adopt rather than spawn blind.

P30 D7. Children outlive the supervisor (`JOB_LIMIT_FLAGS = 0`). `up` used to log
`takeover` and start a new wave, which then refused existing `gb/<wave>-<slot>`
branches. The next supervisor has to attach live PIDs and salvage dead ones.

State lives in the existing `gbfleet-{user}/` dir, next to the lock — not the Graphban
DB. Seat **id**, never the enrolment code. Writes go through a temp file then rename
(atomic). A corrupt, truncated, or unknown-generation file is **unadoptable**, not an
empty roster: an empty reading is how a takeover starts blind beside a fleet.
"""
from __future__ import annotations

import json
import os
import shutil
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from .hostos import (WINDOWS, pid_is_alive, pid_is_zombie, process_identity_match,
                     process_start_token, restrict_to_owner)
from .lock import LockState, sweep_hold
from .observe import emit
from .progress import Output
from .spawn import AttachedProcess, Child
from .state import NotARepository, lock_path, repo_key, repo_root, state_root
from .worktree import (Disposition, Worktree, reap as reap_tree, reap_held,
                       registered_worktrees, worktree_is_locked)

GENERATION = 1

_REQUIRED = ("pid", "worktree", "branch", "adapter")


class UnadoptableFile(RuntimeError):
    """The children file cannot be trusted. Treat it as a full roster we cannot read."""


@dataclass
class Snapshot:
    pid: int
    worktree: str
    branch: str
    adapter: str
    start_token: str | None = None
    seat_id: str | None = None
    agent_id: str | None = None
    slot: str = ""
    base: str = ""
    seat_path: str = ""
    log_dir: str = ""
    started_wall: float = 0.0
    #: What this child held when the record was written (GRPH-830). Persisted so a salvage
    #: can say WHICH item the recovered branch belongs to. A record from an older supervisor
    #: has none, and an empty list means "not recorded" — the salvage still publishes the
    #: branch, it just cannot write the receipt on an item.
    held_items: list[str] = field(default_factory=list)
    #: Per-child wall-clock cap override (GRPH-849). None means use the process default.
    #: Persisted so a supervisor restart does not drop a 4h override back to 3600s.
    wall_clock_cap: float | None = None
    #: Every item the roster had ever read this child holding, in first-seen order
    #: (GRPH-1085). `held_items` is only the latest reading. A takeover that restored
    #: that and not this judged the branch against the item the child happened to hold
    #: after the restart.
    ever_held: list[str] = field(default_factory=list)
    #: False when the file did not record `ever_held` — an older supervisor, or a rewrite
    #: of that file before the server could say which items this agent authored. Distinct
    #: from an empty list, which is a child that was watched and held nothing. `recover`
    #: rewrites the roster as it attaches, so losing the distinction here would turn
    #: "the file did not say" into "it held nothing" before reap ever asked.
    ever_held_known: bool = True
    #: The child's environment marker (GRPH-3294), persisted so a takeover can still
    #: prove which processes are this child's leaks. "" when the record predates the
    #: marker — that child's tree is then not swept. Not a credential.
    marker: str = ""
    #: GRPH-3801. The child's private data directory (OpenCode's session DB), persisted so
    #: a takeover removes it with the worktree. "" for adapters with none or an old record.
    data_dir: str = ""


@dataclass
class Verdict:
    """What to do with one record."""

    snapshot: Snapshot
    #: attached | gone | unadoptable
    fate: str
    why: str = ""


def children_path(repo: Path | str, state: Path | str | None = None) -> Path:
    root = Path(state) if state else state_root()
    return root / f"{repo_key(repo_root(repo))}.children.json"


def save(path: Path, snapshots: list[Snapshot]) -> None:
    """Atomic replace. A crash mid-write leaves the previous file, not a half one."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generation": GENERATION,
        "children": [_as_dict(s) for s in snapshots],
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=None) + "\n", encoding="utf-8")
        restrict_to_owner(tmp)
        os.replace(tmp, path)
    except OSError:
        # A partial temp must not linger; the previous roster is untouched.
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def load(path: Path) -> list[Snapshot] | UnadoptableFile:
    """A missing file is empty. A bad file is unadoptable, not empty (P30 D7)."""
    path = Path(path)
    if not path.exists():
        return []
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, UnicodeError) as exc:
        return UnadoptableFile(f"{path}: unreadable ({exc})")
    if not isinstance(data, dict):
        return UnadoptableFile(f"{path}: not an object")
    generation = data.get("generation")
    if generation != GENERATION:
        return UnadoptableFile(
            f"{path}: unknown schema generation {generation!r} (want {GENERATION})"
        )
    rows = data.get("children")
    if not isinstance(rows, list):
        return UnadoptableFile(f"{path}: children is not a list")
    out: list[Snapshot] = []
    for i, row in enumerate(rows):
        parsed = _parse_row(row)
        if parsed is None:
            return UnadoptableFile(f"{path}: child[{i}] missing required fields")
        out.append(parsed)
    return out


def snapshot_of(child: Child, slot: str = "") -> Snapshot:
    token = None
    if child.running:
        if isinstance(child.process, AttachedProcess):
            # poll() only refreshes this token on a positive match. A fresh,
            # unchecked read could make a stranger look like ours at takeover.
            token = child.process.start_token
        else:
            token = process_start_token(child.pid)
    return Snapshot(
        pid=child.pid,
        start_token=token,
        worktree=str(child.worktree),
        branch=child.branch,
        adapter=child.adapter,
        seat_id=child.seat_id,
        agent_id=child.agent_id,
        slot=slot or _slot_of(child.branch),
        base=child.base,
        seat_path=str(child.seat_path),
        log_dir=str(child.log_dir),
        started_wall=time.time() - max(0.0, time.monotonic() - child.started_at),
        held_items=list(child.held_items or []),
        wall_clock_cap=child.wall_clock_cap,
        ever_held=list(child.ever_held or []),
        ever_held_known=bool(getattr(child, "ever_held_known", True)),
        marker=child.marker,
        data_dir=str(getattr(child, "data_dir", "") or ""),
    )


def persist(path: Path, children: list[Child]) -> None:
    """Running children and outstanding worktrees awaiting recovery.

    A reaped child is gone from the file so the next takeover does not salvage a tree
    that is already gone. But a live child that could not be adopted keeps its record
    (GRPH-3302): dropping it is how an upgraded supervisor loses a running rc23 child —
    nothing then applies its time limit, renews its lease or salvages its work. A later
    pass finishes it once it exits.

    The roster is a convenience for re-adoption: a failed write (a full /tmp) is
    logged once per errno and retried on the next tick, never raised into the loop."""
    key = str(path)
    try:
        running = [snapshot_of(child) for child in children if child.running]
        save(path, running + _outstanding(path, running))
    except OSError as exc:
        errno_ = exc.errno
        if _persist_failed.get(key, "unset") != errno_:
            _persist_failed[key] = errno_
            emit("roster_write_failed", path=key, errno=errno_ if errno_ is not None else -1,
                 error=str(exc))
        return
    if _persist_failed.pop(key, "unset") != "unset":
        emit("roster_write_recovered", path=key)


_persist_failed: dict[str, int | None] = {}


def _outstanding(path: Path, running: list[Snapshot]) -> list[Snapshot]:
    """Records this persist is not writing that a later pass still has to finish.

    A live child that was not adopted keeps its record. So does one that has exited
    while its tree still stands: the supervisor writes the roster between that exit
    and the next recover, and dropping the row there is how the work is never
    salvaged (GRPH-3302). A tree that is already gone has been processed. A new
    child can reuse the pid while the old tree still needs salvage, so only a
    snapshot for the same worktree supersedes the old record.
    """
    represented = {Path(snap.worktree) for snap in running}
    existing = load(path)
    if isinstance(existing, UnadoptableFile):
        return []
    kept: list[Snapshot] = []
    for snap in existing:
        tree = Path(snap.worktree)
        if tree not in represented and tree.exists():
            kept.append(snap)
    return kept


def _live_pid_reuse_proven(snap: Snapshot) -> bool:
    """Whether a token mismatch on a LIVE pid is proof the pid was reused (GRPH-3302).

    A mismatch alone is not proof. GRPH-3298 keeps a live child's tree whichever way the
    token check comes out, because the reading can be stale: an untagged rc23 start time
    renders as a different string when the reader's timezone changes, for the same instant.

    The environment is the second witness, and only a marker the roster recorded can be
    one. `process_identity_match` already read it and returned False, so the live process
    does not carry that marker — the pid belongs to someone else.

    An rc23 record has no marker. An empty environment is then expected (rc23 never wrote
    one), and a changed local rendering of the start time is also expected. Neither proves
    the pid was reused. Identity stays unknown: the tree and the record are kept. Windows
    has no environment reader, so a mismatch there is unknown for the same reason.
    """
    if WINDOWS or not snap.marker:
        return False
    return True


def classify(snap: Snapshot) -> Verdict:
    """Alive + matching start token → attach. ESRCH → gone. Anything else → unadoptable.

    A token that cannot be compared (missing or unreadable) is unknown, not a reused pid
    (GRPH-3298). An untagged rc23 token is compared by re-reading the start time in rc23's
    own form (GRPH-3302), so a child started by the previous fleet version still attaches.
    A live pid that still carries the recorded marker IS that child — the marker is random
    per child and everything it starts inherits it — so it attaches even when the token
    cannot vouch for it, and the token is refreshed to the current reading.

    A token mismatch only reads as "pid was reused" when the roster recorded a marker and
    the environment confirms the live process does not carry it (`_live_pid_reuse_proven`).
    An empty environment on a record that never had a marker is not that confirmation:
    identity stays unknown and the live child keeps its tree and its record.
    """
    if not pid_is_alive(snap.pid):
        return Verdict(snap, "gone", "pid is not running")
    now = process_start_token(snap.pid)
    match = process_identity_match(snap.pid, snap.start_token, now, snap.marker, read_legacy=True)
    if match is True:
        snap.start_token = now or snap.start_token
        return Verdict(snap, "attached")
    if match is False and _live_pid_reuse_proven(snap):
        return Verdict(snap, "unadoptable", "pid was reused")
    return Verdict(
        snap, "unadoptable",
        "cannot tell this live pid from a reused one",
    )


@dataclass
class Salvaged:
    """One tree whose real work was recovered, and where it belongs (GRPH-830).

    `items` is what the dead child held when its record was last written, which is what makes
    a salvage attributable. Empty means the record predates that field — the branch is still
    worth publishing, there is just nobody to hand the receipt to.
    """

    branch: str
    base: str
    items: list[str]


@dataclass
class Recovered:
    """What a takeover found. Unpacks as the historical three; `salvaged` is by name.

    The fourth answer is deliberately NOT part of the tuple. Every caller in this package and
    two in tests unpack exactly three, and widening the arity is the kind of edit that reads
    fine and breaks a supervisor's crash path — the one path that only runs when something
    has already gone wrong.
    """

    children: list[Child]
    occupied: set[str]
    notes: list[str]
    salvaged: list[Salvaged]

    def __iter__(self):
        return iter((self.children, self.occupied, self.notes))


def has_records(repo: Path | str, state: Path | str | None = None) -> bool:
    """True when this repository's roster names a child, or cannot be read (GRPH-2068).

    What decides whether a supervisor that took the lock WITHOUT a takeover still has to
    `recover`: a cleanly-exited run leaves its item-holding children running and recorded.
    An unreadable file counts, because it is a full roster we cannot read (P30 D7), and the
    caller's next `persist()` would otherwise overwrite it with an empty one.
    """
    loaded = load(children_path(repo, state))
    return isinstance(loaded, UnadoptableFile) or bool(loaded)


def recover(
    repo: Path,
    workspace: Path,
    state: Path | None = None,
) -> Recovered:
    """Adopt live PIDs, salvage the rest. Returns attached children, occupied
    branches, notes (unadoptable / salvage), and what was salvaged with real content in it.

    Occupied branches must not be spawned onto. A corrupt file occupies every `gb/`
    branch already in the repo rather than reading as empty.
    """
    path = children_path(repo, state)
    loaded = load(path)
    notes: list[str] = []
    occupied: set[str] = set()
    attached: list[Child] = []

    salvaged: list[Salvaged] = []

    if isinstance(loaded, UnadoptableFile):
        notes.append(str(loaded))
        occupied.update(_existing_gb_branches(repo))
        # No records, so no branch and no item: a workspace salvage commits what it finds and
        # cannot say what it belongs to. Reported, never published.
        _salvage_workspace(repo, workspace, notes)
        return Recovered(attached, occupied, notes, salvaged)

    # Classify the whole roster before the first sweep. A later sibling can have
    # a helper in the first tree, and an unknown start token never proves a pid dead.
    verdicts = [classify(snap) for snap in loaded]
    keep_pids = {v.snapshot.pid for v in verdicts if v.fate != "gone"}
    for verdict in verdicts:
        snap = verdict.snapshot
        occupied.add(snap.branch)
        if verdict.fate == "attached":
            try:
                attached.append(attach(snap))
                continue
            except OSError as exc:
                notes.append(f"{snap.branch}: attach failed ({exc}); treating as unadoptable")
        elif verdict.fate == "unadoptable":
            notes.append(f"{snap.branch}: unadoptable ({verdict.why})")
        if pid_is_alive(snap.pid) and not pid_is_zombie(snap.pid):
            if verdict.why == "pid was reused":
                # GRPH-3302: the environment proved the pid now belongs to another
                # process, so the recorded child is dead. Salvage its work and remove
                # its folder. The process holding the pid is in keep_pids and is never
                # signalled — it is somebody else's process to decide about.
                _salvage_snapshot(repo, snap, notes, salvaged, keep_pids=keep_pids)
                continue
            # GRPH-3298: an unadoptable LIVE pid whose identity is unknown is not
            # evidence the child is gone. Sweeping its tree signalled its detached
            # helpers (init is their parent, so the keep-list walk does not protect
            # them) and removed the tree. A live pid keeps its tree, and persist keeps
            # its record so a later pass can finish it (GRPH-3302).
            notes.append(
                f"{snap.branch}: pid {snap.pid} is alive; tree left in place, nothing signalled"
            )
            continue
        _salvage_snapshot(repo, snap, notes, salvaged, keep_pids=keep_pids)

    persist(path, attached)
    return Recovered(attached, occupied, notes, salvaged)


def attach(snap: Snapshot) -> Child:
    """Rebuild a Child around a still-running pid. The original Popen is gone."""
    process = AttachedProcess(snap.pid, snap.start_token, marker=snap.marker)
    started_at = time.monotonic() - max(0.0, time.time() - (snap.started_wall or time.time()))
    log_dir = Path(snap.log_dir) if snap.log_dir else Path(snap.worktree)
    logs = [p for p in (log_dir / "stdout.log", log_dir / "stderr.log") if p.exists()]
    child = Child(
        adapter=snap.adapter,
        worktree=Path(snap.worktree),
        branch=snap.branch,
        base=snap.base,
        seat_path=Path(snap.seat_path) if snap.seat_path else Path(snap.worktree) / ".gbfleet-seat",
        process=process,  # type: ignore[arg-type]
        started_at=started_at,
        log_dir=log_dir,
        tree=None,
        output=Output.watching(logs, started_at=started_at) if logs else None,
        agent_id=snap.agent_id,
        seat_id=snap.seat_id,
        attached=True,
        wall_clock_cap=snap.wall_clock_cap,
        marker=snap.marker,
        data_dir=Path(snap.data_dir) if snap.data_dir else None,
    )
    # GRPH-1085. The live roster can only refill what the child holds NOW. The items it
    # already handed off live in `ever_held`, and a Child that starts without them is
    # judged against too few declarations at reap. Unknown (an older file) stays unknown
    # so reap can ask the server instead of believing the empty list.
    child.ever_held = list(snap.ever_held or [])
    child.ever_held_known = bool(snap.ever_held_known)
    emit("adopted", pid=snap.pid, branch=snap.branch, agent_id=snap.agent_id or "")
    return child


def _as_dict(s: Snapshot) -> dict:
    return {
        "pid": s.pid,
        "start_token": s.start_token,
        "worktree": s.worktree,
        "branch": s.branch,
        "adapter": s.adapter,
        "seat_id": s.seat_id,
        "agent_id": s.agent_id,
        "slot": s.slot,
        "base": s.base,
        "seat_path": s.seat_path,
        "log_dir": s.log_dir,
        "started_wall": s.started_wall,
        "held_items": list(s.held_items or []),
        "wall_clock_cap": s.wall_clock_cap,
        "ever_held": list(s.ever_held or []),
        "ever_held_known": bool(s.ever_held_known),
        "marker": s.marker,
        "data_dir": s.data_dir,
    }


def _ever_held_of(row: dict) -> tuple[list[str], bool]:
    """The persisted history, and whether the file actually recorded one (GRPH-1085).

    A missing key is an older supervisor: empty, and unknown. A list is the history,
    including an empty one. `ever_held_known: false` is a rewrite of an older file
    before the server was asked — `recover` rewrites the roster as it attaches, and
    writing the empty list as known would make the next takeover skip the fallback.
    """
    if "ever_held" not in row:
        return [], False
    raw = row.get("ever_held")
    held = [str(i) for i in raw if i] if isinstance(raw, list) else []
    if "ever_held_known" in row:
        return held, bool(row.get("ever_held_known"))
    # A list with no flag is a file from a supervisor that wrote the history and
    # not the flag. null is "not recorded", the same as a missing key.
    return held, isinstance(raw, list)


def _parse_row(row: object) -> Snapshot | None:
    if not isinstance(row, dict):
        return None
    if any(not row.get(k) and row.get(k) != 0 for k in ("worktree", "branch", "adapter")):
        return None
    try:
        pid = int(row["pid"])
    except (KeyError, TypeError, ValueError):
        return None
    # Tolerant, because a file written by an older supervisor has no such key and a
    # takeover that refused to read it would strand the very trees this exists to save.
    ever_held, ever_held_known = _ever_held_of(row)
    return Snapshot(
        pid=pid,
        start_token=str(row["start_token"]) if row.get("start_token") else None,
        worktree=str(row["worktree"]),
        branch=str(row["branch"]),
        adapter=str(row["adapter"]),
        seat_id=str(row["seat_id"]) if row.get("seat_id") else None,
        agent_id=str(row["agent_id"]) if row.get("agent_id") else None,
        slot=str(row.get("slot") or ""),
        base=str(row.get("base") or ""),
        seat_path=str(row.get("seat_path") or ""),
        log_dir=str(row.get("log_dir") or ""),
        started_wall=float(row["started_wall"]) if row.get("started_wall") else 0.0,
        held_items=[str(i) for i in (row.get("held_items") or []) if i],
        wall_clock_cap=float(row["wall_clock_cap"]) if row.get("wall_clock_cap") is not None else None,
        ever_held=ever_held,
        ever_held_known=ever_held_known,
        marker=str(row.get("marker") or ""),
        data_dir=str(row.get("data_dir") or ""),
    )


def _slot_of(branch: str) -> str:
    if "-" in branch:
        return branch.rsplit("-", 1)[-1]
    return ""


def _existing_gb_branches(repo: Path) -> set[str]:
    """Every `gb/` branch, including those checked out in a worktree.

    `git branch --list` prefixes a worktree checkout with `+ `, so a leftover child's
    own branch occupied `+ gb/wave-1` and `_start` would still spawn onto `gb/wave-1`.
    `for-each-ref` is the same listing `orphans()` already uses.
    """
    from .worktree import BRANCH_PREFIX
    try:
        out = __import__("subprocess").run(
            ["git", "for-each-ref", "--format=%(refname:short)",
             f"refs/heads/{BRANCH_PREFIX}"],
            cwd=repo, capture_output=True, text=True, check=False,
        ).stdout
    except OSError:
        return set()
    return {line.strip() for line in out.splitlines() if line.strip()}


def _lock_skip_reason(locked: bool | None) -> str:
    """Why this pass left a folder alone, for the note that names it (GRPH-3316).

    The work stays UNCOMMITTED in the folder — that is the decision, not an oversight:
    a locked folder is a person's to keep, and committing their edits on every pass is
    the defect. The note says so, so the work is not silently stranded.
    """
    why = ("the worktree is locked (git worktree lock)" if locked else
           "could not ask git whether the worktree is locked; treated as locked for this pass")
    return (f"{why}; nothing committed, nothing signalled, the record stays — "
            "uncommitted work is still there")


def _clear_snapshot_data(snap: Snapshot) -> None:
    """GRPH-3801. A dead child's data directory goes with its removed worktree."""
    if not snap.data_dir:
        return
    path = Path(snap.data_dir)
    try:
        if path.exists() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


def _salvage_snapshot(repo: Path, snap: Snapshot, notes: list[str],
                      salvaged: list[Salvaged] | None = None, *, keep_pids: set[int]) -> None:
    """Commit what a dead child left, and REMEMBER that it was real work (GRPH-830).

    The commit is local. That was the whole of the previous behaviour and it recovered and
    lost the same work in one step: one measured takeover salvaged 614 insertions across
    exactly one item's touchpoints, said so in a note, and left the commit on a local branch
    nothing pointed at. The item was re-delegated minutes later, branched from `main`, and
    rebuilt every line.

    Only `SALVAGED` is collected. `ONLY_CREDENTIAL` means the sole uncommitted file was the
    seat — genuinely nothing to publish, and pushing an empty branch per dead child would
    make every crash look like work.
    """
    tree_path = Path(snap.worktree)
    if not tree_path.exists():
        _clear_snapshot_data(snap)
        return
    # GRPH-3316: a locked folder is a person's to keep. `reap` commits whatever is in it
    # BEFORE git refuses the removal, and the kept record (GRPH-3302) makes every later
    # pass commit the person's new edits again. Skip before any of that; an unanswerable
    # lock is treated as locked for this pass.
    locked = worktree_is_locked(tree_path)
    if locked is not False:
        notes.append(f"{snap.branch}: {tree_path} — {_lock_skip_reason(locked)}")
        return
    items = [i for i in (snap.held_items or []) if i]
    try:
        tree = Worktree(path=tree_path, branch=snap.branch, repo=Path(repo), base=snap.base)
        # One commit per held item, so the receipt names that item's branch and no
        # other item's. An empty list stays one nameless salvage: inventing an item
        # the record never carried is the other way to attach work to the wrong row.
        if items:
            reaped = reap_held(tree, snap.adapter or "gbfleet", items, keep_pids=keep_pids,
                               marker=snap.marker)
        else:
            reaped = reap_tree(tree, keep_pids=keep_pids, marker=snap.marker)
        if reaped.removed and snap.data_dir:
            _clear_snapshot_data(snap)
        notes.append(f"{snap.branch}: salvaged ({reaped.disposition.value})")
        if salvaged is None or reaped.disposition is not Disposition.SALVAGED:
            return
        if not items:
            salvaged.append(Salvaged(branch=snap.branch, base=snap.base, items=[]))
            return
        salvaged.append(Salvaged(branch=snap.branch, base=snap.base, items=[items[0]]))
        sibling = {item: name for item, name in reaped.siblings}
        for item in items[1:]:
            name = sibling.get(item, "")
            if not name:
                notes.append(
                    f"{item}: not recorded on {snap.branch}; that branch is {items[0]}'s salvage"
                )
                continue
            salvaged.append(Salvaged(branch=name, base=snap.base, items=[item]))
    except Exception as exc:  # noqa: BLE001 — salvage is best-effort on a crash path
        notes.append(f"{snap.branch}: salvage failed ({exc})")


def _salvage_workspace(repo: Path, workspace: Path, notes: list[str]) -> None:
    workspace = Path(workspace)
    if not workspace.is_dir():
        return
    for path in workspace.iterdir():
        if path.is_dir() and path.name != "logs":
            # GRPH-3319: `reap` salvages (commits) BEFORE it asks about the lock, so
            # the lock has to be consulted here or a corrupt roster commits edits a
            # human locked away. An unknown answer counts as locked, like the sweep.
            locked = worktree_is_locked(path)
            if locked is not False:
                why = (
                    "the worktree is locked (git worktree lock)"
                    if locked else
                    "could not ask git whether the worktree is locked"
                )
                notes.append(
                    f"{path.name}: LEFT at {path} — {why}; uncommitted edits untouched")
                continue
            try:
                # With no readable roster, every process here could be a live child.
                tree = Worktree(path=path, branch="", repo=Path(repo), base="")
                reaped = reap_tree(tree, keep_pids=None)
                notes.append(f"{path.name}: salvaged unadoptable tree ({reaped.disposition.value})")
            except Exception as exc:  # noqa: BLE001
                notes.append(f"{path.name}: salvage failed ({exc})")


# --- the sweep `gc` runs, and every supervisor runs at startup -----------------------


@dataclass
class Sweep:
    """What one pass over the state directory did.

    `lines` is the report — one per thing worth reading back, in the order it happened.
    The counts sit beside it rather than being parsed out of the prose because a caller
    that emits the lines still has to answer "did this pass SEE anything". Zero of
    everything is also what an empty state directory produces, and `repos` is what keeps
    a clean machine distinguishable from a pass that never looked.
    """

    lines: list[str] = field(default_factory=list)
    #: Roster files the state directory named. NOT repositories: a clone whose roster is
    #: already gone is a clone this pass cannot see at all, which is the hole it exists to
    #: stop growing, so the count says which of the two a zero means.
    repos: int = 0
    #: Records this pass READ. A roster whose lock is held is not read at all — reading it
    #: would mean holding a copy this pass is not allowed to act on — so it contributes
    #: nothing here and `locked` is what says it was walked past.
    records: int = 0
    removed: int = 0
    #: `reap` refused to remove it, or a worktree lock kept this pass from trying
    #: (GRPH-3316). Distinct from `removed` and from `absent`: the tree is still on disk,
    #: still in the record, and needs a person.
    left_dirty: int = 0
    #: A recorded child that is still running. Children outlive their supervisor, so this
    #: is a normal answer and not a failure of the sweep.
    live: int = 0
    #: The record named a directory that is no longer there. Counted separately from
    #: `removed` because nothing was removed — reporting it as a reap would hide that the
    #: roster had gone stale on its own.
    absent: int = 0
    #: Repositories left alone because a supervisor holds them, or because the question
    #: could not be asked.
    locked: int = 0
    #: Rosters, records or trees this pass could not make sense of. Left exactly as found.
    unreadable: int = 0
    #: Log directories removed with their worktree.
    logs: int = 0

    @property
    def needs_a_human(self) -> bool:
        """Something is still on disk that this pass could not take away."""
        return bool(self.left_dirty or self.unreadable)


def sweep(state: Path | str | None = None) -> Sweep:
    """Reap the recorded worktrees of every repository whose supervisor is gone.

    Walks the STATE DIRECTORY rather than one `--repo`, because the trees that need this
    belong to the clone nobody starts a supervisor on again. `worktree.reap` runs inside
    the supervisor that owns the repository, and `recover` runs it again only when a later
    supervisor takes the SAME lock — so a clone that is never re-opened keeps every tree it
    ever cut. Measured on one such clone: 1.4 GB, six worktrees, no supervisor running.

    Three rules bound it, and each is a refusal rather than a judgement call at runtime:

    * A repository whose lock is HELD is not touched at all — not "its live children are
      spared". A supervisor mid-wave owns that roster and writes it constantly, and a lock
      this pass could not read is treated as held. A dead pid in the file is NOT held: the
      kernel released the flock when that process exited, however it exited.
    * The lock is HELD for the pass, not consulted. `lock.sweep_hold` keeps the flock from
      the moment the repository answers "free" until that roster has been rewritten, so a
      supervisor cannot start into the middle of a pass: it would adopt the trees being
      removed and then have its own roster replaced by the copy this pass read before it
      arrived. Asking and acting are one step or they are a race.
    * Removal goes through the existing `reap`, without `--force`. A tree `reap` did not
      remove STAYS IN THE RECORD so the next pass still sees it — dropping it is exactly
      how `persist` loses a `LEFT_DIRTY` path today.
    * The clone itself is never deleted, and neither is any recorded path git does not
      list as one of that repository's worktrees — `reap` salvages INSIDE the path before
      it asks git to remove anything, so a stale record pointing somewhere else is a
      commit in somebody else's checkout rather than a no-op. That checkout is another
      agent's supervisor, and one lock per repository is what lets two agents work at once.

    Never raises. `up`, `until` and `mcp` run this at startup, and a tidy-up that could
    not run is a line in the report, not a failed wave.
    """
    out = Sweep()
    try:
        _walk(Path(state) if state else state_root(), out)
    except Exception as exc:  # noqa: BLE001 — reported, never fatal to the caller
        out.unreadable += 1
        out.lines.append(f"the sweep stopped early: {exc}")
    return out


def _walk(root: Path, out: Sweep) -> None:
    if not root.is_dir():
        out.lines.append(f"{root}: no state directory, so nothing names a worktree")
        return
    for roster in sorted(root.glob("*.children.json")):
        out.repos += 1
        _sweep_roster(roster, out)


def _lock_beside(roster: Path) -> Path:
    """The lock guarding `roster`, taken from its NAME rather than from anything inside it.

    `children_path` and `lock_path` key the same `repo_key`, so `<key>.children.json` and
    `<key>.lock` are siblings by construction. Deriving the repository from the records
    instead would leave the rewrite unprotected exactly when the records are worst: a
    roster whose every tree is already gone names no repository at all, and that is the
    ordinary state of the clone nobody supervises any more — the clone this exists for.
    """
    return roster.with_name(f"{roster.name.removesuffix('.children.json')}.lock")


def _sweep_roster(roster: Path, out: Sweep) -> None:
    """One roster, from the lock check through the rewrite, under the lock guarding it.

    The lock is taken BEFORE the read and not merely before the reaping: what this pass
    writes at the end is the copy it read at the start, so a read taken outside the lock
    is a stale write waiting to happen.
    """
    with sweep_hold(_lock_beside(roster)) as answer:
        if not answer.free:
            # Nothing of this repository is read, reaped or rewritten. A lock this pass
            # could not even open counts as held, and `describe` says which of the two.
            out.locked += 1
            out.lines.append(
                f"{roster.name}: {answer.describe()} — left unread, so left alone")
            return
        loaded = load(roster)
        if isinstance(loaded, UnadoptableFile):
            # A roster we cannot read is a FULL roster we cannot read (P30 D7). Rewriting
            # it would turn "we do not know what is out there" into "nothing is".
            out.unreadable += 1
            out.lines.append(f"{roster.name}: {loaded} — left as it is")
            return
        out.records += len(loaded)
        _sweep_records(roster, loaded, out, own=answer)


def _sweep_records(
    roster: Path, loaded: list[Snapshot], out: Sweep, own: LockState
) -> None:
    # The directory this roster lives in, named explicitly rather than left to
    # `state_root()`: the pass walks the directory it was given, and every lock it takes
    # has to be a file in that same one.
    state = roster.parent
    by_repo: dict[Path, list[Snapshot]] = {}
    kept: list[Snapshot] = []
    removed: list[Snapshot] = []

    for snap in loaded:
        tree = Path(snap.worktree)
        if not tree.exists():
            out.absent += 1
            out.lines.append(
                f"{snap.branch}: {tree} is already gone; dropped from {roster.name}")
            continue
        try:
            repo = repo_root(tree)
        except NotARepository as exc:
            # Not a worktree of anything we can find, so there is no repository to ask
            # about a lock and no `git worktree remove` that could run. Left, and named.
            out.unreadable += 1
            kept.append(snap)
            out.lines.append(
                f"{snap.branch}: {tree} does not resolve to a repository ({exc}); "
                "left in the record")
            continue
        by_repo.setdefault(repo, []).append(snap)

    with ExitStack() as stack:
        # The roster's own lock is held by `_sweep_roster` already, and flock belongs to an
        # open file description rather than to a process — so asking for that file again
        # would refuse THIS pass and report the repository as held by itself. Any other
        # repository a record reaches is asked once and held to the end as well: a record
        # is a path read out of a JSON file, and one that resolves into a different
        # checkout is a different supervisor's business.
        answers: dict[Path, LockState] = {_lock_beside(roster): own}
        for repo in sorted(by_repo, key=str):
            guard = lock_path(repo, state)
            if guard not in answers:
                answers[guard] = stack.enter_context(sweep_hold(guard))

        # A live child can have a helper in another recorded tree, even when
        # its own tree was skipped or belongs to another repository.
        keep_pids = {snap.pid for snap in loaded if pid_is_alive(snap.pid)}
        for repo in sorted(by_repo, key=str):
            snaps = by_repo[repo]
            answer = answers[lock_path(repo, state)]
            if not answer.free:
                out.locked += 1
                kept.extend(snaps)
                out.lines.append(
                    f"{repo}: {answer.describe()} — {len(snaps)} recorded tree(s) untouched")
                continue
            # Asked of git rather than taken from the record. `reap` salvages INSIDE the
            # path before it asks git to remove it, so a recorded path that is not a
            # worktree of this repository is not a no-op — see `registered_worktrees`.
            try:
                ours = registered_worktrees(repo)
            except Exception as exc:  # noqa: BLE001 — a repo we cannot list is a repo we skip
                out.unreadable += 1
                kept.extend(snaps)
                out.lines.append(
                    f"{repo}: git would not list its worktrees ({exc}); "
                    f"{len(snaps)} record(s) left")
                continue
            main = repo.resolve()
            for snap in snaps:
                path = _resolved(snap.worktree)
                if path == main or path not in ours:
                    out.unreadable += 1
                    kept.append(snap)
                    what = ("that is the clone itself" if path == main
                            else f"git does not list it as a worktree of {repo}")
                    out.lines.append(
                        f"{snap.branch}: {snap.worktree} — {what}; left in the record")
                    continue
                (removed if _reap_one(repo, snap, out, keep_pids=keep_pids) else kept).append(snap)

        # After the whole roster is decided, because a log directory is only safe to remove
        # once every record that might name it has been kept or dropped.
        protected = {_resolved(s.log_dir) for s in kept if s.log_dir}
        for snap in removed:
            _drop_logs(snap, protected, out)

        # Only when a record actually went, and only HERE — inside the lock this roster was
        # read under, which is what makes the write safe rather than merely atomic. Both
        # halves are load-bearing: rewriting an unchanged roster is not the no-op it looks
        # like, because the file belongs to a supervisor that may be writing it several
        # times a second; and writing a copy read outside the lock drops whatever that
        # supervisor recorded in between, leaving live children named nowhere.
        if len(kept) != len(loaded):
            save(roster, kept)


def _reap_one(repo: Path, snap: Snapshot, out: Sweep, *, keep_pids: set[int]) -> bool:
    """One recorded worktree. True when it went away and the record may drop it."""
    if snap.pid in keep_pids:
        # Children outlive their supervisor (`JOB_LIMIT_FLAGS = 0`), so an unheld lock is
        # NOT evidence that nothing is running here. A live pid keeps its tree whichever
        # way the start-token check comes out: a reused pid is still a live process, and
        # this is a tidy-up pass, not a place to decide about somebody else's process.
        out.live += 1
        out.lines.append(f"{snap.branch}: pid {snap.pid} is still running; left")
        return False
    # GRPH-3316: same gate as `_salvage_snapshot` — `reap_tree` would commit the person's
    # edits before git refuses the removal, and the kept record re-commits them next pass.
    locked = worktree_is_locked(snap.worktree)
    if locked is not False:
        out.left_dirty += 1
        out.lines.append(f"{snap.branch}: LEFT at {snap.worktree} — {_lock_skip_reason(locked)}")
        return False
    try:
        tree = Worktree(path=Path(snap.worktree), branch=snap.branch, repo=repo, base=snap.base)
        reaped = reap_tree(tree, keep_pids=keep_pids, marker=snap.marker)
    except Exception as exc:  # noqa: BLE001 — one tree must not end the pass
        out.unreadable += 1
        out.lines.append(f"{snap.branch}: reap raised ({exc}); left in the record")
        return False
    if not reaped.removed:
        # `LEFT_DIRTY`, or a worktree somebody locked. It stays in the record: the next
        # pass has to see it, and a directory named nowhere is a directory nobody reaps.
        out.left_dirty += 1
        out.lines.append(f"{snap.branch}: LEFT at {snap.worktree} — {reaped.reason}")
        return False
    out.removed += 1
    out.lines.append(
        f"{snap.branch}: removed ({reaped.disposition.value}) {snap.worktree}")
    return True


def _resolved(path: str) -> Path:
    try:
        return Path(path).resolve()
    except OSError:  # pragma: no cover - resolve() only fails on a loop
        return Path(path)


def _drop_logs(snap: Snapshot, protected: set[Path], out: Sweep) -> None:
    """A removed slot's log directory goes with it — unless something still writes there.

    `protected` is every log directory a KEPT record names, and a directory that CONTAINS
    one is protected too: `logs/` is the parent of every slot's, and deleting the parent
    of a live child's log is deleting a live child's log.
    """
    if not snap.log_dir:
        return
    path = _resolved(snap.log_dir)
    if not path.is_dir():
        return
    if any(path == keep or keep.is_relative_to(path) for keep in protected):
        out.lines.append(f"{snap.branch}: log directory {path} kept — a live child writes there")
        return
    try:
        shutil.rmtree(path)
    except OSError as exc:
        out.lines.append(f"{snap.branch}: log directory {path} survived removal ({exc})")
        return
    out.logs += 1
    out.lines.append(f"{snap.branch}: log directory {path} removed with it")
