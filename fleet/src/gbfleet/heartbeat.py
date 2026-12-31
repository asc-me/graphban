"""Keep a bound child's lease alive while its process is (GRPH-1116).

The child cannot heartbeat during a long foreground command, and the supervisor
may not call the worker `heartbeat` tool (`ALLOWED_TOOLS` stays the two reads).
This posts `kind=lease` on the observations route the wave key already has.

A post names the items the roster last said this child holds. `ever_held` is the
wrong list: a review handoff stays on it after the build lease has moved on, and
keeping that lease alive would hold somebody else's item. Once `process.poll()`
is not None the posts stop, and the server clock lapses the lease on its own.
"""

from __future__ import annotations

import time

from . import github_budget
from . import host_id as host_id_mod
from . import observe
from . import propose as propose_mod
from . import worktree as wt_mod
from .client import ObservationRefused

#: HTTP statuses that mean THIS KEY will never record a receipt for this wave (GRPH-1648):
#: 403 is a key that cannot supervise, 404 the masked "a seat this key did not cut". Neither
#: clears by retrying, so the second and later ones are counted, not printed.
RECEIPTS_BLOCKED = (401, 403, 404)

#: HTTP statuses on a LEASE extension that retry (GRPH-2685, the GRPH-2676 policy): a bad
#: gateway / unavailable / gateway timeout is the box failing to answer, not a refusal. A
#: lease post is idempotent — it only moves `claimed_at` forward — so re-posting after a
#: gateway error cannot double-write a receipt the way an attestation could, and needs no
#: receipt-read before the retry. Every other status (a 403/404/422) and every non-gateway
#: error stays fatal to this beat: retrying all 5xx is explicitly not the decision.
LEASE_RETRY_HTTP = (502, 503, 504)
#: Retries after the first attempt, and the base backoff. Bounded so a standing outage costs
#: a few seconds per beat rather than the poll loop; the whole retry fits well inside the
#: 600s lease it exists to keep alive.
LEASE_RETRIES = 3
LEASE_BACKOFF = 1.0


def _lease_backoff(seconds: float) -> None:
    """The only sleep the lease retry owns. A test records this call instead of waiting."""
    time.sleep(seconds)


def _post_lease(client, payload: dict):
    """Post `kind=lease`, retrying a 502/503/504 (GRPH-2685).

    A gateway error left the extension to fail and the lease to lapse while the child was
    alive — the release this item exists to prevent. Raises the last error when every
    attempt fails; the caller records that as a missed beat, never as a lapse or a release.
    """
    for attempt in range(LEASE_RETRIES + 1):
        try:
            return client.post_observation(**payload)
        except ObservationRefused as exc:
            # A non-gateway status, or the last attempt, is this beat's answer. Raising
            # here (not `assert`) keeps the check under `python -O`: bandit B101, and an
            # assert would be compiled out of the wheel the drain actually runs.
            if exc.status not in LEASE_RETRY_HTTP or attempt >= LEASE_RETRIES:
                raise
            _lease_backoff(LEASE_BACKOFF * (2 ** attempt))


def note_refused(wave, item_id: str, failure: str, exc: Exception) -> None:
    """Record a refused observation on `wave`. One line for a key that cannot record.

    A transient refusal (a 5xx, a dropped connection) is one failure line each, as before.
    A 401/403/404 means every receipt this wave posts will be refused the same way. The
    first sets `wave.receipts_blocked`, which stops further spawns, and says so ONCE; the
    rest only bump the count. Before this a wave printed 27 `FAILED ... 404` lines and kept
    spawning children whose bases, leases and PRs nobody recorded.
    """
    wave.observations_refused += 1
    status = getattr(exc, "status", None)
    if status not in RECEIPTS_BLOCKED:
        wave.failures.append(f"{item_id}: {failure} ({exc})")
        return
    if getattr(wave, "receipts_blocked", ""):
        return
    wave.receipts_blocked = (
        f"receipts aren't being recorded: the observations route refused {item_id} with "
        f"HTTP {status}, and will refuse every base, lease and PR receipt on this key the "
        "same way. No more children are spawned. Run gbfleet on the key that minted the "
        f"seats (or the project-scoped key `gban setup` mints). Server said: {exc}")
    wave.failures.append(wave.receipts_blocked)
    observe.emit("wait", kind="receipts_blocked", detail=wave.receipts_blocked)


#: Until a roster has said. Same idea as gbagent's fallback: short enough that one
#: missed post is still inside the presence TTL (three intervals), and not so short
#: that a tick posts on every poll.
FALLBACK_INTERVAL = 30.0


def _same_commit(a: str, b: str) -> bool:
    """Prefix match, with a floor. Git abbreviates; a 4-character match is a collision."""
    x = (a or "").strip().lower()
    y = (b or "").strip().lower()
    if len(x) < 7 or len(y) < 7:
        return bool(x) and x == y
    return x.startswith(y) or y.startswith(x)


def branch_commit(child) -> str | None:
    """HEAD when it is past the cut base. None when unread, empty, or still the base.

    An unread ref does not stamp authorship. The lease is still extended: a git
    failure must not look like the process died.
    """
    worktree = getattr(child, "worktree", None)
    if worktree is None:
        return None
    try:
        head = wt_mod._git(worktree, "rev-parse", "HEAD").strip()
    except Exception:  # noqa: BLE001 — unread is not a commit
        return None
    if not head:
        return None
    base = (getattr(child, "base", "") or "").strip()
    if base and _same_commit(head, base):
        return None
    return head


def _interval(wave) -> float:
    part = getattr(wave, "partition", None)
    raw = getattr(part, "heartbeat_interval", None) if part is not None else None
    if isinstance(raw, (int, float)) and raw > 0:
        return float(raw)
    return FALLBACK_INTERVAL


