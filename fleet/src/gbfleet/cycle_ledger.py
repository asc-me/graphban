"""What one `until` cycle could not read, and why each ready item it left was left (GRPH-2816).

A read that times out answers nothing. The scope pass used to treat it as "nothing found": a
drain whose server was overloaded exited `idle-with-waits` for hours while a ready item sat at
`next` with no event naming why. This keeps the two facts the exit needs:

- `unread`: the reads that got no answer, by the source that asked. A source's next pass
  replaces its entry, so a timeout a later pass recovered from does not outlive it.
- why a `next` item was not delegated: the last skip event that named it, the hold or missing
  slot the last divvy put on it, or the read that failed for it.

Nothing here asks the server anything. One ledger is one cycle.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable

from . import observe

#: Events that say why one item was not handed out. The last one naming an item stands.
SKIPS = frozenset({
    "delegate_held", "delegate_refused", "delegate_pinned", "bound_seat_refused",
    "bound_claim_refused", "redelegate_skipped_live_child", "redelegate_skipped_live_session",
    "model_limited_hold", "cluster_leased_elsewhere", "cluster_lapse_unchecked",
    "cluster_held_for_person", "spawn_failed", "spawn_left", "resume_blocked", "own_ci_hold",
    "outside_repo", "touchpoints_missing",
})
#: The item was handed to a child, so it was not left.
DELEGATED = "delegated"
#: The event `report_left` writes, one per ready item left at `next`.
LEFT = "ready_item_left"
#: The `unread` source of the delegation pass. The scope reads use `scope:<key>`.
DELEGATION = "delegation"


class CycleLedger:
    def __init__(self) -> None:
        self.unread: dict[str, list[dict]] = {}
        #: scope key -> ready items its last good read listed at `next`.
        self.ready: dict[str, set[str]] = {}
        #: Scope keys this host seats; None is all of them (a joined host seats one).
        self.only: Collection[str] | None = None
        self._why: dict[str, str] = {}
        #: item -> the hold or missing slot of the LAST divvy; `_all` when it stopped them all.
        self._divvy: dict[str, str] = {}
        self._all = ""

    # ---- reads that got no answer ----

    def note_unread(self, source: str, rows: Iterable[dict]) -> None:
        """Replace what `source` could not read. An empty `rows` is "all of it answered"."""
        rows = [dict(r) for r in rows]
        if rows:
            self.unread[source] = rows
        else:
            self.unread.pop(source, None)

    def scope_unread(self, scope: str, read: str, exc: BaseException) -> None:
        """A whole scope listing got no answer: every item last seen ready in it is unread."""
        self.note_unread(f"scope:{scope}", [
            {"read": read, "scope": scope, "error": str(exc),
             "items": sorted(self.ready.get(scope, ()))}])

    def keep_scopes(self, keys: Iterable[str]) -> None:
        """Forget the scopes the drain no longer has: nobody will read them again."""
        keys = set(keys)
        self.ready = {k: v for k, v in self.ready.items() if k in keys}
        self.unread = {k: v for k, v in self.unread.items()
                       if not k.startswith("scope:") or k.removeprefix("scope:") in keys}

    def unread_rows(self) -> list[dict]:
        """Every unread read, less those of a scope another host seats."""
        return [dict(r) for source in sorted(self.unread) for r in self.unread[source]
                if self.only is None or not r.get("scope") or r["scope"] in self.only]

    def unread_items(self) -> set[str]:
        return {i for r in self.unread_rows() for i in r.get("items") or []}

    def unread_sentence(self) -> str:
        """Every unread read and the items it left unread, for the exit's `detail`."""
        parts = []
        for row in self.unread_rows():
            items = ", ".join(row.get("items") or [])
            where = f" for {row['scope']}" if row.get("scope") else ""
            parts.append(f"{row.get('read')} got no answer{where} "
                         f"({row.get('error')}); left unread: {items or 'its item list'}")
        return "; ".join(parts)

    # ---- why an item was left ----

    def heard(self, event: str, fields: dict) -> None:
        """An `observe` listener: remember the skip an event names."""
        item = str(fields.get("item") or "")
        if not item:
            return
        if event == DELEGATED:
            self._why[item] = DELEGATED
        elif event in SKIPS:
            self._why[item] = f"{event}: {fields.get('detail') or 'no reason given'}"

    def note_skip(self, item: str, why: str) -> None:
        """A skip whose event is not repeated each time (or has no item on it)."""
        self._why[str(item)] = why

    def note_divvy(self, held: dict[str, str] | None = None, stopped: str = "") -> None:
        """What the divvy just read holds back. `stopped`: nothing at all may be seated."""
        self._divvy = dict(held or {})
        self._all = stopped

    def note_ready(self, scope: str, items: Iterable[str]) -> None:
        self.ready[scope] = {str(i) for i in items if i}

    def why_left(self, item: str) -> str | None:
        """Why `item` was not delegated, or None when it was."""
        if item in self._divvy:
            return self._divvy[item]
        said = self._why.get(item)
        if said == DELEGATED:
            return None
        if said:
            return said
        for row in self.unread_rows():
            if item in (row.get("items") or []):
                return f"unread: {row.get('read')} got no answer ({row.get('error')})"
        if self._all:
            return self._all
        return ("held: the server's collision_clusters did not offer it as free work "
                "(an unfinished dependency, or missing acceptance or touchpoints)")

    def left(self) -> list[dict]:
        """`[{item, reason}]` for every ready item this cycle did not delegate."""
        items = {i for scope, ids in self.ready.items()
                 if self.only is None or scope in self.only for i in ids}
        rows = [(i, self.why_left(i)) for i in sorted(items)]
        return [{"item": i, "reason": why} for i, why in rows if why]

    def report_left(self) -> None:
        """One `ready_item_left` event per ready item, when the cycle ends."""
        for row in self.left():
            observe.emit(LEFT, item=row["item"],
                         detail=f"{row['item']}: ready, not delegated this cycle; "
                                f"{row['reason']}")


def of(wave: object) -> CycleLedger | None:
    """The wave's ledger, or None for a stand-in wave that keeps none."""
    got = getattr(wave, "cycle", None)
    return got if isinstance(got, CycleLedger) else None
