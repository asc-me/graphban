"""Tell an arbiter child that ran out of quota or was signed out from one that just exited
(GRPH-3432, GRPH-P163).

The server pauses the arbiter on an `out_of_quota` or `signed_out` ending and adds no try. Only
the watcher can see why a child ended, so it reads the end of the child's stdout file.

What is read, and only that: the harness's own FINAL result record, and only when it is flagged
as an error. The child's log also holds text it read from tickets; a ticket that says "quota
exceeded" lives in a normal result, never in an error one, so it pauses nothing. The words are
matched by the adapter's own `account_limit` and spawn's auth marks, the ones build children
already use; there is no second list. Nothing from the log leaves this module except the kind and
a reset instant we computed.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

OUT_OF_QUOTA = "out_of_quota"
SIGNED_OUT = "signed_out"

#: The last part of a file we read: the final record is at the end.
_TAIL_BYTES = 256 * 1024

_RESET = re.compile(r"resets?\s+(\d{1,2})(?::(\d{2}))?\s*([ap]m)\s*(?:\(([\w/+\-]+)\))?", re.I)


def _tail(path: Path) -> str:
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - _TAIL_BYTES))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def reset_time(said: str, now: datetime) -> str:
    """The next time of day the vendor said it resets, as an ISO instant, or "". A phrase this
    cannot read gives "": the server then pauses for its default."""
    found = _RESET.search(said or "")
    if not found:
        return ""
    hour, minute, half, zone = int(found[1]), int(found[2] or 0), found[3].lower(), found[4]
    if not 1 <= hour <= 12:
        return ""
    hour = hour % 12 + (12 if half == "pm" else 0)
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(zone) if zone else now.astimezone().tzinfo or timezone.utc
    except Exception:  # an unknown zone name
        return ""
    local = now.astimezone(tz)
    at = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if at <= local:
        at += timedelta(days=1)
    return at.astimezone(timezone.utc).isoformat()


def classify(stdout_path: Path, harness: str, *, now: datetime | None = None) -> tuple[str, str]:
    """`(ending, reset_at)`: `out_of_quota` or `signed_out` with the reset instant ("" when the
    harness gave none), or `("", "")` for anything else."""
    from .adapters import ADAPTERS, result_record
    from .spawn import _VENDOR_AUTH_MARKS

    record = result_record(_tail(stdout_path))
    if not record or record.get("is_error") is not True:
        return "", ""
    said = record.get("result")
    if not isinstance(said, str) or not said.strip():
        return "", ""
    adapter = ADAPTERS.get(harness)
    if adapter is not None:
        limit = adapter.account_limit(said, "")
        if limit:
            return OUT_OF_QUOTA, reset_time(limit, now or datetime.now(timezone.utc))
    if any(mark in said for mark in _VENDOR_AUTH_MARKS):
        return SIGNED_OUT, ""
    return "", ""
