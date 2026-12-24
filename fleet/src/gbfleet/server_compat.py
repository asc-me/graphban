"""Is this box new enough for this gbfleet? (GRPH-P128 *Upgrade and rollback*, GRPH-2522.)

The promise: fleet N works with the box CalVer it shipped with **and any later one**. Not an
older one — a fleet release can lean on a server half that landed in the same cut (the
2026-12-13 stall was a fleet tag ahead of its box). So `gbfleet` refuses to run against a box
older than `RELEASED_WITH`, and the refusal names both versions, because "your box is too old"
without the numbers sends the operator off to find them.

Rollback is the clients' only (docs/upgrading.md): a box is fixed forward or restored, never
downgraded, so this check only ever has to look one way.

Three answers, not two. A box whose version cannot be read — an older server whose
`initialize` carries no `serverInfo.version`, the `0.1.0` placeholder a dev build reports, a
handshake that failed — is `UNKNOWN`, said as that, and NOT refused: refusing would turn every
unstamped dev box into a dead drain, and treating it as compatible silently would be the
"nobody looked reads as clean" mistake. The caller says so out loud and carries on.

No socket here: `client.py` is the only module that may reach Graphban
(`tests/test_client.py::test_only_the_named_doors_make_requests`). This module reads the
`serverInfo` that `Graphban.server_info()` returned.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

#: The box CalVer this gbfleet was released with: the first published CalVer that carries the
#: fleet range's backend changes. A box older than this is refused. Not typed by hand:
#: `scripts/graphban_release.py fleet-bump X.Y.Z` writes it in the same change as the fleet
#: version, and `check-fleet-tag` refuses a `fleet-v*` tag while it is older than that CalVer
#: (GRPH-2526). `tests/test_server_compat.py` fails if this is ever AHEAD of the box source in
#: the same tree — a fleet cannot require a box nobody has built.
RELEASED_WITH = "2026.12.70"

COMPATIBLE = "compatible"
TOO_OLD = "too_old"
UNKNOWN = "unknown"

#: The box's install channel, and this gbfleet's own, read from a version string.
#: Stable is a final or a post-release. Beta is a pre-release (a/b/rc and the long
#: spellings). Dev, local (`0+not-installed`), empty and unparseable are unknown —
#: an unreadable version is not Stable. Copied in `cli/src/gban/doctor.py` because
#: the CLI cannot import this package; the two copies have to agree.
CHANNEL_STABLE = "stable"
CHANNEL_BETA = "beta"
CHANNEL_UNKNOWN = "unknown"

_CALVER = re.compile(r"^(\d{4})\.(\d{1,2})\.(\d+)$")
# Longer pre-release tokens first is not required for a match (`a` does not consume
# `alpha`), but it keeps the pattern readable against PEP 440. A local or dev
# segment is unknown even when a pre-release segment is also present.
_PEP440 = re.compile(
    r"^v?(?P<release>(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*))*)"
    r"(?P<pre>[-_.]?(?:alpha|beta|preview|rc|a|b|c)\d+)?"
    r"(?P<post>(?:[-_.]?post\d+)|(?:-\d+))?"
    r"(?P<dev>[-_.]?dev\d+)?"
    r"(?P<local>\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?$",
    re.IGNORECASE,
)

_STABLE_INSTALL = "uv tool install {package}@latest"
_BETA_INSTALL = "uv tool install --prerelease if-necessary-or-explicit {package}@latest"


def parse_calver(text: object) -> tuple[int, int, int] | None:
    """`YYYY.MM.N` as a comparable tuple, or None for anything else (including `0.1.0`)."""
    if not isinstance(text, str):
        return None
    m = _CALVER.match(text.strip())
    if not m:
        return None
    year, month, n = (int(g) for g in m.groups())
    if year < 2000 or not 1 <= month <= 12:
        return None
    return year, month, n


@dataclass(frozen=True)
class Verdict:
    outcome: str
    box: str
    required: str
    detail: str
    #: What the box published, and what this gbfleet's version classifies as.
    #: Unknown is the default so `judge()` — which does not know channels — and
    #: every existing constructor keep working. A channel mismatch never changes
    #: `outcome` or `refused`: alignment is advice (GRPH-2625).
    box_channel: str = CHANNEL_UNKNOWN
    fleet_channel: str = CHANNEL_UNKNOWN

    @property
    def refused(self) -> bool:
        return self.outcome == TOO_OLD


def version_channel(version: object) -> str:
    """Stable, Beta, or unknown from a PEP 440 version. Unknown is not Stable."""
    if not isinstance(version, str):
        return CHANNEL_UNKNOWN
    match = _PEP440.match(version.strip())
    if match is None or match.group("dev") or match.group("local"):
        return CHANNEL_UNKNOWN
    if match.group("pre"):
        return CHANNEL_BETA
    return CHANNEL_STABLE


def install_command(channel: object, package: str = "graphban-fleet") -> str:
    """The install command for `channel`, or "" when the channel was not read.

    Naming `@latest` for an unknown channel would read as Stable. Beta uses
    `--prerelease if-necessary-or-explicit`, NOT `--prerelease allow` (GRPH-2672):
    `allow` applies to every dependency, so it resolved a dev pre-release of the
    HTTP client that removes `ReadTimeout`, and every gbfleet command died at
    import on a Beta box. (The client and its <1 cap are named in `pyproject.toml`;
    the network-doors guard scans every line of this module, docstrings included,
    so its name must not appear here.) The if-necessary-or-explicit strategy takes
    a pre-release of the named package when it
    has only pre-releases (or an exact pre-release is pinned, e.g.
    `graphban-fleet==0.18.78rc2`), and otherwise prefers a final; dependencies resolve
    to finals either way. A final fleet works with a Beta box — fleet N runs against
    the box it shipped with and any later one.
    """
    if channel == CHANNEL_STABLE:
        return _STABLE_INSTALL.format(package=package)
    if channel == CHANNEL_BETA:
        return _BETA_INSTALL.format(package=package)
    return ""


def channel_notice(fleet_version: object, box_channel: object) -> str:
    """A sentence for the drain's start line, or "" when both channels were read and agree.

    Never a refusal. The caller appends this to the CalVer detail and leaves
    `outcome` alone. An empty string keeps a matching pair's start line as the
    version sentence; the doctor names the install command on its own line.
    """
    fleet = version_channel(fleet_version)
    box = box_channel if box_channel in (CHANNEL_STABLE, CHANNEL_BETA) else CHANNEL_UNKNOWN
    if fleet == CHANNEL_UNKNOWN and box == CHANNEL_UNKNOWN:
        return "neither this gbfleet's channel nor the box's channel was read"
    if box == CHANNEL_UNKNOWN:
        return (f"the box did not say which channel it is on; this gbfleet is on {fleet}. "
                "Carrying on")
    command = install_command(box)
    if fleet == CHANNEL_UNKNOWN:
        return (f"this gbfleet's version is not Stable or Beta, and this box is on {box}. "
                "Channel alignment is advice; this drain still runs. "
                f"To follow the box: `{command}`")
    if fleet == box:
        return ""
    return (f"this gbfleet is on {fleet} and this box is on {box}. "
            "Channel alignment is advice; this drain still runs. "
            f"To follow the box: `{command}`")


def info_channel(server_info: object) -> str:
    """`release_channel` off an `initialize` serverInfo. Missing or anything else is unknown."""
    if not isinstance(server_info, dict):
        return CHANNEL_UNKNOWN
    raw = server_info.get("release_channel")
    if raw in (CHANNEL_STABLE, CHANNEL_BETA):
        return raw
    return CHANNEL_UNKNOWN


def _fleet_version() -> str:
    """This process's gbfleet version, read at call time so a test can replace it."""
    from . import __version__
    return __version__