def keep(wave, children, client, *, now: float | None = None) -> None:
    """Post `kind=lease` for each running child that holds an item and is due.

    Failures land on `wave.failures` and are not fatal — the same bargain as
    `_observe`. A refusal is not retried on the next 1s poll: the clock still
    advances, so a standing 422 is one line per interval rather than one per tick.
    `extended: false` is a normal reply (the lease has moved) and is not a failure.
    """
    if client is None or wave is None:
        return
    moment = time.monotonic() if now is None else now
    interval = _interval(wave)
    for child in children:
        if not getattr(child, "running", False):
            continue
        agent_id = getattr(child, "agent_id", None)
        if not agent_id:
            continue
        held = [i for i in (getattr(child, "held_items", None) or []) if i]
        if not held:
            # A bound child's item is known from its seat before any roster reading lists
            # the hold (GRPH-1349); without this a child busy from the start is never kept.
            got = getattr(child, "assigned", None)
            if isinstance(got, dict) and got.get("state") == "claimed" and got.get("item"):
                held = [str(got["item"])]
        pairs = [(item, agent_id) for item in held]
        ids = _batch_ids(child)
        holders = getattr(child, "batch_holders", None)
        if ids and holders is not None:
            # GRPH-3576. A batched child is several agents, one per seat it redeemed. Each
            # of its items is extended under the agent holding it, and one no agent of this
            # child holds any more is not extended.
            pairs = ([p for p in pairs if p[0] not in ids]
                     + [(item, holders[item]) for item in ids if item in holders])
        if not pairs:
            continue
        last = float(getattr(child, "lease_kept_at", 0.0) or 0.0)
        if last > 0 and (moment - last) < interval:
            continue
        commit = branch_commit(child)
        current = _checked_out(child) if ids else None
        for item_id, holder in pairs:
            payload = {
                "item_id": item_id,
                "kind": "lease",
                "branch": child.branch,
                "agent_id": holder,
            }
            sha = commit
            if item_id in ids:
                # Each batch item has a branch of its own, and the worktree is on one of
                # them. HEAD is that item's commit and nobody else's.
                if current == child.branch and item_id == ids[0]:
                    pass
                elif current and wt_mod.batch_item_on(child.branch, current) == item_id:
                    payload["branch"] = current
                else:
                    sha = None
            if sha:
                payload["commit"] = sha
            try:
                reply = _post_lease(client, payload)
            except Exception as exc:  # noqa: BLE001 — a wave is not broken by a missed beat
                # A failed extension is a missed beat, not a lapse: the claim is unknown,
                # never read as released. Only the server's own clock releases a lease.
                note_refused(wave, item_id, "lease not extended", exc)
                continue
            if (isinstance(reply, dict) and reply.get("extended") is False
                    and _still_in_progress(client, item_id)):
                _note_lapsed_live(wave, child, item_id)
                _lapsed(child).add(item_id)
            else:
                _lapsed(child).discard(item_id)
        child.lease_kept_at = moment


def _batch_ids(child) -> list[str]:
    """The items of a batched child, seed first; empty for a child with one item."""
    ids = [str(i) for i, _ in tuple(getattr(child, "batch", None) or ()) if i]
    return ids if len(ids) > 1 else []


def _checked_out(child) -> str | None:
    """The branch the child's worktree is on. None when it cannot be read."""
    worktree = getattr(child, "worktree", None)
    if worktree is None:
        return None
    try:
        return wt_mod._git(worktree, "rev-parse", "--abbrev-ref", "HEAD").strip() or None
    except Exception:  # noqa: BLE001 — unread is no branch
        return None


def _batch_delegations(child) -> set[str]:
    """Delegation ids this child's batch seats were minted under. Empty when unrecorded."""
    return {str(d) for _item, d in tuple(getattr(child, "batch", None) or ()) if d}


def _batch_seats(child) -> set[str]:
    """The enrolment this child matched at registration, when it has one."""
    seat = getattr(child, "seat_id", None)
    return {str(seat)} if seat else set()


def _childs_agents(child, roster: dict) -> set[str]:
    """Every agent this child registered: its seats, not every row on its worktree (GRPH-3576).

    Offline rows count: a lapsed presence is what this keeps from releasing live work.
    A recent registration on the same path is not enough. Another seat can redeem there
    and take an item; extending that claim keeps the new holder and hides the loss.
    When this child knows its batch's delegation ids and the roster carries
    `delegation_id`, a row counts only if that id is one of them, or its `enrolment_id`
    is a seat this child already matched. A roster that does not carry the field cannot
    say which seat a row redeemed — a fixture or a server from before it — and the path
    rule remains for that roster.
    """
    from . import spawn

    here = spawn._resolved(str(child.worktree))
    since = spawn._started_wall(child) - spawn._REGISTRATION_SLACK
    mine = {child.agent_id} if child.agent_id else set()
    delegations = _batch_delegations(child)
    seats = _batch_seats(child)
    candidates = []
    for agent in roster.get("agents") or []:
        if not agent.get("id") or agent.get("retired") or agent.get("dismissed"):
            continue
        if spawn._resolved(str(agent.get("worktree") or "")) != here:
            continue
        registered = spawn._registered_at(agent)
        if registered is not None and registered < since:
            continue
        candidates.append(agent)
    # The field has to be on the row. A missing key is "the server did not say", which
    # is not "this row is someone else's seat".
    identified = bool(delegations) and any("delegation_id" in agent for agent in candidates)
    for agent in candidates:
        if not identified:
            mine.add(agent["id"])
            continue
        delegation = str(agent.get("delegation_id") or "")
        enrolment = str(agent.get("enrolment_id") or "")
        if (delegation and delegation in delegations) or (enrolment and enrolment in seats):
            mine.add(agent["id"])
    return mine


