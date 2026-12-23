"""What a wave spent, and the budget that ends it (GRPH-834).

Reported as O7: *"Items resolve to `claude:opus` whenever the brief says frontier, and several
did. A budget concept exists server-side — `gban fleet` preserves exit code 55 — but `until`
has no budget flag and its terminal JSON reports no spend. For unattended operation that is the
number an operator most needs and least has."*

**In tokens, not currency, and that is a decision rather than a shortcut.** PRD-41 §7 already
defines the unit of cost for this system as tokens-to-sign-off. A dollar figure would need a
price table per vendor and model, which goes stale silently — and a stale price is worse than
no price, because it is a number an operator will act on. Tokens are what the vendors actually
report and what this package can actually count.

**Two totals, never one.** A child whose vendor prints no result record contributes nothing
here, and that is not zero. `412k tokens` reads as a wave's total; it is not the total if four
of six children were never counted, and a summary that could not say so would understate every
mixed-adapter wave by however much the silent half cost. So the summary carries `reported` and
`unreported` counts beside the numbers, and the budget is only ever compared against what was
actually measured.

Which is also why `--budget` refuses an adapter that reports nothing: see
`gbfleet.adapters.reports_tokens`. A budget that can never be exceeded never fires.
"""
from __future__ import annotations


def totals(spend: dict[str, dict], spawned: int) -> dict:
    """The wave summary's `spend` block.

    `spawned` is passed in rather than derived from `spend`, because the gap between them IS
    the answer: a wave that started six children and has two records did not spend what those
    two records say.
    """
    rows = list(spend.values())
    tokens_in = sum(int(r.get("tokens_in") or 0) for r in rows)
    tokens_out = sum(int(r.get("tokens_out") or 0) for r in rows)
    return {
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "tokens": tokens_in + tokens_out,
        # The honest headline. Without these two the number above reads as the wave's cost.
        "reported": len(rows),
        "unreported": max(0, spawned - len(rows)),
        "by_child": [
            {"branch": branch, "adapter": row.get("adapter", ""),
             "tokens_in": row.get("tokens_in"), "tokens_out": row.get("tokens_out"),
             "turns_used": row.get("turns_used")}
            for branch, row in sorted(spend.items())
        ],
    }


def spent(spend: dict[str, dict]) -> int:
    """Tokens measured so far. What a budget is compared against, and nothing else.

    Deliberately not an estimate that fills in for the children that said nothing. Guessing
    what an unreported child cost would make the budget fire on invented numbers, which is a
    worse failure than not firing: the wave ends and the operator cannot tell why.
    """
    return sum(int(r.get("tokens_in") or 0) + int(r.get("tokens_out") or 0)
               for r in spend.values())


def over(spend: dict[str, dict], budget: int | None) -> str:
    """The sentence to end a wave on, or "" while it is still within budget.

    Names the measured total AND how many children were not counted, because "over budget at
    equal to or above the cap" is a claim the operator will check, and it is only true of the
    children that reported.
    """
    if not budget:
        return ""
    used = spent(spend)
    if used < budget:
        return ""
    return (f"budget {budget} tokens reached: {used} measured across {len(spend)} child(ren) "
            "that reported. Not spawning further")


# ---- the standing watcher's daily cap (GRPH-P115 D2, GRPH-2288) --------------------------------
#
# One cap per watcher, in tokens, over a rolling 24 hours. The window is read from the server's
# attempt records for the children THIS watcher started (`GET /api/fleet/watcher-attempts`),
# because the box keeps no timestamped spend history. A running child has no record yet, so it
# counts once it exits. A finished child with no token report is spend UNKNOWN, not zero: by
# default the watcher warns once per attempt, counts it as 0 toward the cap and keeps starting
# work (GRPH-2713 — one silent child must not stop every PRD on the watcher). `--strict-spend`
# opts into the old hold: every unreported attempt in the window blocks the next start until a
# person clears them. The notice names all of them; one `clear-spend` call clears all of them
# (GRPH-2737 — naming only the first taught them one per cycle).

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

