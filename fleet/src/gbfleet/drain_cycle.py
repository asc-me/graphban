"""Record one finished drain cycle on the ledger (GRPH-2627).

The channel is the box's Updates choice, read from the same `initialize`
serverInfo as the box version (`release_channel`, only `beta` or `stable`).
Anything else, including a missing field, is empty — not Beta. The fleet
version is this process, and the CLI version is recorded when that package is
installed. A cycle that does not land is said once and is not treated as recorded.
"""
from __future__ import annotations

import importlib.metadata
import socket
from pathlib import Path

from . import __version__
from . import host_id as host_id_mod
from . import observe
from . import server_compat

_RECORDED = frozenset({server_compat.CHANNEL_BETA, server_compat.CHANNEL_STABLE})


def _recorded_channel(info: object) -> str:
    """`beta` or `stable` off serverInfo. Unknown and missing are empty, which is not Beta."""
    got = server_compat.info_channel(info)
    return got if got in _RECORDED else ""


def _cli_version() -> str:
    try:
        return importlib.metadata.version("graphban-cli")
    except importlib.metadata.PackageNotFoundError:
        return ""


def _server_info(client) -> dict:
    """One `initialize`. A failed or non-object reply is empty, not a guessed version."""
    try:
        info = client.server_info()
    except Exception:  # noqa: BLE001 — an unread box is empty, not a guess
        return {}
    return info if isinstance(info, dict) else {}


def note_finished_cycle(client, *, drain: str, stalled: bool, agent_id: str,
                        state_dir: Path | None = None) -> dict | None:
    """Post this finished cycle. None when it did not land, or when there is no drain.

    `stalled` has to be a bool. A caller that does not know is not recorded as clean.
    The channel comes from the same serverInfo as the box version.
    """
    if not (drain or "").strip() or not isinstance(stalled, bool):
        return None
    host_id = None
    if state_dir is not None:
        try:
            host_id = host_id_mod.load_or_create(state_dir)
        except OSError:
            host_id = None
    info = _server_info(client)
    try:
        return client.post_drain_cycle(
            agent_id=agent_id, drain=drain, host=socket.gethostname(), stalled=stalled,
            channel=_recorded_channel(info), fleet_version=__version__,
            box_version=str(info.get("version") or ""), cli_version=_cli_version(),
            host_id=host_id)
    except Exception as exc:  # noqa: BLE001 — a missed record is not a dead drain
        observe.emit("drain_cycle_unread",
                     detail=f"drain {drain!r}: finished cycle not recorded ({exc})")
        return None