def note_batch_holders(children, client, roster: dict | None) -> None:
    """Read which of a batched child's agents holds each of its items (GRPH-3576).

    An item that left the child's agents and is back in `next`, or is claimed by somebody
    else, was taken from under a live builder: say so here, in the drain that owns it. The
    server's `requeued` list only reaches whoever made the read that swept. An unread roster
    or item changes nothing.
    """
    from . import spawn

    if not isinstance(roster, dict):
        return
    for child in children:
        ids = _batch_ids(child)
        if not ids or not getattr(child, "running", False):
            continue
        mine = _childs_agents(child, roster)
        held: dict[str, str] = {}
        for agent in roster.get("agents") or []:
            if agent.get("id") in mine:
                for hold in spawn.build_holdings(agent):
                    if hold.get("id") in ids:
                        held[hold["id"]] = agent["id"]
        for item_id, holder in (child.batch_holders or {}).items():
            if item_id in held:
                continue
            try:
                got = client.call("get_item_details", id=item_id)
                status = got["status"]
                claimer = got.get("claimed_by") or ""
            except Exception:  # noqa: BLE001 — unread is not moved
                held[item_id] = holder
                continue
            if status == "in_progress" and (not claimer or claimer in mine):
                held[item_id] = holder  # lapsed, or unlisted: the lease post says which
                continue
            _lapsed(child).discard(item_id)
            if status == "next" or status == "in_progress":
                now_at = f"claimed by {claimer}" if claimer else "back in next"
                observe.emit(
                    "batch_item_requeued_live_child", item=item_id, agent=holder,
                    pid=getattr(child.process, "pid", None), branch=child.branch,
                    detail=f"{item_id}: {now_at} while the child that held it as {holder} "
                           f"(pid {getattr(child.process, 'pid', None)}) is still running")
        child.batch_holders = held


def _lapsed(child) -> set:
    """GRPH-1919. Items whose lease the server would not extend while this process lives.

    Kept on the child, not only as report lines on the wave: `until` reads it to decide
    that the child is still the work. A lapsed lease leaves the item `in_progress` with no
    claimer, so the roster lists no fresh holding for the child, and reading only the
    roster called a building child idle and stopped it. An extension, or the item moving
    on from `in_progress`, takes the item back off.
    """
    got = getattr(child, "lapsed_live", None)
    if not isinstance(got, set):
        got = set()
        child.lapsed_live = got
    return got


def lapsed_under_live(child) -> list[str]:
    """Items a RUNNING child still builds after its server lease lapsed (GRPH-1919)."""
    if not getattr(child, "running", False):
        return []
    got = getattr(child, "lapsed_live", None)
    return sorted(str(i) for i in got) if isinstance(got, set) else []


def _still_in_progress(client, item_id: str) -> bool:
    """GRPH-1387. `extended: false` is a lapse only while the item is still `in_progress`.

    A builder that has just moved its item to review, done or released has no build lease
    to extend; that is a hand-off, not a lapse. When the status cannot be read, nothing is
    recorded: a false "lapsed" line makes a healthy wave look stuck.
    """
    try:
        got = client.call("get_item_details", id=item_id)
    except Exception:  # noqa: BLE001 — an unreadable status is not a lapse
        return False
    return isinstance(got, dict) and got.get("status") == "in_progress"


def _note_lapsed_live(wave, child, item_id: str) -> None:
    """The server would not extend a lease whose process is alive: say so once per item."""
    lines = getattr(wave, "lease_lapsed_live", None)
    if lines is None:
        return
    if any(line.startswith(f"{item_id}:") for line in lines):
        return
    pid = getattr(getattr(child, "process", None), "pid", None)
    lines.append(f"{item_id}: lease not extended for live child pid {pid} ({child.agent_id})")
    observe.emit("lease_lapsed_live_child", item=item_id, pid=pid, agent=child.agent_id)


# ---- GRPH-2411 (P122 "Outposts"): this host's cluster leases on its drain ----------------------
#
# Several hosts serve one drain. Before this host seats a cluster it leases the cluster from the
# server, which grants it to one host only (`acquire`). Every cycle it declares its capacity,
# adapters and seats and renews the leases its live seats still build (`keep`); a lease whose
# seat is gone is given back on that cycle. A host that stops lapses on the drain's window, and
# another host may then take its work — after checking that the dead host's branch did not move
# after the lease lapsed. If it moved with work that has not landed, the items that OWN that
# branch are held for a person instead of built twice (GRPH-2677); a move whose PR is merged
# with an identical tree already landed, and is taken.

#: How often `keep` posts when nothing it holds changed, as a share of the lease window: three
#: posts fit in one window, so one missed post never lapses a live seat's lease.
KEEP_SHARE = 3

#: `keep` returns this when the declaration did not land. Distinct from a reply of None,
#: which still counts as a completed post for the throttle.
_UNREAD = object()


def _reservation_digest(summary: dict | None) -> tuple:
    """What makes a posted wait summary NEW, without the open elapsed (GRPH-2612).

    Seconds on an item that is still waiting change every cycle. Putting them in the
    throttle key would declare the host once a second. The item, whether it has been
    seated, the path, and how many waits that path has, are the change that matters.
    """
    if not isinstance(summary, dict) or summary.get("measured") is not True:
        return ()
    items = tuple(sorted(
        (str(row.get("item") or ""), bool(row.get("seated")))
        for row in summary.get("items") or []
        if isinstance(row, dict) and row.get("item")))
    paths = tuple(sorted(
        (str(row.get("path") or ""), int(row.get("waits") or 0))
        for row in summary.get("paths") or []
        if isinstance(row, dict) and row.get("path")
        and isinstance(row.get("waits"), int) and not isinstance(row.get("waits"), bool)))
    return (items, paths)


def _rate_digest(summary: dict | None) -> tuple:
    """What makes a posted GitHub budget NEW (GRPH-2633): the identity, its limit and the
    reset it waits on. `seen_at` is when the event was recorded, not a change of the wait.
    An expired hold leaves the summary, so the digest changes when the reset passes."""
    if not isinstance(summary, dict) or summary.get("measured") is not True:
        return ()
    ids = summary.get("identities")
    if not isinstance(ids, dict):
        return ()
    return tuple(sorted(
        (str(identity), str(row.get("limit") or ""), str(row.get("reset_at") or ""))
        for identity, row in ids.items() if isinstance(row, dict)))


def _worktree_head(child) -> str | None:
    """HEAD of the seat's worktree, the base included: the value a host taking this lease after
    a lapse compares the remote branch against. None when it cannot be read."""
    worktree = getattr(child, "worktree", None)
    if worktree is None:
        return None
    try:
        head = wt_mod._git(worktree, "rev-parse", "HEAD").strip()
    except Exception:  # noqa: BLE001 — unread is not a commit
        return None
    return head or None