WINDOW = timedelta(hours=24)
_CLEARED = "cap-cleared.json"
#: Attempts the watcher has already warned about (default mode). On disk like `_CLEARED`, so a
#: restart or a pause repeats nothing; pruned to the window, so it does not grow without bound.
_NOTIFIED = "cap-notified.json"


def _when(row: dict) -> datetime:
    got = datetime.fromisoformat(str(row["reported_at"]).replace("Z", "+00:00"))
    return got if got.tzinfo else got.replace(tzinfo=timezone.utc)


def _tokens(row: dict) -> int | None:
    """None when the child reported neither count; the sum otherwise."""
    if row.get("tokens_in") is None and row.get("tokens_out") is None:
        return None
    return int(row.get("tokens_in") or 0) + int(row.get("tokens_out") or 0)


def cleared(directory: Path) -> set[str]:
    try:
        return set(json.loads((directory / _CLEARED).read_text()))
    except (OSError, ValueError):
        return set()


def clear_unreported(directory: Path, *attempt_ids: str) -> list[str]:
    """A person's act: stop these unreported children blocking this watcher's starts
    (`--strict-spend`), and silence their unknown-spend warnings either way.

    Every id is written in one go. Clearing them one call at a time is how a window of N
    looked like N new failures, a cycle apart (GRPH-2737). Blanks and duplicates are dropped.
    An empty call writes nothing: clearing nobody must not rewrite the file, and must not
    read as a cleared window. Returns the ids recorded this call, in the order given."""
    ids: list[str] = []
    seen: set[str] = set()
    for raw in attempt_ids:
        one = str(raw).strip()
        if one and one not in seen:
            seen.add(one)
            ids.append(one)
    if not ids:
        return []
    directory.mkdir(parents=True, exist_ok=True)
    (directory / _CLEARED).write_text(json.dumps(sorted(cleared(directory) | seen)))
    return ids


def notified(directory: Path) -> set[str]:
    """The unreported attempts this watcher has already warned about (default mode)."""
    try:
        return set(json.loads((directory / _NOTIFIED).read_text()))
    except (OSError, ValueError):
        return set()


def _record_notified(directory: Path, attempts: set[str]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / _NOTIFIED).write_text(json.dumps(sorted(attempts)))


#: How many attempt ids a strict-hold notice spells out. The rest are a count: the notice
#: still says how many there are, and the condition key still names every id, so clearing one
#: is a new notice rather than the same sentence with a different first row (GRPH-2737).
_NOTICE_IDS = 8


def _in_window(rows: list[dict], now: datetime) -> list[dict]:
    return [r for r in rows if now - WINDOW < _when(r) <= now]


def _unknown(row: dict, skip: set[str]) -> bool:
    return row["id"] not in skip and _tokens(row) is None


def unreported_attempts(rows: list[dict], *, now: datetime,
                        skip: set[str] = frozenset()) -> list[dict]:
    """Every attempt in the window with no token report and not cleared.

    `[{"attempt", "item", "reported_at"}]`, oldest first. An empty list means the window was
    read and none qualify. A row with no id, or a `reported_at` that is not a timestamp, raises:
    dropping it would list a shorter window than the one the hold is enforcing, and a person
    would clear what they were shown."""
    found = []
    for row in _in_window(rows, now):
        if not isinstance(row, dict) or "id" not in row:
            raise ValueError("an attempt row had no id")
        if _unknown(row, skip):
            found.append({"attempt": row["id"], "item": row.get("item_id"),
                          "reported_at": row.get("reported_at")})
    found.sort(key=lambda u: str(u["reported_at"] or ""))
    return found


