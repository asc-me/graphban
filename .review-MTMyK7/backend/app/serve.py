"""The production entrypoint, whose only job is to configure logging BEFORE uvicorn speaks.

`configure_logging()` runs in the app's lifespan, which is after uvicorn has already logged
"Started server process" and "Waiting for application startup." — so with LOG_JSON=true those
two lines went out as plain text on an otherwise-JSON stream. Measured: 2 non-JSON lines per
boot, and they are the two an operator most wants when a box is failing to start. An ingester
that drops malformed lines loses the only evidence the process came up at all.

`log_config=None` tells uvicorn not to call `dictConfig(LOGGING_CONFIG)`, so the handler
installed here stays authoritative from the first line rather than being layered over.

`configure_logging` still reparents uvicorn's loggers itself, and that is not redundant: the
`uvicorn` CLI is what docker-compose and every dev shell use, and there uvicorn's dictConfig
does run. This module makes the container's boot lines match; that loop makes the CLI's match.
"""
from __future__ import annotations

import ctypes
import logging
import os
import threading
import time
from pathlib import Path

import uvicorn
from uvicorn.supervisors import multiprocess

from app.config import settings
from app.observability import configure_logging


def effective_workers() -> int:
    """`WEB_CONCURRENCY`, defaulting to min(4, cpu_count); SQLite is always 1 because
    several writer processes on one file risk "database is locked" (GRPH-1241)."""
    if settings.is_sqlite:
        if settings.web_concurrency > 1:
            logging.getLogger("graphban.serve").warning(
                "WEB_CONCURRENCY=%d ignored: SQLite supports one worker", settings.web_concurrency)
        return 1
    if settings.web_concurrency > 0:
        return settings.web_concurrency
    return min(4, os.cpu_count() or 1)


#: glibc gives busy threads arenas of their own, up to eight per core, and keeps what each
#: one freed. Under the load in `scripts/worker_load.py` four workers held 600-760 MB each
#: with glibc's default and 380-450 MB with two arenas (GRPH-3495).
MALLOC_ARENAS = 2
_M_ARENA_MAX = -8  # glibc's <malloc.h>


def limit_malloc_arenas() -> None:
    """Cap glibc's arenas, unless the operator set `MALLOC_ARENA_MAX` themselves.

    The variable is for the workers, which are new processes and read it as they start.
    `mallopt` is for the one-worker case, which serves from this process. Elsewhere than
    glibc there is no `mallopt`, and nothing reads the variable."""
    if os.environ.get("MALLOC_ARENA_MAX"):
        return
    os.environ["MALLOC_ARENA_MAX"] = str(MALLOC_ARENAS)
    try:
        ctypes.CDLL(None).mallopt(_M_ARENA_MAX, MALLOC_ARENAS)
    except (OSError, AttributeError):
        pass


#: How often each API worker hands freed memory back to the kernel (GRPH-3627).
MALLOC_TRIM_SECONDS = 10.0
_trimmer: threading.Thread | None = None


def start_malloc_trim(interval: float = MALLOC_TRIM_SECONDS) -> threading.Thread | None:
    """Call glibc's `malloc_trim` every `interval` seconds in this process.

    A large board read allocates hundreds of MB and frees nearly all of it, and glibc keeps
    what it freed: capping arenas does not make it give that back. Under `worker_load.py
    --board-reads` a worker held 939 MB with 69 MB in use, and one trim left 379 MB.

    Started by the app's lifespan, so once in every worker. None where there is no
    `malloc_trim` (not glibc)."""
    global _trimmer
    if _trimmer is not None and _trimmer.is_alive():
        return _trimmer
    try:
        trim = ctypes.CDLL(None).malloc_trim
    except (OSError, AttributeError, TypeError):
        return None

    def run() -> None:
        pause = threading.Event()
        while not pause.wait(interval):
            trim(0)  # ctypes releases the GIL for the call

    _trimmer = threading.Thread(target=run, name="graphban-malloc-trim", daemon=True)
    _trimmer.start()
    return _trimmer


def _rss_mb(pid: int) -> int | None:
    """Resident memory in MB from `/proc`, or None where it cannot be read."""
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def explain_replacements() -> None:
    """Make uvicorn's supervisor say why it replaced a worker (GRPH-3495).

    It logs "Child process [N] died" for a worker it killed for not answering and for one
    that had already exited. These wrappers note which it was at the check that fails, and
    log it at the `join` that follows, when the exit code is known. Memory is the last
    reading taken while the worker answered: an exited one has none left to read."""
    process = multiprocess.Process
    if getattr(process, "_graphban_explains", False):
        return
    start, is_alive, join = process.start, process.is_alive, process.join

    def noted_start(self) -> None:
        self._born = time.monotonic()
        start(self)

    def noted_is_alive(self, timeout: float = 5) -> bool:
        exited = not self.process.is_alive()
        if not exited and is_alive(self, timeout):
            self._rss = _rss_mb(self.pid)
            return True
        # It can also die while the ping waits; that one exited rather than hung.
        exited = exited or not self.process.is_alive()
        self._replaced = ("exited" if exited else "unresponsive",
                          getattr(self, "_rss", None) if exited else _rss_mb(self.pid))
        return False

    def noted_join(self) -> None:
        join(self)
        replaced = self.__dict__.pop("_replaced", None)
        if replaced is None:
            return
        reason, rss = replaced
        born = getattr(self, "_born", None)
        age = None if born is None else round(time.monotonic() - born, 1)
        what = ("had already exited" if reason == "exited"
                else f"did not answer the ping within {self.config.timeout_worker_healthcheck}s"
                     " and was killed")
        logging.getLogger("graphban.serve").warning(
            "Worker [%s] %s: reason=%s exit_code=%s age_s=%s rss_mb=%s",
            self.pid, what, reason, self.exitcode,
            "unknown" if age is None else age, "unknown" if rss is None else rss,
            extra={"worker": {"pid": self.pid, "reason": reason, "exit_code": self.exitcode,
                              "age_s": age, "rss_mb": rss}})

    process.start, process.is_alive, process.join = noted_start, noted_is_alive, noted_join
    process._graphban_explains = True


def main() -> None:
    configure_logging()
    limit_malloc_arenas()
    explain_replacements()
    uvicorn.run(
        "app.main:app",
        # The native units set HOST from `--bind`, loopback by default (GRPH-3577). A
        # container sets no HOST and has to listen on every interface: Caddy and the
        # published port reach the API from outside its network namespace.
        host=os.environ.get("HOST") or "0.0.0.0",  # noqa: S104  # nosec B104
        port=int(os.environ.get("PORT", "8000")),
        log_config=None,
        workers=effective_workers(),
        timeout_worker_healthcheck=settings.worker_healthcheck_timeout_seconds,
    )


if __name__ == "__main__":
    main()
