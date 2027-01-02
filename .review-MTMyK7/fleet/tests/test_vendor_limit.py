"""A vendor account limit is not an adapter crash (GRPH-829).

Measured on a real wave. Three children died in under a second each and the wave ended
`{"ok": false, "reason": "cap", "spawned": 6, "minted": 0}`. What the operator was shown:

    FAILED p11e-4: adapter 'claude': child exited 1 before registering.
    stderr tail:

The tail is empty because stderr was empty. The cause was 67 bytes in `stdout.log`:

    You've hit your session limit · resets 12:20pm (America/New_York)

So the entire class of vendor-account failure — rate limited, out of quota — presented
identically to a broken adapter, which is the exact misattribution `Adapter.notes` says this
package exists to prevent. It also ended the wave on a reason that invites the wrong fix:
`cap` means "you hit YOUR --max-children" and reads as "raise it".

Three separate claims are pinned here, because fixing one and not the others still leaves an
operator debugging the wrong component:

1. the message is FOUND, wherever the vendor put it;
2. the failure is a distinguishable TYPE, so a wave can act on it;
3. nothing guesses — a real crash stays a real crash.
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from gbfleet.adapters import ADAPTERS
from gbfleet.spawn import Launch, LaunchFailed, VendorLimit, await_registration, spawn
from gbfleet.seat import Seat

SEAT = Seat(code="WORKER-7F3K", server_url="https://gb.invalid", api_key="gbk_test")

#: Verbatim, including the separator and the parenthesised zone. Quoting the vendor rather
#: than paraphrasing is the point of the field: the operator wants the clock.
SAID = "You've hit your session limit · resets 12:20pm (America/New_York)"

#: How long `test_the_error_quotes_the_whole_measured_line` lets `await_registration`
#: wait. The deadline is wall-clock from `child.started_at`, and with `sleep` stubbed
#: the loop spins until the child is gone or this window ends. The `not child.running`
#: branch returns as soon as the child exits, so a long window does not slow a prompt
#: child. Half a second is shorter than interpreter start on a loaded Windows runner,
#: and that deadline raises NeverRegistered before the vendor line is read (GRPH-2567).
#: The other calls wait for the child to exit first, then keep the half-second window.
EXIT_WINDOW = 30


def _child_that(scripts, tmp_path: Path, log_dir: Path, body: str, adapter="claude"):
    script = tmp_path / "vendor.py"
    # The real vendor CLI writes UTF-8 on every platform. A Python child writing to a file
    # uses the locale encoding (cp1252 on Windows), which turns the measured `·` into a byte
    # the UTF-8 log reader replaces with U+FFFD. Pin the child's streams to what it stands in for.
    prelude = (
        "import sys\n"
        "sys.stdout.reconfigure(encoding='utf-8')\n"
        "sys.stderr.reconfigure(encoding='utf-8')\n"
    )
    script.write_text(prelude + body, encoding="utf-8")
    launch = Launch(
        adapter=adapter,
        argv=[str(scripts["python"]), str(script)],
        seat_path=tmp_path / "mcp.json",
        config=SEAT.mcp_config(),
        instruction="",
    )
    return spawn(launch, tmp_path, "gb/w", log_dir)


def _no_roster():
    return {"agents": []}


#: Looks at the stand-in, not a wall-clock budget. A 0.5s registration window used to
#: bound process startup: on Fleet tests (Windows) the one-line child was still running
#: when that window elapsed, and the limit on stdout was killed as NeverRegistered
#: (`still not registered after 0s` — 0.5 formats as 0). A look the host is late for is
#: not charged. Nothing a passing run does waits out the count; it returns when the
#: process has exited. The count only ends a child that never exits.
_EXIT_LOOKS = 6000
_EXIT_LOOK = 0.02


def _until_exited(child) -> None:
    for _ in range(_EXIT_LOOKS):
        if child.process.poll() is not None:
            return
        time.sleep(_EXIT_LOOK)
    raise AssertionError(
        "the stand-in vendor never exited; the registration window is not "
        "the hang guard for process startup"
    )


def _classify(child) -> None:
    """Read the exit only after the process has exited, with the window already spent.

    `await_registration` checks the deadline while the child is still running, and
    checks the exit first once it has stopped. Spending the window here is the
    Windows failure on purpose: startup took longer than 0.5s. A deadline check
    that runs before the exit check raises NeverRegistered and these tests go red.
    """
    _until_exited(child)
    spent = lambda: child.started_at + 10.0
    await_registration(
        child, _no_roster, window=0.5, poll=0.05, sleep=lambda _: None, clock=spent,
    )


# ---- 1. the message is found ------------------------------------------------------------

def test_a_limit_on_stdout_is_reported_as_the_account_not_the_adapter(
    scripts, tmp_path: Path, log_dir: Path
):
    """THE ONE THAT MATTERS, and the exact measured shape: exit 1, the message on stdout,
    stderr completely empty.

    Sabotage: make `_account_limit` read only `child.tail()` — the default stream is stderr,
    the text is not there, and this comes back as a plain `LaunchFailed` again."""
    child = _child_that(
        scripts, tmp_path, log_dir,
        f"import sys\nprint({SAID!r})\nsys.exit(1)\n",
    )

    with pytest.raises(VendorLimit) as exc:
        _classify(child)

    said = str(exc.value)
    assert "out of quota" in said
    assert "resets 12:20pm" in said, "swallowed the one part that tells you what to do"
    assert exc.value.adapter == "claude"


def test_a_start_slower_than_the_window_is_still_the_account(
    scripts, tmp_path: Path, log_dir: Path
):
    """Startup is not the registration window.

    The child sleeps longer than the 0.5s window, which is what a loaded Windows
    runner did to a one-line process: the limit was on stdout and the report was
    NeverRegistered. Sabotage: drop `_until_exited` from `_classify` and the spent
    clock kills this child before it prints."""
    child = _child_that(
        scripts, tmp_path, log_dir,
        f"import sys, time\ntime.sleep(1)\nprint({SAID!r})\nsys.exit(1)\n",
    )

    with pytest.raises(VendorLimit) as exc:
        _classify(child)

    assert SAID in str(exc.value)


def test_a_limit_on_stderr_is_found_too(scripts, tmp_path: Path, log_dir: Path):
    """Both streams, so a vendor that moves the message does not silently stop being
    recognised. An absent message is what made this look like a crash the first time."""
    child = _child_that(
        scripts, tmp_path, log_dir,
        f"import sys\nprint({SAID!r}, file=sys.stderr)\nsys.exit(1)\n",
    )

    with pytest.raises(VendorLimit):
        _classify(child)


# ---- 2. a distinguishable type ----------------------------------------------------------

def test_it_is_still_a_launch_failure_so_every_existing_handler_keeps_working():
    """A subclass rather than a new hierarchy: this can only ever make an existing failure
    MORE specific, never route one somewhere that has no handler."""
    assert issubclass(VendorLimit, LaunchFailed)


# ---- 3. nothing guesses -----------------------------------------------------------------

def test_a_real_crash_is_still_reported_as_a_crash(scripts, tmp_path: Path, log_dir: Path):
    """THE CONTROL, and the reason the base class matches nothing. A matcher that fired on
    the word "limit" would relabel real crashes as billing problems — the same misattribution
    this fixes, pointing the other way."""
    child = _child_that(
        scripts, tmp_path, log_dir,
        "import sys\nprint('RecursionError: maximum recursion limit exceeded',"
        " file=sys.stderr)\nsys.exit(1)\n",
    )

    with pytest.raises(LaunchFailed) as exc:
        _classify(child)

    assert not isinstance(exc.value, VendorLimit), "guessed from the word 'limit'"


def test_both_streams_are_printed_when_it_is_a_crash(scripts, tmp_path: Path, log_dir: Path):
    """The report that started this said `stderr tail:` followed by nothing, with no hint
    that another stream existed. A tail of the wrong stream is indistinguishable from a child
    that said nothing at all."""
    child = _child_that(
        scripts, tmp_path, log_dir,
        "import sys\nprint('a clue nobody could see')\nsys.exit(3)\n",
    )

    with pytest.raises(LaunchFailed) as exc:
        _classify(child)

    said = str(exc.value)
    assert "stdout tail:" in said and "a clue nobody could see" in said


def test_an_adapter_this_package_does_not_know_is_not_a_limit(
    scripts, tmp_path: Path, log_dir: Path
):
    """Stand-in adapters exist (`make_launch_factory`, probes). A lookup that raised on one
    would crash the diagnostic path exactly when something is already failing."""
    child = _child_that(
        scripts, tmp_path, log_dir,
        f"import sys\nprint({SAID!r})\nsys.exit(1)\n", adapter="fake",
    )

    with pytest.raises(LaunchFailed) as exc:
        _classify(child)

    assert not isinstance(exc.value, VendorLimit)


def test_every_adapter_answers_the_question_and_the_default_is_silence():
    """The base class returns "" so an adapter that has never been observed hitting a limit
    cannot invent one. Only `claude` has a measured string today, and that is stated rather
    than left for a reader to infer from four empty methods."""
    answers = {name: a.account_limit(SAID, "") for name, a in ADAPTERS.items()}

    assert answers["claude"] == SAID
    assert [n for n, v in answers.items() if v] == ["claude"]


# ---- 4. a limit is recognised only from a measured phrase (GRPH-1373) -------------------

def test_the_error_quotes_the_whole_measured_line(scripts, tmp_path: Path, log_dir: Path):
    """The measured line, reset clause included, is in the message verbatim.

    The child sleeps a second before it prints. That is longer than the half-second
    window that lost to interpreter start on Windows (GRPH-2567), so this call only
    raises VendorLimit when the window outlasts the start.

    Sabotage: have `account_limit` return only the matched phrase `session limit` and the
    reset clause disappears from the message. Putting this call's window back to 0.5
    with the sleep in place raises NeverRegistered before the line is read."""
    child = _child_that(
        scripts, tmp_path, log_dir,
        "import time\n"
        "time.sleep(1)\n"
        f"import sys\nprint({SAID!r})\nsys.exit(1)\n",
    )

    with pytest.raises(VendorLimit) as exc:
        await_registration(child, _no_roster, window=EXIT_WINDOW, poll=0.05, sleep=lambda _: None)

    assert SAID in str(exc.value)


@pytest.mark.parametrize("name", sorted(n for n in ADAPTERS if n != "claude"))
@pytest.mark.parametrize(
    "line", [SAID, "Error: rate limit exceeded, retry later", "429 Too Many Requests: limit"]
)
def test_adapters_without_a_measured_line_stay_silent(name, line):
    """Only a line that was measured, on a known stream, earns `account_limit`. every other adapter (Grok, Cursor
    and any Codex adapter) has none, so Claude's line and a generic "rate limit" both come back empty on
    either stream.

    Sabotage: make any of them match the bare word "limit" and the generic line returns text."""
    adapter = ADAPTERS[name]

    assert adapter.account_limit(line, "") == ""
    assert adapter.account_limit("", line) == ""


def test_a_claude_crash_mentioning_limit_on_stderr_is_not_a_vendor_limit():
    """"limit" without `session limit` is not Claude's measured phrase."""
    crash = "Traceback ...\nOSError: [Errno 24] open file limit reached"

    assert ADAPTERS["claude"].account_limit("", crash) == ""
    assert ADAPTERS["claude"].account_limit(crash, "rate limit") == ""
