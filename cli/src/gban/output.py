"""One layout for every gban command's human output (PRD-151, Output layout).

A command does not print its own text. It builds one :class:`Output` — result, problems,
details, next steps — and hands it to :func:`render`, which lays it out in up to five parts,
in this order:

1. **Result** — one line saying what happened or what will happen, naming the project as
   id and tag (:func:`project_label`).
2. **Needs attention** — one entry per problem, in plain words, each with its own fix.
3. **Not checked** — checks that could not run, each with why. Never counted as passes
   (:func:`passes`), and a run with any says so instead of "Everything is fine".
   The command decides what is a problem (it stopped the command, or will stop the person
   working in this repository); this module only prints.
4. **Details** — short grouped facts; a long list is summarised by its count, with the
   command that lists the rest.
5. **Next** — the commands to run, one per line, in order, each with a few words on what
   it does.

An empty part is left out entirely, Needs attention included. The Result line is always
there and always first: when the command gave none, it says everything is fine, or how many
problems need attention.

Every printed command can be copied and run as printed: a :class:`Step` refuses a command
with a blank to fill in (``<key>``, ``{id}``, ``...``) or several steps joined into one
(``a && b``). When a fix takes several steps and a later one needs something an earlier one
produces, only the steps that can run now are printed; the earlier command's own Next gives
the following one.

Standard library only: gban has no dependencies.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

#: No default output lists more items than this in one detail; past it, the count and the
#: command that lists the rest are printed instead.
LIST_LIMIT = 10

ALL_FINE = "Everything is fine."
ATTENTION, NOT_CHECKED, DETAILS, NEXT = (
    "Needs attention", "Not checked", "Details", "Next")
INDENT = "  "

# A blank the reader would have to fill in before the command runs.
_BLANK = re.compile(r"<[^<>\s][^<>]*>|\{[^{}\s]*\}|\.\.\.|…|_{3,}|\bXXX+\b")
# Several steps joined into one command line.
_COMPOSITE = re.compile(r"&&|\|\||;|\n")


class LayoutError(ValueError):
    """A command handed the layout something it may not print."""


@dataclass(frozen=True)
class Step:
    """One command the reader runs, with a few words on what it does."""

    command: str
    does: str

    def __post_init__(self) -> None:
        cmd = self.command.strip()
        does = " ".join(self.does.split())
        if not cmd:
            raise LayoutError("a step needs a command")
        if not does:
            raise LayoutError(f"a command comes with a few words on what it does: {cmd!r}")
        if _BLANK.search(cmd):
            raise LayoutError(f"a printed command never has a blank to fill in: {cmd!r}")
        if _COMPOSITE.search(cmd):
            raise LayoutError(
                f"one command per step, never several joined into one: {cmd!r}")
        object.__setattr__(self, "command", cmd)
        object.__setattr__(self, "does", does)


@dataclass(frozen=True)
class Problem:
    """One thing that is wrong, in plain words, and what fixes it.

    ``fix`` is the steps that can run now, in order — a single :class:`Step`, several, or
    plain words when the fix is not a command.
    """

    text: str
    fix: Step | tuple[Step, ...] | str = ()

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise LayoutError("a problem needs words saying what is wrong")
        fix = self.fix
        if isinstance(fix, Step):
            fix = (fix,)
        elif isinstance(fix, list):
            fix = tuple(fix)
        if not fix:
            raise LayoutError(f"a problem carries its own fix: {self.text!r}")
        object.__setattr__(self, "fix", fix)


@dataclass(frozen=True)
class Detail:
    """One grouped fact: ``label: value``, or a labelled list.

    A list longer than :data:`LIST_LIMIT` prints only its count and its first entries, and
    ``more`` — the command that lists them all. :func:`render` refuses a list that long
    with no ``more``: the count alone does not say how to see the rest.
    """

    label: str
    value: str = ""
    items: tuple[str, ...] = ()
    more: Step | None = None

    def __post_init__(self) -> None:
        if isinstance(self.items, (list, set, frozenset)):
            object.__setattr__(self, "items", tuple(self.items))


@dataclass(frozen=True)
class NotChecked:
    """A check that could not run, and why. It is never a pass and never a problem."""

    text: str
    why: str = ""

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise LayoutError("a check that could not run is named")


@dataclass
class Output:
    """The one small fixed structure every command hands to :func:`render`."""

    result: str = ""
    problems: list[Problem] = field(default_factory=list)
    details: list[Detail] = field(default_factory=list)
    not_checked: list[NotChecked] = field(default_factory=list)
    next: list[Step] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def project_label(project_id: str, tag: str = "") -> str:
    """The project as id and tag, the way every Result line names it."""
    project_id, tag = (project_id or "").strip(), (tag or "").strip()
    if tag and tag != project_id:
        return f"{project_id} ({tag})" if project_id else tag
    return project_id


def _command_line(step: Step, label: str = "") -> str:
    words = "; ".join(w for w in (label, step.does) if w)
    # The words follow a shell comment, so the whole line still runs if copied as printed.
    return f"{INDENT}{step.command}" + (f"  # {words}" if words else "")


def _steps(steps: tuple[Step, ...] | list[Step]) -> list[str]:
    n = len(steps)
    if n == 1:
        return [_command_line(steps[0])]
    return [_command_line(s, f"step {i} of {n}") for i, s in enumerate(steps, 1)]


def _detail(d: Detail, limit: int) -> list[str]:
    if not d.items:
        return [f"{INDENT}{d.label}: {d.value}" if d.value else f"{INDENT}{d.label}"]
    n = len(d.items)
    if n <= limit:
        return [f"{INDENT}{d.label} ({n}): {', '.join(d.items)}"]
    shown = ", ".join(d.items[:limit])
    rest = n - limit
    if d.more is None:
        raise LayoutError(
            f"{d.label!r} has {n} entries, more than the {limit} a default output lists, "
            "and no `more` command that lists the rest")
    return [f"{INDENT}{d.label} ({n}): {shown}, and {rest} more",
            f"{INDENT}{_command_line(d.more)}"]


def passes(passed: int, problems: int, not_checked: int) -> str:
    """The summary of a run of checks. Checks that could not run are counted apart: they
    are not in the passes, so ``passed`` counts only checks that ran and found nothing."""
    parts = [f"{passed} passed"]
    if problems:
        parts.append(f"{problems} failed")
    if not_checked:
        parts.append(f"{not_checked} not checked")
    return ", ".join(parts)


def _default_result(problems: int, not_checked: int = 0) -> str:
    if not problems:
        # "Everything is fine" is only said when nothing was left unchecked.
        return ALL_FINE if not not_checked else (
            f"No problems found; {not_checked} not checked.")
    base = "1 problem needs attention" if problems == 1 else (
        f"{problems} problems need attention")
    return f"{base}; {not_checked} not checked." if not_checked else f"{base}."


def render(out: Output, *, limit: int = LIST_LIMIT) -> str:
    """Lay ``out`` out in the four parts, leaving out each empty one."""
    # The Result line always comes first. A command that gave none still gets one: that
    # everything is fine, or how many problems follow.
    lines = [" ".join(out.result.split()) or _default_result(
        len(out.problems), len(out.not_checked))]
    if out.problems:
        lines += ["", f"{ATTENTION}:"]
        for p in out.problems:
            lines.append(f"{INDENT}- {' '.join(p.text.split())}")
            if isinstance(p.fix, str):
                lines.append(f"{INDENT}{INDENT}fix: {' '.join(p.fix.split())}")
            else:
                lines += [f"{INDENT}{l}" for l in _steps(p.fix)]
    if out.not_checked:
        lines += ["", f"{NOT_CHECKED}:"]
        for n in out.not_checked:
            why = " ".join(n.why.split())
            lines.append(f"{INDENT}- {' '.join(n.text.split())}" + (f" ({why})" if why else ""))
    if out.details:
        lines += ["", f"{DETAILS}:"]
        for d in out.details:
            lines += _detail(d, limit)
    if out.next:
        lines += ["", f"{NEXT}:"] + _steps(out.next)
    return "\n".join(lines)