def remote_tip(repo):
    """`(known, sha)` for a branch on this repo's remote: `sha` None when the branch is absent;
    `known` False when the remote could not be asked (an unread tip is not an unmoved one)."""
    def tip(branch: str) -> tuple[bool, str | None]:
        got = wt_mod.remote_name(repo, branch)
        if not got.known:
            return False, None
        return True, (got.sha if got.exists else None)
    return tip


def remote_behind(repo):
    """`(head, sha) -> bool | None` for `DrainLeases(behind=…)` (GRPH-3059): is the remote tip
    `sha` an ancestor of `head`, the last commit the lease holder reported? None when this
    clone lacks either commit, so the ancestry cannot be read here."""
    def behind(head: str, sha: str) -> bool | None:
        return wt_mod.reaches(repo, head, sha)
    return behind


def continue_at(repo):
    """`(branch, sha) -> str` for `DrainLeases(place=…)` (GRPH-3059): the commit this clone's
    local `branch` is at once it was asked to be at `sha`, "" when there is no such ref.

    Rework resumes the LOCAL branch when there is one. A clone whose ref is gone, or is older
    than the commit the takeover continues from, would resume without that commit. The ref is
    created or fast-forwarded only: one that holds other commits, or that a worktree has
    checked out, is left where it is, and the answer says where that is.
    """
    def place(branch: str, sha: str) -> str:
        ref = f"refs/heads/{branch}"
        want = wt_mod._commit_sha(repo, sha)
        if not want:
            remote = wt_mod.remote_for(repo)
            if remote:
                wt_mod._bounded_git(["git", "fetch", "--quiet", remote, branch], repo)
            want = wt_mod._commit_sha(repo, sha)
        old = wt_mod._commit_sha(repo, ref)
        if not want or old == want:
            return old
        if old and (not wt_mod.is_ancestor(repo, old, want)
                    or wt_mod.worktree_holding(repo, branch) is not None):
            return old
        # Compare-and-swap: all zeros means "only if the ref still does not exist".
        wt_mod._bounded_git(["git", "update-ref", ref, want, old or "0" * len(want)], repo)
        return wt_mod._commit_sha(repo, ref)
    return place


def merged_landed(repo):
    """`(branch, head) -> bool | None` for `DrainLeases(landed=…)` (GRPH-2677).

    True when the branch's PR is MERGED and the remote head's tree is exactly the merge
    commit's tree, or merging the head into the merge commit's first parent is clean and gives
    exactly that tree (main moved before the squash, GRPH-2989): the move carries nothing a
    person needs to look at, so a lapsed lease on it is taken, not held. False when the forge
    could be read and the PR is not merged, or the trees could be read and the head carries
    work the merge does not. None when any of it could not be read — an unread
    landing is not a landed one, and the hold stands.

    `head` is the last commit the lease holder reported: it tells this branch's PR apart from
    an older PR of a reused branch name (the `propose` lookup's own rule).
    """
    from . import propose as propose_mod

    def landed(branch: str, head: str | None) -> bool | None:
        pr, _line = propose_mod._existing_any(repo, branch, head=head or "")
        if not pr:
            return None
        if str(pr.get("state") or "").upper() != "MERGED":
            return False
        full, _err = propose_mod.view(repo, pr["url"])
        merge = propose_mod._merge_commit(full or {})
        if not merge:
            return None
        named = wt_mod.remote_name(repo, branch)
        if not named.known or not named.exists or not named.sha:
            return None
        remote = wt_mod.remote_for(repo)
        if not remote:
            return None
        # Both trees must be readable HERE: the tip was pushed by a host that may be gone,
        # and the merge commit landed on a trunk this clone may last have fetched before it.
        wt_mod._git(repo, "fetch", "--quiet", remote, branch, check=False)
        trunk = wt_mod.default_ref(repo, remote)
        if trunk:
            wt_mod.refresh_ref(repo, remote, trunk)
        tip_tree = wt_mod._git(repo, "rev-parse", "--verify", "--quiet",
                               f"{named.sha}^{{tree}}", check=False).strip()
        merge_tree = wt_mod._git(repo, "rev-parse", "--verify", "--quiet",
                                 f"{merge}^{{tree}}", check=False).strip()
        if not tip_tree or not merge_tree:
            return None
        if tip_tree == merge_tree:
            return True
        # Main may have moved between the head's last merge from trunk and the squash
        # (GRPH-2989): the trees then differ by other work that landed first. The head has
        # landed when merging it into the merge commit's first parent is clean and gives
        # exactly the merge commit's tree.
        parent = wt_mod._git(repo, "rev-parse", "--verify", "--quiet", f"{merge}^1",
                             check=False).strip()
        if not parent:
            return None
        proc = wt_mod._bounded_git(
            ["git", "merge-tree", "--write-tree", parent, named.sha], repo)
        if proc.returncode == 1:
            return False  # conflicts: the head carries work the merge does not
        if proc.returncode != 0:
            return None
        replayed = (proc.stdout.splitlines() or [""])[0].strip()
        if not replayed:
            return None
        return replayed == merge_tree

    return landed


def _probe(fn, repo):
    """What a capability probe returned, or None when it raised.

    An exception is not a capability, and it is not the previous answer: the
    caller must not keep a stale `gh` (GRPH-2598).
    """
    try:
        return fn(repo)
    except Exception:  # noqa: BLE001 — unread is not "has gh"
        return None


def measured_capabilities(repo, adapters=(), *, gh_probe=None, push_probe=None) -> list[str]:
    """Usable adapter names plus `gh` and/or `push`, measured now.

    A probe that returns False or None, or raises, does not add that name.
    Unread is not "has gh" (GRPH-2598).
    """
    names = {str(a).strip() for a in adapters or () if str(a or "").strip()}
    if _probe(gh_probe or wt_mod.gh_can_read_prs, repo) is True:
        names.add("gh")
    if _probe(push_probe or wt_mod.can_push, repo) is True:
        names.add("push")
    return sorted(names)