def format_unreported(found: list[dict], *, name: str) -> str:
    """The lines `clear-spend --list` prints. Zero is a count, not a blank: a blank reads as
    a window nobody looked at."""
    n = len(found)
    if n == 0:
        return "0 unreported attempts in the last 24 hours"
    noun = "attempt" if n == 1 else "attempts"
    lines = [f"{n} unreported {noun} in the last 24 hours:"]
    for u in found:
        lines.append(f"  {u['attempt']}  {u.get('item') or '-'}  {u.get('reported_at') or '-'}")
    ids = " ".join(str(u["attempt"]) for u in found)
    lines.append(f"clear them with: gbfleet service clear-spend --name {name} {ids}")
    return "\n".join(lines)


def _strict_hold(rows: list[dict]) -> tuple[str, str]:
    """The block reason and its condition key for every unreported row in the window.

    One row keeps the sentence the hold has always posted. Several name the count and each
    id (the first `_NOTICE_IDS`, then how many are left). The key is every id, sorted, so the
    same set posts once and a different set posts again."""
    named = [{"attempt": r["id"], "item": r.get("item_id")} for r in rows]
    key = "unreported:" + ",".join(sorted(u["attempt"] for u in named))
    if len(named) == 1:
        u = named[0]
        who = u["item"] or u["attempt"]
        text = (f"child {who} (attempt {u['attempt']}) finished with no token report, so "
                "the spend cannot be known. Not starting new work until a person clears it")
        return text, key
    shown, rest = named[:_NOTICE_IDS], named[_NOTICE_IDS:]
    listing = ", ".join(f"{u['item'] or u['attempt']} (attempt {u['attempt']})" for u in shown)
    if rest:
        listing += f", and {len(rest)} more"
    text = (f"{len(named)} children finished with no token report, so the spend cannot be "
            f"known: {listing}. Not starting new work until a person clears them")
    return text, key


def binding(deployment, org, own) -> tuple[int | None, str]:
    """The lowest stated ceiling and which one it is (GRPH-2746).

    `(None, "")` when deployment, org and `--cap` are all unstated: that is no spend
    ceiling, and it is a reading of the three values, not of a missing read. A caller
    that could not read the server limits must not call this with Nones it invented.
    `0` is a ceiling that stops, the same as a drain's. A bool is not an int here.
    """
    stated: list[tuple[int, str]] = []
    for value, name, floor in ((deployment, "deployment", 0), (org, "org", 0), (own, "--cap", 1)):
        if isinstance(value, bool) or not isinstance(value, int) or value < floor:
            continue
        stated.append((value, name))
    if not stated:
        return None, ""
    return min(stated)


def assess(rows: list[dict], cap: int | None, *, now: datetime, skip: set[str] = frozenset(),
           strict: bool = False, source: str = "") -> dict:
    """`{"blocked": reason|"", "key": str, "spent": int, "unknown": [rows]}` for the window.

    `key` names the condition so a notice is posted once per condition, not once per cycle.
    At the cap the key is `cap:<N>`. Past it the overage is part of the key (`cap:<N>:<over>`),
    so a child that was started under the limit — or an org limit lowered while that child
    still runs — and that then pushes the window further over posts a notice stating the new
    amount, without a new start (GRPH-2748). The same amount still posts once.
    `unknown` names every attempt in the window that reported no tokens (`{"attempt", "item"}`,
    a cleared one excluded): spend that cannot be known, never folded in as a measured zero.

    By default an unknown spend does not block — it counts as 0 toward the cap and the caller
    warns (GRPH-2713). `strict` is the owner's opt-in (`--strict-spend`): every unreported
    attempt in the window blocks the next start until a person clears them. The reason names
    how many and lists each id (GRPH-2737); it used to stop at the first row, so the rest
    surfaced one per cycle.
    """
    inside = _in_window(rows, now)
    unknown_rows = [r for r in inside if _unknown(r, skip)]
    unknown = [{"attempt": r["id"], "item": r.get("item_id")} for r in unknown_rows]
    if strict and unknown_rows:
        text, key = _strict_hold(unknown_rows)
        return {"blocked": text, "key": key, "spent": 0, "unknown": unknown}
    counted = sorted((_when(r), _tokens(r) or 0) for r in inside)
    used = sum(t for _, t in counted)
    # No ceiling: the window was still read, so a caller can say what was spent, and
    # nothing is blocked on the total. `strict` already returned above when an
    # unreported attempt holds the start.
    if cap is None or used < cap:
        return {"blocked": "", "key": "", "spent": used, "unknown": unknown}
    # Room opens when enough of the oldest spend leaves the window to drop below the cap.
    running, opens = used, None
    for at, tokens in counted:
        running -= tokens
        if running < cap:
            opens = at + WINDOW
            break
    if opens:
        # Rounded UP to the next minute: never a time earlier than the real one.
        if opens.second or opens.microsecond:
            opens = opens.replace(second=0, microsecond=0) + timedelta(minutes=1)
        when = opens.isoformat(timespec="minutes")
    else:
        when = "unknown"
    over = used - cap
    spent_bit = f"{used} spent" + (f", {over} over" if over else "")
    who = f"; the {source} limit binds" if source else ""
    # Exactly at the cap keeps `cap:<N>`, so a pause while the total is unchanged posts
    # nothing. Past the cap the overage is the condition: the posted notice has to name
    # the current amount when a running child, or a limit the org lowered under that
    # child, pushes the window further over without a new start (GRPH-2748).
    key = f"cap:{cap}" if over <= 0 else f"cap:{cap}:{over}"
    return {"blocked": (f"spend cap {cap} tokens per 24 hours reached ({spent_bit}{who}). Not "
                        f"starting new work; running children finish. Room opens at {when}"),
            "key": key, "spent": used, "unknown": unknown}