def _with_channels(verdict: Verdict, server_info: object) -> Verdict:
    """Attach both channels and, when there is something to say, append it. Outcome stays."""
    fleet_version = _fleet_version()
    box = info_channel(server_info)
    notice = channel_notice(fleet_version, box)
    detail = verdict.detail if not notice else f"{verdict.detail}. {notice}"
    return Verdict(
        verdict.outcome, verdict.box, verdict.required, detail,
        box_channel=box, fleet_channel=version_channel(fleet_version),
    )


def judge(box_version: object, *, required: str = RELEASED_WITH) -> Verdict:
    """Compare the box's reported version with the one this gbfleet was released with."""
    shown = box_version if isinstance(box_version, str) and box_version else "(none reported)"
    need = parse_calver(required)
    if need is None:  # pragma: no cover - guarded by a test on RELEASED_WITH itself
        raise ValueError(f"RELEASED_WITH {required!r} is not a CalVer")
    have = parse_calver(box_version)
    if have is None:
        return Verdict(UNKNOWN, shown, required,
                       f"the box's version could not be read as a CalVer ({shown}); this "
                       f"gbfleet was released with box {required} and needs that or later. "
                       "Carrying on without the check")
    if have < need:
        return Verdict(TOO_OLD, shown, required,
                       f"this box runs {shown}, older than {required}, the box version this "
                       f"gbfleet was released with. Upgrade the box (Settings → This box → "
                       f"Updates) to {required} or later, or install the gbfleet release that "
                       "shipped with this box (docs/upgrading.md)")
    return Verdict(COMPATIBLE, shown, required,
                   f"box {shown} is {required} or later")


def box_version(server_info: object) -> object:
    """The version out of an MCP `initialize` reply's `serverInfo`, or None."""
    if isinstance(server_info, dict):
        return server_info.get("version")
    return None


def check(client: object) -> Verdict:
    """Ask the box over `client` (a `Graphban`) and judge the answer.

    A handshake that fails, or a client that cannot ask, is UNKNOWN with the reason in the
    detail — never COMPATIBLE. The run's own first real call reports an unreachable server
    in the words it already has; this check does not add a second refusal for it.
    """
    ask = getattr(client, "server_info", None)
    if ask is None:
        verdict = judge(None)
        return _with_channels(Verdict(
            UNKNOWN, verdict.box, verdict.required,
            verdict.detail + " (this client cannot ask the box its version)"), None)
    try:
        info = ask()
    # Broad on purpose. `ServerUnreachable` and `ProtocolError` are what a real box's failure
    # looks like, but this is an advisory read in front of a run that has its own error
    # handling for the server: any failure here must come back as UNKNOWN, with the
    # exception named, rather than end the run before it has said anything — and never as
    # COMPATIBLE. (A stand-in server that only speaks `tools/call` raises from inside its
    # transport, which is how the suite's mocks answer an `initialize` they never expected.)
    except Exception as exc:  # noqa: BLE001
        verdict = judge(None)
        return _with_channels(Verdict(
            UNKNOWN, verdict.box, verdict.required,
            f"{verdict.detail} (initialize failed: {type(exc).__name__}: {exc})"), None)
    return _with_channels(judge(box_version(info)), info)
