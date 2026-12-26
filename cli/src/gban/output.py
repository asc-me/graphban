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

import os
import re
import shutil
import sys
import textwrap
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
# Shell syntax: a pipe, background `&`, redirect, command substitution or backtick. A printed
# command is one plain command.
_SHELL = re.compile(r"[|&<>`]|\$\(")


def _shell_view(cmd: str) -> str:
    """``cmd`` as a shell reads it for syntax: quoted text is a word, not syntax.

    Single-quoted text and a backslash-escaped character are left out. Of double-quoted text
    only what a shell still runs there is kept: a backtick and ``$(``. So a quoted URL with
    ``&`` in it is one plain word, and ``"$(id)"`` is still a substitution. A quote that is
    never closed gives the whole command back: nothing is assumed to be quoted.
    """
    out, quote, i = [], "", 0
    while i < len(cmd):
        c = cmd[i]
        if quote == "'":
            if c == "'":
                quote = ""
        elif c == "\\":
            i += 1  # the escaped character is a literal one
        elif quote:
            if c == '"':
                quote = ""
            elif c == "`":
                out.append(c)
            elif cmd.startswith("$(", i):
                out.append("$(")
        elif c in "'\"":
            quote = c
        else:
            out.append(c)
        i += 1
    return cmd if quote else "".join(out)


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
        # A printed command is one line, quoted or not; the rest is read as a shell reads it,
        # so `&` or `;` inside a quoted word (a URL) is not a second command.
        bare = _shell_view(cmd)
        if "\n" in cmd or _COMPOSITE.search(bare):
            raise LayoutError(
                f"one command per step, never several joined into one: {cmd!r}")
        if _SHELL.search(bare):
            raise LayoutError(f"a printed command has no pipes or shell syntax: {cmd!r}")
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
    #: A row another module already laid out (a table, a report): never re-wrapped.
    verbatim: bool = False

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


_ESC = "\x1b["
_BOLD, _RED, _CYAN = "1", "31", "36"


def is_terminal(stream=None) -> bool:
    """True when ``stream`` (default stdout) is a terminal."""
    stream = stream if stream is not None else sys.stdout
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def use_color(stream=None, env=None) -> bool:
    """Colour only on a terminal, and never when ``NO_COLOR`` is set (non-empty)."""
    env = os.environ if env is None else env
    if env.get("NO_COLOR") or env.get("TERM") == "dumb":
        return False
    return is_terminal(stream)


def terminal_width(stream=None) -> int | None:
    """The terminal's width in columns, or ``None`` when output is not a terminal."""
    if not is_terminal(stream):
        return None
    return max(20, shutil.get_terminal_size((80, 24)).columns)


def _paint(text: str, code: str, color: bool) -> str:
    return f"{_ESC}{code}m{text}{_ESC}0m" if color else text


def _wrap(line: str, width: int | None) -> list[str]:
    """Wrap one prose line to ``width``, keeping its indent and hanging a ``- `` bullet."""
    if not width or len(line) <= width:
        return [line]
    body = line.lstrip(" ")
    indent = line[: len(line) - len(body)]
    hang = indent + ("  " if body.startswith("- ") else "")
    return textwrap.wrap(
        body, width=width, initial_indent=indent, subsequent_indent=hang,
        break_long_words=False, break_on_hyphens=False) or [line]


def emit(out: Output, stream=None, *, limit: int = LIST_LIMIT) -> None:
    """Print ``out`` to ``stream`` (default stdout), styled and wrapped only for a terminal."""
    stream = stream if stream is not None else sys.stdout
    print(render(out, limit=limit, width=terminal_width(stream),
                 color=use_color(stream)), file=stream)