class CapabilityCache:
    """`gh` / `push` for one until process, re-measured at most every `interval`.

    Adapter names are joined on each read, so a change of adapter does not wait
    on the probe. A probe that raises replaces the cached extras: the last True
    is not kept, with one exception (GRPH-3143). While the REST budget is held the
    probe is not asked, so its None says nothing about the login: a `gh` confirmed
    earlier in this run, and not refused since, stays declared until the reset.
    """

    def __init__(self, repo, *, interval: float = 50.0, clock=time.monotonic,
                 gh_probe=None, push_probe=None):
        self.repo = repo
        self.interval = interval
        self.clock = clock
        self.gh_probe = gh_probe
        self.push_probe = push_probe
        self.probed = False
        self._at = -1e9
        self._extras: list[str] = []
        self._known = False
        # Last `can_push` result. None is unread, which is not "cannot push".
        self.push: bool | None = None
        # The last DECIDED `gh` reading, and the count of refused logins when it was taken.
        self._gh: bool | None = None
        self._losses = 0
        #: Why `gh` could not be read at the last measurement; "" when it was read, or when
        #: the last reading that was decided is "no". The merger says it in place of
        #: "lacks gh", which is only true of a host that has none. None is not measured yet.
        self.gh_unread: str | None = None

    def _gh_now(self) -> bool:
        """Whether this host declares `gh`, and why it could not be read when it was not."""
        gh = _probe(self.gh_probe or wt_mod.gh_can_read_prs, self.repo)
        self.gh_unread = ""
        losses = github_budget.auth_losses()
        if gh is not None:
            self._gh, self._losses = gh, losses
            return gh is True
        if self._gh is True and self._losses != losses:
            self._gh = False  # another `gh` call was refused the login since
        if self._gh is False or not propose_mod.find():
            return False
        held = wt_mod.gh_hold(self.repo, limit="rest")
        self.gh_unread = "this host's gh login could not be read" + (f": {held}" if held else "")
        return self._gh is True and bool(held)

    def current(self, adapters=()) -> list[str]:
        self.probed = False
        moment = self.clock()
        if not self._known or moment - self._at >= self.interval:
            gh = self._gh_now()
            push = _probe(self.push_probe or wt_mod.can_push, self.repo)
            self.push = push
            extras: list[str] = []
            if gh:
                extras.append("gh")
            if push is True:
                extras.append("push")
            self._extras = extras
            self._at = moment
            self._known = True
            self.probed = True
        names = {str(a).strip() for a in adapters or () if str(a or "").strip()}
        names.update(self._extras)
        return sorted(names)


