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
# counts once it exits. A finished child with no token report is not zero: it blocks the next
# start until a person clears it.

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

WINDOW = timedelta(hours=24)
_CLEARED = "cap-cleared.json"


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


def clear_unreported(directory: Path, attempt_id: str) -> None:
    """A person's act: stop an unreported child blocking this watcher's starts."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / _CLEARED).write_text(json.dumps(sorted(cleared(directory) | {attempt_id})))


def assess(rows: list[dict], cap: int, *, now: datetime, skip: set[str] = frozenset()) -> dict:
    """`{"blocked": reason|"", "key": str, "spent": int}` for the attempt records in the window.

    `key` names the condition so a notice is posted once per condition, not once per cycle.
    """
    inside = [r for r in rows if now - WINDOW < _when(r) <= now]
    for row in inside:
        if row["id"] not in skip and _tokens(row) is None:
            return {"blocked": (f"child {row.get('item_id') or row['id']} (attempt {row['id']}) "
                                "finished with no token report, so the spend cannot be known. "
                                "Not starting new work until a person clears it"),
                    "key": f"unreported:{row['id']}", "spent": 0}
    counted = sorted((_when(r), _tokens(r) or 0) for r in inside)
    used = sum(t for _, t in counted)
    if used < cap:
        return {"blocked": "", "key": "", "spent": used}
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
    return {"blocked": (f"spend cap {cap} tokens per 24 hours reached ({used} spent). Not "
                        f"starting new work; running children finish. Room opens at {when}"),
            "key": f"cap:{cap}", "spent": used}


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


def gate(fetch: Callable[[datetime], list[dict]], cap: int, directory: Path, *,
         latest: Callable[[], dict | None],
         post: Callable[[str, str], None],
         notice: Callable[[str], None] = lambda text: None,
         clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
         ) -> Callable[[], str]:
    """The check a watcher runs before each start: "" to go ahead, else why it must not.

    Posts one drain notice per stretch over the cap (or per named unreported child) through
    `post(condition, text)`, deciding from `latest()` — the watcher's last notice on the
    server and whether it has started anything since — so a restart or a pause loses
    nothing and repeats nothing. `notice` is the local echo (log line, `--on-notify` hook)
    of a notice that was due. A server that cannot be read refuses the start: an unreadable
    spend is not zero; an unreadable last notice posts nothing rather than risk a repeat.
    """
    def check() -> str:
        now = clock()
        try:
            rows = fetch(now - WINDOW)
        except Exception as exc:  # noqa: BLE001 — any read failure blocks, never starts
            return f"spend cap could not be checked ({exc}); not starting new work"
        got = assess(rows, cap, now=now, skip=cleared(directory))
        if not got["blocked"]:
            return ""
        try:
            last = latest()
        except Exception:  # noqa: BLE001 — cannot tell whether it already said so
            return got["blocked"]
        if due(last, got["key"]):
            text = got["blocked"]
            try:
                post(got["key"], text)
            except Exception as exc:  # noqa: BLE001 — still said locally; next cycle retries
                text = f"{text} (the drain notice did not land: {exc})"
            notice(text)
        return got["blocked"]
    return check
