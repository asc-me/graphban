"""Record one finished drain cycle on the ledger (GRPH-2627).

The host says which channel its box is on (`GRAPHBAN_RELEASE_CHANNEL`, `beta` or
`stable`; anything else, including unset, is empty — not Beta), the fleet version it
is running, the box version `initialize` reported, and the CLI version if that package
is installed. A cycle that does not land is said once and is not treated as recorded.
"""
from __future__ import annotations

import importlib.metadata
import os
import socket
from pathlib import Path

from . import __version__
from . import host_id as host_id_mod
from . import observe

_CHANNELS = frozenset({"beta", "stable"})


def box_channel() -> str:
    """The channel this box said it is on. Empty means it did not say, which is not Beta."""
    raw = (os.environ.get("GRAPHBAN_RELEASE_CHANNEL") or "").strip().lower()
    return raw if raw in _CHANNELS else ""


def _cli_version() -> str:
    try:
        return importlib.metadata.version("graphban-cli")
    except importlib.metadata.PackageNotFoundError:
        return ""


def _box_version(client) -> str:
    try:
        info = client.server_info()
    except Exception:  # noqa: BLE001 — an unread box version is empty, not a guess
        return ""
    if not isinstance(info, dict):
        return ""
    return str(info.get("version") or "")


def note_finished_cycle(client, *, drain: str, stalled: bool, agent_id: str,
                        state_dir: Path | None = None) -> dict | None:
    """Post this finished cycle. None when it did not land, or when there is no drain.

    `stalled` has to be a bool. A caller that does not know is not recorded as clean.
    """
    if not (drain or "").strip() or not isinstance(stalled, bool):
        return None
    host_id = None
    if state_dir is not None:
        try:
            host_id = host_id_mod.load_or_create(state_dir)
        except OSError:
            host_id = None
    try:
        return client.post_drain_cycle(
            agent_id=agent_id, drain=drain, host=socket.gethostname(), stalled=stalled,
            channel=box_channel(), fleet_version=__version__,
            box_version=_box_version(client), cli_version=_cli_version(),
            host_id=host_id)
    except Exception as exc:  # noqa: BLE001 — a missed record is not a dead drain
        observe.emit("drain_cycle_unread",
                     detail=f"drain {drain!r}: finished cycle not recorded ({exc})")
        return None