class DrainLeases:
    """This host's cluster leases on one drain record (GRPH-2411).

    `held` maps the seed a cluster was seated under to the items leased with it. `client` is the
    supervisor's Graphban client (`post_cluster_lease`, `post_drain_host`); `tip(branch)` is how
    a moved branch is read (`remote_tip(repo)`), injectable so the decision is tested without git.
    `landed(branch, head)` is how a moved branch whose work already landed is read
    (`merged_landed(repo)`, GRPH-2677/2989): its PR merged and the head's work in the merge commit.
    `behind(head, sha)` is how a remote tip older than the reported head is told from a moved one
    (`remote_behind(repo)`), and `place(branch, sha)` puts the local branch at the commit the
    rework continues from (`continue_at(repo)`, both GRPH-3059).
    Every failure to reach the server fails CLOSED: a cluster whose lease was not granted is
    never seated, an unread remote tip never takes a lapsed lease, and an unread landing is
    not a landed one — the hold stands.
    """

    def __init__(self, client, *, drain: str, agent_id: str, host: str, tip,
                 clock=time.monotonic, state_dir=None, scopes: list[str] | None = None,
                 landed=None, behind=None, place=None):
        self.client = client
        self.drain = drain
        self.agent_id = agent_id
        self.host = host
        self.tip = tip
        self.landed_probe = landed
        self.behind_probe = behind
        self.place = place
        self.clock = clock
        # Where this machine's host id is saved (GRPH-2596). None keeps the id in memory
        # only, so a unit test that never passes a directory does not write ~/.config.
        self.state_dir = state_dir
        self._host_id: str | None = None
        self._host_proof: str | None = None
        self._host_proof_read = False
        # Set when the server refused the id twice in one declaration. Seating waits
        # until a later declaration is accepted.
        self.id_blocked = False
        # GRPH-2594. The scopes this host may seat. None seats the whole record.
        self.scopes = [s for s in (scopes or []) if s] or None
        self.held: dict[str, list[str]] = {}
        #: GRPH-2599. The last explicit capability list this host posted. None has
        #: not been measured, and is not "lacks push".
        self.capabilities: list[str] | None = None
        self.lease_seconds = 150
        self._kept_at = 0.0
        self._kept_key: tuple | None = None
        self._said: dict[str, str] = {}
        #: The remote tip `moved` last read per branch (GRPH-2990).
        self._tips: dict[str, str | None] = {}
        #: Why the last `acquire` got no answer; "" when it got one (GRPH-2816).
        self.unread = ""

    def _say(self, key: str, event: str, detail: str, **kw) -> None:
        """Once per change per key: the loop polls every second (the GRPH-817 rule)."""
        if self._said.get(key) == detail:
            return
        self._said[key] = detail
        observe.emit(event, detail=detail, **kw)

    def _ask(self, items: list[str], **kw) -> dict | None:
        try:
            limited = {"scopes": list(self.scopes)} if self.scopes else {}
            got = self.client.post_cluster_lease(agent_id=self.agent_id, drain=self.drain,
                                                 items=items, host=self.host, **limited, **kw)
        except Exception as exc:  # noqa: BLE001 — unread is not granted
            # GRPH-2816. No status is no answer; a 4xx is one, and repeats for ever.
            self.unread = str(exc) if getattr(exc, "status", None) is None else ""
            self._say("unread", "cluster_lease_unread",
                      f"cluster lease on drain {self.drain!r} not read ({exc}); "
                      "seating nothing until it answers")
            return None
        self.unread = ""
        self._said.pop("unread", None)
        return got if isinstance(got, dict) else None

    def moved(self, branch: str, head: str | None) -> bool | None:
        """Did the dead host's `branch` move past `head`, the last commit it reported? None
        when the remote could not be read. A branch absent from the remote moved nowhere. A
        branch present with no reported head cannot be compared, so it counts as moved: a
        person looks at it rather than a second seat rebuilding what may be there."""
        try:
            known, sha = self.tip(branch)
        except Exception:  # noqa: BLE001 — an unread tip is not an unmoved one
            return None
        if not known:
            return None
        self._tips[branch] = sha
        if sha is None:
            return False
        if not head:
            return True
        return not _same_commit(sha, head)

    def behind(self, branch: str, head: str | None) -> bool | None:
        """Whether the tip `moved` just read is an ancestor of `head` (GRPH-3059): the dead host
        reported a commit it never pushed, so the remote carries nothing new. None when the
        ancestry cannot be read — no probe, one that raised, or a commit this clone lacks. An
        unread ancestry is not an ancestor."""
        sha = self._tips.get(branch)
        if self.behind_probe is None or not sha or not head:
            return None
        try:
            got = self.behind_probe(head, sha)
        except Exception:  # noqa: BLE001 — an unread ancestry is not an ancestor
            return None
        return got if isinstance(got, bool) else None

    def _placed(self, branch: str, sha: str) -> str:
        """Put the local branch where the takeover continues from, and say where it is."""
        if self.place is None:
            return ""
        try:
            at = self.place(branch, sha)
        except Exception as exc:  # noqa: BLE001 — the lease is granted either way
            return f"; local {branch} could not be put at {sha[:12]} ({exc})"
        if at and _same_commit(at, sha):
            return f"; rework continues from {at[:12]}"
        return (f"; local {branch} is left at {at[:12]}, not {sha[:12]}" if at
                else f"; {sha[:12]} could not be read into this clone")

    def known_tip(self, branch: str, commits) -> str | None:
        """The branch tip `moved` just read when it is one of `commits` — what gbfleet recorded
        on the item that owns the branch (GRPH-2990) — else None. A lease that lapsed while
        the same drain's child kept building and pushing moves the branch only to commits the
        ledger already knows; that move is the item's own work, not a stranger's push."""
        sha = self._tips.get(branch)
        if not sha:
            return None
        for c in commits or ():
            if isinstance(c, str) and _same_commit(sha, c):
                return sha
        return None

    def landed(self, branch: str, head: str | None) -> bool | None:
        """Whether a moved branch's work already landed (GRPH-2677): its PR merged and the
        branch head's tree identical to the merge commit's, so the move carries nothing a
        person needs to look at. None when it cannot be read — no probe, a probe that raised,
        or an answer that is not a verdict. An unread landing is not a landed one."""
        if self.landed_probe is None:
            return None
        try:
            got = self.landed_probe(branch, head)
        except Exception:  # noqa: BLE001 — an unread landing is not a landed one
            return None
        return got if isinstance(got, bool) else None

    def note_capabilities(self, capabilities: list[str] | None) -> None:
        """Remember an explicit list. None does not clear one already posted."""
        if capabilities is None:
            return
        self.capabilities = list(capabilities)

    def acquire(self, seed: str, items: list[str]) -> bool:
        """Lease the cluster `items` (seated under `seed`) for this host. True when granted."""
        self.unread = ""
        if self.id_blocked:
            return False
        # GRPH-2599. The call. An explicit list without `push` seats nothing,
        # and says so once. NULL (not yet stamped) still asks.
        caps = self.capabilities
        if isinstance(caps, list) and "push" not in caps:
            self._say("no-push", "seating",
                      f"drain {self.drain!r}: this host has no push; seating nothing")
            return False
        items = sorted({i for i in items if i})
        if not items:
            return False
        if seed in self.held and set(items) <= set(self.held[seed]):
            return True
        got = self._ask(items)
        if got is None:
            return False
        if "lacks push" in str(got.get("reason") or ""):
            self._say("no-push", "seating",
                      f"drain {self.drain!r}: this host has no push; seating nothing")
            return False
        if got.get("granted"):
            self.held[seed] = items
            return True
        holders = sorted({str(h.get("host") or h.get("agent_id") or "?")
                          for h in got.get("held_by") or [] if isinstance(h, dict)})
        if holders:
            self._say(f"held:{seed}", "cluster_leased_elsewhere",
                      f"{seed}: its cluster is leased by host {', '.join(holders)}; "
                      "not seated here", item=seed)
            return False
        lapsed = [x for x in got.get("lapsed") or [] if isinstance(x, dict)]
        if not lapsed:
            return False
        branches = sorted({(str(x.get("branch") or ""), x.get("head") or None,
                            str(x.get("host") or "another host"),
                            str(x.get("lapsed_at") or "")) for x in lapsed})
        # GRPH-2990. The commits gbfleet recorded on the items that own each branch.
        recorded: dict[str, set[str]] = {}
        for x in lapsed:
            recorded.setdefault(str(x.get("branch") or ""), set()).update(
                str(c) for c in x.get("known_commits") or [] if c)
        landed_branches: list[str] = []
        own_branches: list[tuple[str, str]] = []
        behind_branches: list[tuple[str, str]] = []
        notes = []
        for branch, head, host, lapsed_at in branches:
            moved = self.moved(branch, head)
            if moved is None:
                self._say(f"lapsed:{seed}", "cluster_lapse_unchecked",
                          f"{seed}: host {host}'s lease lapsed, and its branch {branch} could "
                          "not be read on the remote; not taken until it can be", item=seed)
                return False
            if moved:
                # GRPH-3059. The holder died before it pushed: the remote is at an older
                # commit of the same branch. Nothing was pushed, so nobody has to look.
                if head and self.behind(branch, head) is True:
                    if (branch, head) not in behind_branches:
                        behind_branches.append((branch, head))
                    self._say(f"behind:{seed}:{branch}", "cluster_lapse_remote_behind",
                              f"{seed}: host {host}'s lease lapsed, and its branch {branch} on "
                              f"the remote, at {self._tips[branch][:12]}, is behind the "
                              f"reported head {head[:12]}; nothing was pushed since", item=seed)
                    continue
                # GRPH-2990. A tip the ledger recorded as this item's own commit is known
                # work: the lease lapsed while its child kept building. Taken over, from it.
                own = self.known_tip(branch, recorded.get(branch))
                if own:
                    if (branch, own) not in own_branches:
                        own_branches.append((branch, own))
                    self._say(f"own:{seed}:{branch}", "cluster_lapse_own_commits",
                              f"{seed}: host {host}'s branch {branch} moved after its cluster "
                              f"lease lapsed, to {own[:12]}, a commit gbfleet recorded on the "
                              "item; taken over from that tip", item=seed)
                    continue
                # GRPH-2677. A move whose work already landed — the branch's PR merged and
                # the head's tree the merge commit's — carries nothing a person must look at.
                if self.landed(branch, head) is True:
                    if branch not in landed_branches:
                        landed_branches.append(branch)
                    self._say(f"landed:{seed}:{branch}", "cluster_lapse_landed",
                              f"{seed}: host {host}'s branch {branch} moved after its cluster "
                              "lease lapsed, but its PR is merged and the head's tree is the "
                              "merge commit's; the work already landed", item=seed)
                    continue
                reason = (f"host {host}'s branch {branch} moved after its cluster lease lapsed "
                          f"at {lapsed_at} (last reported {head or 'no commit'}); look at that "
                          "branch before this work is built again")
                # Even a single requested row can carry a sibling's branch (GRPH-3452).
                # Only an explicit ownership verdict lets us continue past this move.
                held = self._ask(items, hold=True, reason=reason, branch=branch)
                if (held and held.get("unowned") is True and held.get("held") is False
                        and not held.get("held_by") and not held.get("blocked")):
                    notes.append(f"the moved branch {branch} belongs to another item")
                    continue
                if held is not None and held.get("held"):
                    observe.emit("cluster_held_for_person", item=seed,
                                 detail=f"{seed}: held for a person: {reason}")
                return False
        took = self._ask(items, takeover=True)
        if took is not None and took.get("granted"):
            self.held[seed] = items
            if landed_branches:
                notes.append(f"the moved branch {', '.join(landed_branches)} already landed "
                             "(PR merged, identical tree)")
            if own_branches:
                notes.append("the branch moved only to its own recorded commit "
                             + ", ".join(f"{b} at {sha[:12]}" for b, sha in own_branches))
            if behind_branches:
                notes.append("the remote is behind the reported head "
                             + ", ".join(f"{b} at {sha[:12]}" for b, sha in behind_branches))
            placed = "".join(self._placed(b, sha) for b, sha in own_branches + behind_branches)
            branch_note = "; ".join(notes) or "its branch did not move"
            observe.emit("cluster_taken_over", item=seed,
                         detail=f"{seed}: host {branches[0][2]}'s cluster lease lapsed and "
                                f"{branch_note}; this host builds it{placed}")
            return True
        return False

    def foreign(self, leases) -> dict[str, dict]:
        """Item -> `{"host", "free_in"}` for every live lease on the drain record that is not
        this host's (what `scheduler.hold_leased` holds)."""
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        out: dict[str, dict] = {}
        for row in leases or []:
            if not (isinstance(row, dict) and row.get("live") and row.get("item")):
                continue
            if row.get("agent_id") == self.agent_id:
                continue
            free_in = None
            try:
                expires = datetime.fromisoformat(str(row.get("expires_at")))
                if expires.tzinfo is None:
                    expires = expires.replace(tzinfo=timezone.utc)
                free_in = max(0, int((expires - now).total_seconds()))
            except (TypeError, ValueError):
                pass
            out[str(row["item"])] = {"host": row.get("host") or "another host",
                                     "free_in": free_in}
        return out

    def keep(self, live, owners: dict, *, capacity: int | None, adapters, force: bool = False,
             now: float | None = None, reservation_waits: dict | None = None,
             capabilities: list | None = None, push_absent: bool = False) -> dict | None:
        """Declare this host and renew the leases its live seats still build.

        A seed whose seat is no longer running is dropped here, so its cluster is given back on
        this post. Posts when what it keeps changed, or a third of the lease window has passed.
        `capabilities` (measured `gh` / `push` plus the adapter names) is sent when given, and
        a change of it posts even inside the window. None omits the field, so a caller that
        does not measure leaves the stored list alone. Returns the server's reply, or None
        when nothing was posted or it did not land."""
        moment = self.clock() if now is None else now
        # Unread push does not arm the seating gate. A list that contains `push`,
        # or a probe that returned false (`push_absent`), does.
        if capabilities is not None and (push_absent or "push" in capabilities):
            self.note_capabilities(capabilities)
        running = [c for c in live if getattr(c, "running", False)]
        by_item: dict[str, dict] = {}
        dropped = False
        for seed in list(self.held):
            child = owners.get(seed)
            if child is None or not getattr(child, "running", False):
                # Given back on THIS post: a finished seat's cluster is free now, not after
                # the window — so a drop always posts, whatever the throttle says.
                self.held.pop(seed, None)
                dropped = True
                continue
            head = _worktree_head(child)
            held = self.held[seed]
            for item in held:
                # GRPH-3452. The child builds `seed` on its branch; the rest of the cluster is
                # only kept from other hosts. A row naming the branch says "this item's work is
                # on it", and a lapsed one is checked, or held for a person, on that word. So
                # only the seated item's row carries the branch and head.
                if item == seed or seed not in held:
                    row = {"item": item, "branch": getattr(child, "branch", None) or None}
                    if head:
                        row["head"] = head
                    by_item[item] = row
                else:
                    # Two seeds can hold one cluster. The seat's own row is the one posted.
                    by_item.setdefault(item, {"item": item, "branch": None})
        rows = list(by_item.values())
        # GRPH-2612. The page reads the posted summary. Open elapsed changes every cycle,
        # so the throttle key names items and path counts, not the seconds.
        posted = reservation_waits
        if posted is None:
            from .until_delegate import _reservation_waits
            measured = _reservation_waits.summary()
            if measured.get("measured") is True:
                posted = measured
        # GRPH-2633. The GitHub budget this host's gate holds. The page reads the posted
        # summary, and another host serving the record seeds its own gate from it. An
        # empty identity list is "looked, and no limit holds this host", not "nobody looked".
        from . import github_rate
        rate_posted = github_rate.summary()
        cap_part = tuple(capabilities) if capabilities is not None else None
        key = (tuple(sorted((r["item"], r.get("branch") or "", r.get("head") or "")
                            for r in rows)), len(running), capacity,
               _reservation_digest(posted), _rate_digest(rate_posted), cap_part)
        interval = max(5.0, self.lease_seconds / KEEP_SHARE)
        if (not force and not dropped and key == self._kept_key
                and moment - self._kept_at < interval):
            return None
        names = sorted({str(a) for a in adapters or () if a})
        got = self._declare(capacity=capacity, names=names, seats=len(running), rows=rows,
                            reservation_waits=posted, github_rate_limits=rate_posted,
                            capabilities=capabilities)
        if got is _UNREAD:
            return None
        self._kept_at = moment
        self._kept_key = key
        return got

    def _token(self) -> str:
        """This machine's host id: the saved one, or a new one the first time."""
        if self._host_id:
            return self._host_id
        if self.state_dir is not None:
            self._host_id = host_id_mod.load_or_create(self.state_dir)
        else:
            self._host_id = host_id_mod.new_id()
        return self._host_id

    def _proof(self) -> str | None:
        """The secret saved beside the host id, read once. None when this host has none yet."""
        if self._host_proof_read:
            return self._host_proof
        self._host_proof_read = True
        if self.state_dir is not None:
            self._host_proof = host_id_mod.read_proof(self.state_dir)
        return self._host_proof

    def _remember_proof(self, got: dict) -> None:
        """Keep the secret the server just issued. A missed write is said once; the next
        accepted declaration returns the same secret until it rotates, and this retries."""
        proof = got.get("host_proof")
        if not isinstance(proof, str) or not proof:
            return
        self._host_proof = proof
        self._host_proof_read = True
        if self.state_dir is None:
            return
        try:
            host_id_mod.save_proof(self.state_dir, proof)
        except OSError as exc:
            self._say("keep", "host_proof_unwritable",
                      f"drain {self.drain!r}: the host proof could not be saved ({exc})")

    def _post_host(self, *, capacity, names, seats, rows, reservation_waits=None,
                   github_rate_limits=None, capabilities=None) -> dict:
        proof = self._proof()
        extra = {"host_proof": proof} if proof else {}
        if reservation_waits is not None:
            extra["reservation_waits"] = reservation_waits
        if github_rate_limits is not None:
            extra["github_rate_limits"] = github_rate_limits
        if capabilities is not None:
            extra["capabilities"] = list(capabilities)
        if self.scopes:
            extra["scopes"] = list(self.scopes)
        return self.client.post_drain_host(
            agent_id=self.agent_id, drain=self.drain, host=self.host, capacity=capacity,
            adapters=names, seats=seats, keep=rows, host_id=self._token(),
            **extra)

    def _take_reply(self, got) -> dict | None:
        """Record the window and any leases this host lost. A non-dict did not land."""
        if not isinstance(got, dict):
            return None
        seconds = got.get("lease_seconds")
        if isinstance(seconds, int) and seconds > 0:
            self.lease_seconds = seconds
        for item in got.get("lost") or []:
            for seed, items in list(self.held.items()):
                if item in items:
                    observe.emit("cluster_lease_lost", item=seed,
                                 detail=f"{seed}: another host took {item} after this "
                                        "host's lease on it lapsed")
                    items.remove(item)
                    if not items:
                        self.held.pop(seed, None)
        return got

    def _declare(self, *, capacity, names, seats, rows, reservation_waits=None,
                 github_rate_limits=None, capabilities=None):
        """Post this host. `accepted: false` draws one new id and posts that once.

        A second refusal sets `id_blocked` and returns the refusal. An exception is not
        a refusal: it posts nothing further and seats on the next poll, as an unread
        declaration always has. Returns `_UNREAD` when the post did not land, else the
        reply dict or None when the body was not a dict.
        """
        try:
            got = self._post_host(capacity=capacity, names=names, seats=seats, rows=rows,
                                  reservation_waits=reservation_waits,
                                  github_rate_limits=github_rate_limits,
                                  capabilities=capabilities)
        except Exception as exc:  # noqa: BLE001 — a missed beat is not a dead host
            self._say("keep", "drain_host_unread",
                      f"drain {self.drain!r}: host declaration not recorded ({exc})")
            return _UNREAD
        self._said.pop("keep", None)
        landed = self._take_reply(got)
        if landed is None:
            return None
        if landed.get("accepted") is not False:
            # Missing `accepted` is a server from before this field: the post landed.
            self._remember_proof(landed)
            self.id_blocked = False
            return landed
        try:
            self._host_id = host_id_mod.replace(self.state_dir)
            # The secret belonged to the id just refused. The new id must not send it.
            self._host_proof = None
            self._host_proof_read = True
            if self.state_dir is not None:
                host_id_mod.clear_proof(self.state_dir)
        except OSError as exc:
            self.id_blocked = True
            self._say("keep", "host_id_unwritable",
                      f"drain {self.drain!r}: a new host id could not be saved ({exc}); "
                      "seating nothing until it can")
            return landed
        try:
            again = self._post_host(capacity=capacity, names=names, seats=seats, rows=rows,
                                    reservation_waits=reservation_waits,
                                    github_rate_limits=github_rate_limits,
                                    capabilities=capabilities)
        except Exception as exc:  # noqa: BLE001 — unread is not a second refusal
            self._say("keep", "drain_host_unread",
                      f"drain {self.drain!r}: host declaration not recorded ({exc})")
            return _UNREAD
        self._said.pop("keep", None)
        landed = self._take_reply(again)
        if landed is None:
            return None
        if landed.get("accepted") is False:
            self.id_blocked = True
            self._say("keep", "host_id_refused",
                      f"drain {self.drain!r}: host id refused twice; seating nothing "
                      "until the next declaration")
            return landed
        self._remember_proof(landed)
        self.id_blocked = False
        return landed