def due(latest: dict | None, condition: str) -> bool:
    """Whether a notice for `condition` is due, read from the watcher's latest notice on the
    server (GRPH-2289) rather than from anything this process remembers.

    Due when the watcher never posted one, when the last one was about another condition, or
    when it has made a start since: one notice per stretch over the cap. A pause and unpause
    while still over the cap is none of these, so it posts nothing.
    """
    if not latest or not latest.get("condition"):
        return True
    return latest.get("condition") != condition or bool(latest.get("started_since"))


def _warn_unknown(unknown: list[dict], directory: Path,
                  post: Callable[[str, str], None],
                  notice: Callable[[str], None],
                  log: Callable[[str], None]) -> None:
    """One notice per unreported attempt, once, and the pass's count of them (GRPH-2713).

    The server keeps only the watcher's LATEST notice, so it cannot say which attempts were
    already warned about while work keeps starting; the disk record does, and survives a
    restart like `cap-cleared.json`. A notice that did not land is not recorded, so the next
    cycle retries it. Attempts that left the window (or were cleared) leave the record too.

    The per-pass count goes to `log`, never `notice`: `notice` fires the `--on-notify` hook,
    and the gate runs before every start, so a count sent through it would push a hook event
    on every check for the whole 24h window (the GRPH-2713 bounce). The count is pass
    telemetry, not a notice that was due."""
    if not unknown:
        return
    said = notified(directory)
    landed: set[str] = set()
    for u in unknown:
        attempt = u["attempt"]
        if attempt in said:
            continue
        text = (f"spend unknown for one child: {u['item'] or attempt} (attempt {attempt}) "
                "finished with no token report; counted as 0 toward the cap")
        try:
            post(f"unreported:{attempt}", text)
        except Exception as exc:  # noqa: BLE001 — still said locally; next cycle retries
            text = f"{text} (the drain notice did not land: {exc})"
        else:
            landed.add(attempt)
        notice(text)
    keep = (said & {u["attempt"] for u in unknown}) | landed
    if keep != said:
        _record_notified(directory, keep)
    log(f"spend unknown for {len(unknown)} child(ren) in the last 24 hours; "
        "counted as 0 toward the cap")


