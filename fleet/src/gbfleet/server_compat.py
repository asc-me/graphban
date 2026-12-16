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
RELEASED_WITH = "2026.12.47"

COMPATIBLE = "compatible"
TOO_OLD = "too_old"
UNKNOWN = "unknown"

_CALVER = re.compile(r"^(\d{4})\.(\d{1,2})\.(\d+)$")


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

    @property
    def refused(self) -> bool:
        return self.outcome == TOO_OLD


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
        return Verdict(UNKNOWN, verdict.box, verdict.required,
                       verdict.detail + " (this client cannot ask the box its version)")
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
        return Verdict(UNKNOWN, verdict.box, verdict.required,
                       f"{verdict.detail} (initialize failed: {type(exc).__name__}: {exc})")
    return judge(box_version(info))