def render(out: Output, *, limit: int = LIST_LIMIT, width: int | None = None,
           color: bool = False) -> str:
    """Lay ``out`` out in up to five parts, leaving out each empty one.

    ``width`` wraps prose to that many columns; a command line is never wrapped, so it can
    be copied as printed. ``color`` styles the part headings only — every word stands
    without it. The default (piped, or ``NO_COLOR``) prints no escape codes; :func:`emit`
    picks both from the stream.
    """
    def heading(name: str, code: str) -> str:
        return _paint(f"{name}:", f"{_BOLD};{code}", color)

    # The Result line always comes first. A command that gave none still gets one: that
    # everything is fine, or how many problems follow.
    lines = _wrap(" ".join(out.result.split()) or _default_result(
        len(out.problems), len(out.not_checked)), width)
    if out.problems:
        lines += ["", heading(ATTENTION, _RED)]
        for p in out.problems:
            lines += _wrap(f"{INDENT}- {' '.join(p.text.split())}", width)
            if isinstance(p.fix, str):
                lines += _wrap(f"{INDENT}{INDENT}fix: {' '.join(p.fix.split())}", width)
            else:
                lines += [f"{INDENT}{l}" for l in _steps(p.fix)]
    if out.not_checked:
        lines += ["", heading(NOT_CHECKED, _CYAN)]
        for n in out.not_checked:
            why = " ".join(n.why.split())
            lines += _wrap(f"{INDENT}- {' '.join(n.text.split())}" + (f" ({why})" if why else ""), width)
    if out.details:
        lines += ["", heading(DETAILS, _CYAN)]
        for d in out.details:
            first, *command = _detail(d, limit)
            lines += _wrap(first, None if d.verbatim else width) + command
    if out.next:
        lines += ["", heading(NEXT, _CYAN)] + _steps(out.next)
    return "\n".join(lines)


#: A list of live entries (`seats`, `agents`, `keys`) shows this many by default, the most
#: recently active first; the rest are counted, with the flag that shows them.
LIVE_LIMIT = 20


def live_first(entries, *, live, recency, show_all: bool = False,
               limit: int = LIVE_LIMIT) -> tuple[list, int]:
    """The entries a default list shows, and how many it leaves out.

    By default: only the entries ``live`` accepts, the ``limit`` most recent by ``recency``
    (an ISO timestamp, or blank when not known). ``show_all`` returns every entry, live ones
    first, each group most recent first. Entries with the same recency keep the order they
    came in, which for the server's lists is newest first.
    """
    entries = list(entries)
    by_recency = sorted(entries, key=lambda e: recency(e) or "", reverse=True)
    alive = [e for e in by_recency if live(e)]
    if show_all:
        return alive + [e for e in by_recency if not live(e)], 0
    shown = alive[:limit]
    return shown, len(entries) - len(shown)


# ---- the only writers (PRD-151: every command's human output goes through this module) -------
#
# `test_output_guard.py` fails when another gban module prints. A command says what happened
# with `say` or `fail`; the rest are for the few lines that are not a command's result.


def say(result: str, *, problems=(), details=(), not_checked=(), next=(),
        stream=None) -> None:
    """Build one :class:`Output` and print it: the result line first, then the parts."""
    emit(Output(result=result, problems=list(problems), details=list(details),
                not_checked=list(not_checked), next=list(next)), stream)


def fail(result: str, why: str, fix, *, details=(), next=(), stream=None) -> None:
    """A command that did not do what was asked, on stderr: the outcome on the first line,
    why under Needs attention, and the fix (a :class:`Step`, or a sentence) on its own line."""
    why = why if why.strip() else "no reason was given"
    emit(Output(result=result, problems=[Problem(why, fix)], details=list(details),
                next=list(next)), stream if stream is not None else sys.stderr)


def rows(lines) -> list[Detail]:
    """Already laid out rows (a table, a report) as Details, one per line, blanks left out.
    Leading spaces are kept, so columns and nesting survive."""
    out = []
    for block in lines:
        out += [Detail(row.rstrip(), verbatim=True)
                for row in str(block).splitlines() if row.strip()]
    return out


def progress(text: str, stream=None) -> None:
    """One line saying what a command is doing while it runs; never its result."""
    print(text, file=stream if stream is not None else sys.stderr, flush=True)


def ask(question: str) -> None:
    """A question on stderr, the cursor left after it for the answer."""
    print(question, end="", file=sys.stderr, flush=True)


def machine(text: str, stream=None, *, end: str = "\n") -> None:
    """Output a program reads (JSON, a file's content), exactly as given: no layout."""
    print(text, end=end, file=stream if stream is not None else sys.stdout, flush=True)