def _silent_limit_hold(adapter: str, cap: int, source: str) -> tuple[str, str]:
    """Pause text and its condition key (GRPH-2749).

    A ceiling is in force and this adapter prints no result record, so the total in the
    window can never reach the ceiling. Starting would spend past the limit unseen. The
    key names the limit, so a different ceiling posts again and the same one posts once.
    """
    who = source or "--cap"
    named = f"the {adapter!r} adapter" if adapter else "the adapter"
    text = (f"{named} reports no token usage, and the {who} limit of {cap} tokens "
            f"per 24 hours is in force, so spend past it would be unseen. Not starting "
            f"new work")
    return text, f"silent:{who}:{cap}"


def gate(fetch: Callable[[datetime], list[dict]], cap: int | None, directory: Path, *,
         latest: Callable[[], dict | None],
         post: Callable[[str, str], None],
         notice: Callable[[str], None] = lambda text: None,
         log: Callable[[str], None] = lambda text: None,
         clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
         strict: bool = False,
         limits: Callable[[], dict] | None = None,
         reports: bool = True,
         adapter: str = "",
         ) -> Callable[[], str]:
    """The check a watcher runs before each start: "" to go ahead, else why it must not.

    Posts one drain notice per stretch over the cap through `post(condition, text)`, deciding
    from `latest()` — the watcher's last notice on the server and whether it has started
    anything since — so a restart or a pause loses nothing and repeats nothing. `notice` is
    the local echo (log line, `--on-notify` hook) of a notice that was due. `log` is the
    pass's own line (the unknown-spend count), printed but never hooked: it repeats every
    check by design, so it must not reach `notice`. A server that cannot be read refuses the
    start: an unreadable spend is not zero; an unreadable last notice posts nothing rather
    than risk a repeat.

    An attempt that reported no tokens is spend unknown: by default it warns once per attempt
    and counts as 0 toward the cap, and work starts (GRPH-2713). `strict` (`--strict-spend`)
    is the owner's opt-in to the old hold — every unreported attempt in the window blocks
    until a person clears them, posted once per set like the cap (GRPH-2737). With no ceiling
    the same attempts are logged as unreported, not as a measured zero, and they do not block
    unless `strict` is set (GRPH-2747).

    `reports` is whether this watcher's adapter prints a result record (GRPH-2749). With no
    ceiling, a silent adapter still runs. When a ceiling is in force — `--cap`, the org
    limit, or the deployment limit — it pauses instead: counting the window as zero would
    spend past that limit unseen. The notice names the adapter and which limit stopped it.
    A limit that appears on a later cycle is read then, and the pause starts on that cycle.

    `limits`, when given, is read once per cycle (`begin_cycle` marks the cycle) and is the
    deployment and org ceilings. The lowest of those and `--cap` binds. All three unstated
    is no ceiling: the check does not stop a start, and the start line says "no spend cap".
    A limits read that fails, or a reply that omits `deployment` or `org`, starts nothing —
    an unreadable ceiling is not "no ceiling" (GRPH-2746). The next cycle reads again.
    """
    state: dict = {"gen": 0, "seen": -1, "value": None, "error": None}

    def begin_cycle() -> None:
        state["gen"] += 1

    def _current() -> tuple[int | None, str, str]:
        """`(cap, source, unread)`. `unread` is why nothing may start; empty when the
        ceiling was read (including the reading "nothing is stated")."""
        if limits is None:
            if cap is None:
                return None, "", "spend limits were not read; not starting new work"
            return cap, "", ""
        if state["seen"] != state["gen"]:
            state["seen"] = state["gen"]
            try:
                got = limits()
                if not isinstance(got, dict) or "deployment" not in got or "org" not in got:
                    raise ValueError("spend limits reply did not say deployment and org")
                state["value"] = got
                state["error"] = None
            except Exception as exc:  # noqa: BLE001 — an unreadable ceiling blocks, never starts
                state["value"] = None
                state["error"] = exc
        if state["error"] is not None:
            return None, "", (f"spend limits could not be read ({state['error']}); "
                              "not starting new work")
        effective, source = binding(state["value"].get("deployment"), state["value"].get("org"), cap)
        return effective, source, ""

    said = {"start": False}

    def _say(text: str, key: str) -> str:
        """Post `text` once per `key`. The return stays `text`; a notice that did not land
        carries the suffix only on the hook, and the watcher still logs the reason."""
        try:
            last = latest()
        except Exception:  # noqa: BLE001 — cannot tell whether it already said so
            return text
        if due(last, key):
            shown = text
            try:
                post(key, text)
            except Exception as exc:  # noqa: BLE001 — still said locally; next cycle retries
                shown = f"{text} (the drain notice did not land: {exc})"
            notice(shown)
        return text

    def start_line() -> str:
        """The watcher's start line, once per process. Empty after the first call."""
        if said["start"]:
            return ""
        said["start"] = True
        effective, source, unread = _current()
        if unread:
            return f"watcher: {unread}"
        if effective is None:
            return "watcher: no spend cap"
        return f"watcher: spend cap {effective} (the {source or '--cap'} limit)"

    def check() -> str:
        now = clock()
        effective, source, unread = _current()
        if unread:
            return unread
        # A ceiling over an adapter that prints nothing can never be reached. Counting
        # the window as zero would start work and spend past the limit unseen (GRPH-2749).
        # Checked before the attempt read: the pause does not depend on a total, and a
        # failed attempt read must not become a free pass under that ceiling.
        if effective is not None and not reports:
            text, key = _silent_limit_hold(adapter, effective, source)
            return _say(text, key)
        try:
            rows = fetch(now - WINDOW)
        except Exception as exc:  # noqa: BLE001 — a ceiling that cannot be counted blocks
            if effective is None and not strict:
                # No ceiling to protect. The attempt read is how status reports spend;
                # failing it must not invent a ceiling.
                return ""
            return f"spend cap could not be checked ({exc}); not starting new work"
        got = assess(rows, effective, now=now, skip=cleared(directory), strict=strict,
                     source=source)
        if effective is not None and not strict:
            _warn_unknown(got["unknown"], directory, post, notice, log)
        elif effective is None and not strict and got["unknown"]:
            # No ceiling (GRPH-2747). Say the attempts are unreported. "counted as 0
            # toward the cap" would read the spend as zero, which is the absence this
            # line exists to not produce. The count is a log line, like the capped path:
            # a notice would fire --on-notify on every check.
            log(f"spend unknown for {len(got['unknown'])} child(ren) in the last 24 hours; "
                "unreported, not zero")
        if not got["blocked"]:
            return ""
        return _say(got["blocked"], got["key"])

    check.begin_cycle = begin_cycle  # type: ignore[attr-defined]
    check.start_line = start_line  # type: ignore[attr-defined]
    return check


