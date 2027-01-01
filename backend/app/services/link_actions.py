"""The eight things agents may do over a link, for each direction (GRPH-P174).

This module is the only place the action names, their words for a person and
which action needs which are spelled out. A link row stores two lists:
`forward_actions` is what the from project's agents may do in the to project,
`back_actions` is the other way. Existing links also store `back_fixes_only`:
the linked side may open only fixes, matching `authz._through_reverse`. This
module stores and reads the lists; it does not enforce them (that is
`security/authz.py`). `write_lists` is the function that changes a stored list
and, unless the caller says otherwise, clears that limit.
"""
# area: core
from __future__ import annotations

from typing import Iterable

#: name -> (words for a person, action it needs or None). Order is display order.
ACTIONS: dict[str, tuple[str, str | None]] = {
    "read_prds": ("read PRDs", None),
    "read_tickets": ("read tickets", None),
    "read_specs": ("read specs", None),
    "open_prds": ("open PRDs", None),
    "open_tickets": ("open tickets", None),
    "wait_on_tickets": ("wait on tickets", "read_tickets"),
    "edit_prds": ("edit PRDs", "open_prds"),
    "edit_tickets": ("edit tickets", "open_tickets"),
}

ALL_ACTIONS: tuple[str, ...] = tuple(ACTIONS)

#: What a link's linked side could do before this list existed: open fixes and
#: edit what it opened, with the reads and waits off (`authz._through_reverse`).
LEGACY_BACK_ACTIONS: tuple[str, ...] = ("open_prds", "open_tickets", "edit_prds", "edit_tickets")


def words(action: str) -> str:
    return ACTIONS[action][0]


def needs(action: str) -> str | None:
    return ACTIONS[action][1]


def default_actions() -> list[str]:
    """A new link: all eight on, in each direction."""
    return list(ALL_ACTIONS)


def normalise(actions: Iterable[str] | None) -> list[str]:
    """The list in display order, unknown names dropped, and any action whose
    needed action is off also dropped."""
    on = {a for a in (actions or []) if a in ACTIONS}
    changed = True
    while changed:
        changed = False
        for a in list(on):
            req = needs(a)
            if req is not None and req not in on:
                on.discard(a)
                changed = True
    return [a for a in ALL_ACTIONS if a in on]


def turn_off(actions: Iterable[str] | None, action: str) -> list[str]:
    """`actions` with `action` off, and everything that needs it off too."""
    if action not in ACTIONS:
        raise ValueError(f"unknown link action {action!r}")
    return normalise(a for a in (actions or []) if a != action)


def write_lists(link, *, forward: Iterable[str] | None = None,
                back: Iterable[str] | None = None,
                clear_fixes_only: bool = True) -> None:
    """Write one or both stored lists on `link`. Changing a list clears the
    legacy fixes-only limit on the linked side unless `clear_fixes_only` is
    false: clearing it is a turn-on of what the to project's agents may open
    in the from project, so only that project's owner may do it."""
    if forward is None and back is None:
        return
    if forward is not None:
        link.forward_actions = normalise(forward)
    if back is not None:
        link.back_actions = normalise(back)
    if clear_fixes_only:
        link.back_fixes_only = False