# ---- a multi-scope drain's spend (GRPH-2400, P122 "Spend") -----------------------------------
#
# The server does the arithmetic: every drain record `fleet_status` returns carries a `spend`
# block — tokens per scope over a rolling 24 hours, the shared cap (the lowest of the deployment's,
# the org's and the drain's), and each scope's own ceiling (`services/drains.py:spend_payload`).
# The supervisor reads it in the same call that reads the scopes, once per cycle, and only
# DECIDES here: which scopes may mint a new seat. Running seats are never stopped — they finish,
# and their spend counts when they exit.


def drain_verdict(block: dict | None) -> dict:
    """`{"stop_all": reason|"", "stopped": {scope: reason}, "report": str}` for one spend block.

    `stop_all` is the shared cap: every scope stops, including scopes under their own ceiling.
    `stopped` names the scopes whose own ceiling is reached — a ceiling only ever stops that
    scope earlier. `report` is the per-scope line an operator reads either way.
    """
    block = block if isinstance(block, dict) else {}
    rows = [r for r in block.get("by_scope") or [] if isinstance(r, dict)]
    report = report_line(block)
    stopped: dict[str, str] = {}
    for row in rows:
        ceiling = row.get("ceiling")
        if row.get("reached") and ceiling is not None:
            stopped[str(row.get("scope") or "")] = (
                f"{row.get('scope')}'s own spend ceiling {ceiling} tokens per 24 hours reached "
                f"({int(row.get('tokens') or 0)} spent); not minting for it")
    stop_all = ""
    if block.get("reached"):
        cap, spent = block.get("cap"), int(block.get("spent") or 0)
        over = int(block.get("over_by") or 0)
        stop_all = (f"drain spend cap {cap} tokens per 24 hours reached ({spent} spent"
                    + (f", {over} over: running seats finished past it" if over else "")
                    + f"; the {block.get('cap_from') or 'drain'} limit binds). Not minting for "
                    "any scope until spend leaves the window; running seats finish")
    return {"stop_all": stop_all, "stopped": stopped, "report": report}


def report_line(block: dict | None) -> str:
    """Which scope used what: `GRPH-P1 1200 (2 reported), L-3 0 — 1200 of 5000 (org)`.

    Unreported attempts are named beside the scope, never folded in as zero."""
    block = block if isinstance(block, dict) else {}
    parts = []
    for row in block.get("by_scope") or []:
        if not isinstance(row, dict):
            continue
        part = f"{row.get('scope')} {int(row.get('tokens') or 0)}"
        if row.get("unreported"):
            part += f" (+{row['unreported']} unreported)"
        if row.get("ceiling") is not None:
            part += f"/{row['ceiling']}"
        parts.append(part)
    cap = block.get("cap")
    total = f"{int(block.get('spent') or 0)} of {cap} ({block.get('cap_from')})" if cap is not None \
        else f"{int(block.get('spent') or 0)}, no cap stated"
    return ", ".join(parts) + (" — " if parts else "") + total


class DrainSpend:
    """The last spend block the supervisor read, and whether the latest read worked.

    "If that read fails, the drain keeps the last value it read and mints nothing new until a
    read succeeds." So a failed read keeps `last` for the report and stops all minting; a
    record with no `spend` block (a server that does not compute it) is a failed read too —
    limits nobody read are not "no limit". Before the first good read nothing is minted.
    """

    def __init__(self) -> None:
        self.last: dict | None = None
        self.failed: str = "not read yet"

    def read(self, record: dict | None, *, error: str = "") -> None:
        """Feed this cycle's drain record (None plus `error` when the read itself failed)."""
        block = record.get("spend") if isinstance(record, dict) else None
        if not error and isinstance(block, dict):
            self.last, self.failed = block, ""
            return
        self.failed = error or "the drain record carried no spend block"

    def summary(self) -> dict:
        """What a run's report carries: the last block read (which scope used what, the cap
        that binds, by how much it is over) plus `stopped`, why nothing is minted ("" when
        minting is open) and `unread`, why the latest read gave no block ("" when it did)."""
        block = self.last or {}
        got = self.verdict()
        return {
            "window_hours": block.get("window_hours"), "unit": block.get("unit"),
            "spent": block.get("spent"), "cap": block.get("cap"),
            "cap_from": block.get("cap_from"), "reached": bool(block.get("reached")),
            "over_by": int(block.get("over_by") or 0),
            "by_scope": [dict(r) for r in block.get("by_scope") or [] if isinstance(r, dict)],
            "stopped": got["stop_all"], "stopped_scopes": dict(got["stopped"]),
            "unread": self.failed,
        }

    def verdict(self) -> dict:
        got = drain_verdict(self.last)
        if self.failed:
            got["stop_all"] = (f"drain spend limits could not be read ({self.failed}); keeping "
                               "the last value read and minting nothing new until a read "
                               "succeeds")
        return got


def allowed(scopes: list, verdict: dict | None) -> list:
    """The scopes that may mint this cycle: none when the shared cap stops the drain, else
    every scope whose own ceiling is not reached. `scopes` are `scheduler.Scope`s (or anything
    with a `key`); order is kept."""
    if not verdict:
        return list(scopes)
    if verdict.get("stop_all"):
        return []
    stopped = verdict.get("stopped") or {}
    return [s for s in scopes if getattr(s, "key", s) not in stopped]
