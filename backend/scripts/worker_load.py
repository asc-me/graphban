#!/usr/bin/env python3
"""Load the API the way a fleet does and report each worker's memory and ping delay (GRPH-3495).

Point it at a DISPOSABLE Postgres: it migrates, seeds and writes about 3,500 tickets.

    cd backend
    python scripts/worker_load.py --database-url postgresql+psycopg://postgres:postgres@localhost:55495/load

It starts `app.serve` with several workers, sends concurrent agent (MCP) calls, and prints
the RSS of every worker over time, the longest each took to answer the supervisor's ping,
and every replacement the server logged. Linux reads `/proc`; elsewhere `ps`.

`--board-reads` adds whole-board reads with large replies to the mix (GRPH-3627). After the
load it asks each worker what its memory is: Python blocks in use, and what glibc holds that
is in use against what it holds free, before and after `malloc_trim` (glibc only).

Memory is worth measuring on Linux (run it inside the backend image): the growth this was
written for is glibc's allocator, which macOS does not have.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import signal
import subprocess  # nosec B404 — starts this server and ps
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
PING = re.compile(r"PING (\d+) (\d+\.\d{3}) [01]")
MEM = re.compile(r"MEM (\{[^}]*\})")

# The supervisor is wrapped in ITS OWN process to time each ping; workers are spawned fresh
# and are not patched. `PING <pid> <seconds> <answered>` is printed for every ping.
LAUNCHER = """
import time
from uvicorn.supervisors import multiprocess as mp
_check = mp.Process._healthcheck
def timed(self, timeout):
    started = time.monotonic()
    got = _check(self, timeout)
    print("PING %s %.3f %d" % (self.pid, time.monotonic() - started, got is not None), flush=True)
    return got
mp.Process._healthcheck = timed
from app import serve
serve.main()
"""


# Put on the server's PYTHONPATH as `sitecustomize`, so every spawned worker answers SIGUSR2
# with one `MEM {json}` line. It measures and then trims, so run it after the load has ended.
PROBE = """
import ctypes, gc, json, os, signal, sys

class _Info(ctypes.Structure):
    _fields_ = [(n, ctypes.c_size_t) for n in (
        "arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks", "fsmblks",
        "uordblks", "fordblks", "keepcost")]

def _rss():
    with open("/proc/self/status") as f:
        return next(int(l.split()[1]) // 1024 for l in f if l.startswith("VmRSS:"))

def _report(*_):
    libc = ctypes.CDLL(None)
    libc.mallinfo2.restype = _Info
    before = _rss()
    gc.collect()
    info = libc.mallinfo2()
    collected = _rss()
    libc.malloc_trim(0)
    os.write(1, ("MEM " + json.dumps({
        "pid": os.getpid(), "rss_mb": before, "after_gc_mb": collected,
        "after_trim_mb": _rss(), "in_use_mb": (info.uordblks + info.hblkhd) >> 20,
        "free_held_mb": info.fordblks >> 20,
        "py_blocks": sys.getallocatedblocks()}) + "\\n").encode())

if sys.platform == "linux":
    signal.signal(signal.SIGUSR2, _report)
"""


def seed_database(items: int, open_share: float) -> str:
    """Migrate, seed, add `items` tickets with realistic bodies, and return an API key."""
    from sqlalchemy import func, select

    from app.db import SessionLocal
    from app.migrate import run_migrations
    from app.models import Item, Project, User
    from app.security.apikey import generate_api_key
    from app.seed import seed

    run_migrations()
    rng = random.Random(3495)  # nosec B311 — test data
    words = ("claim lease worker review branch commit drain fleet evidence sabotage "
             "server query index memory session thread token cluster touchpoint").split()

    def prose(n: int) -> str:
        return " ".join(rng.choice(words) for _ in range(n))

    with SessionLocal() as db:
        seed(db)
        project = db.scalars(select(Project).order_by(Project.id)).first()
        user = db.scalars(select(User).order_by(User.id)).first()
        have = db.scalar(select(func.count()).select_from(Item)
                         .where(Item.id.like("LOAD-%")))
        for n in range(have, items):
            is_open = rng.random() < open_share
            db.add(Item(
                id=f"LOAD-{n}", project_id=project.id, number=100_000 + n,
                title=prose(12), description=prose(450),
                status=rng.choice(("next", "backlog", "in_progress", "review"))
                if is_open else "done",
                tags=[rng.choice(words), rng.choice(words)],
                touchpoints=[f"backend/app/{rng.choice(words)}/{rng.choice(words)}.py"
                             for _ in range(3)],
                evidence=[{"kind": "test", "detail": prose(90), "url": "",
                           "passed": 100, "failed": 0} for _ in range(rng.randint(2, 8))],
                sort_order=n,
            ))
            if n % 500 == 499:
                db.commit()
        db.commit()
        _, raw = generate_api_key(db, user.id, "worker-load", project_id=project.id,
                                  tool_tiers=["prd", "codegraph", "fleet", "misc"],
                                  roles=["planner", "worker"])
    return raw


def call(port: int, key: str, name: str, args: dict, timeout: float = 120) -> int:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": name, "arguments": args}}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/mcp", data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=timeout) as res:  # nosec B310 — loopback
        reply = res.read()
    if b'"isError": true' in reply or b'"isError":true' in reply:
        raise RuntimeError(f"{name} refused: {reply[:300]!r}")
    return len(reply)


def one_call(port: int, key: str, items: int, rng: random.Random) -> str:
    """One call of the mix that makes up most agent-call time."""
    pick = rng.random()
    if pick < 0.30:
        name, args = "search_items", {"query": rng.choice(("claim", "memory", "zzz"))}
    elif pick < 0.40:
        name, args = "search_items", {"status": "done", "limit": 25}
    elif pick < 0.75:
        name, args = "get_item_details", {"id": f"LOAD-{rng.randrange(items)}"}
    elif pick < 0.90:
        name, args = "fleet_status", {}
    else:
        name, args = "collision_clusters", {}
    call(port, key, name, args)
    return name


def board_read(port: int, key: str, items: int, rng: random.Random) -> str:
    """A read that answers with much of the board (GRPH-3627)."""
    pick = rng.random()
    if pick < 0.5:
        name, args = "search_items", {"fields": "full", "limit": rng.choice((500, 1500, items))}
    elif pick < 0.75:
        name, args = "search_items", {"query": "claim", "fields": "full", "limit": 1000}
    else:
        name, args = "get_backlog", {"fields": "full", "limit": items}
    call(port, key, name, args, timeout=600)
    return f"{name} (board)"


def rss_mb(pid: int) -> float | None:
    status = Path(f"/proc/{pid}/status")
    try:
        if status.exists():
            for line in status.read_text().splitlines():
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)],  # nosec B603 B607 — fixed argv
                             capture_output=True, text=True).stdout.strip()
        return int(out) / 1024 if out else None
    except (OSError, ValueError):
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--database-url", required=True, help="a DISPOSABLE Postgres")
    ap.add_argument("--items", type=int, default=3500)
    ap.add_argument("--open-share", type=float, default=0.15)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--concurrency", type=int, default=24)
    ap.add_argument("--duration", type=int, default=300, help="seconds of load")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--board-reads", type=int, default=0, metavar="N",
                    help="add N callers that only make large whole-board reads")
    args = ap.parse_args()

    os.environ.update(DATABASE_URL=args.database_url, ORG_RATE_PER_MIN="0",
                      WEB_CONCURRENCY=str(args.workers), PORT=str(args.port),
                      LOG_LEVEL="INFO", JWT_SECRET="load-test-only-" + "x" * 32)
    sys.path.insert(0, str(BACKEND))
    key = seed_database(args.items, args.open_share)

    probe_dir = tempfile.mkdtemp(prefix="worker-load-probe-")
    Path(probe_dir, "sitecustomize.py").write_text(PROBE)
    os.environ["PYTHONPATH"] = os.pathsep.join(
        p for p in (probe_dir, os.environ.get("PYTHONPATH")) if p)
    server = subprocess.Popen([sys.executable, "-c", LAUNCHER], cwd=BACKEND,  # nosec B603 — fixed argv
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    pings: dict[int, float] = {}   # pid -> longest answered or unanswered ping
    notable: list[str] = []
    memory: dict[int, dict] = {}  # pid -> the probe's answer after the load
    seen: list[int] = []           # worker pids, in the order they were first pinged

    def read_log() -> None:
        # This thread must not stop: the server blocks on a full pipe. Workers and the
        # supervisor share it, so a PING can land in the middle of another line.
        for line in server.stdout:
            for report in MEM.findall(line):
                got = json.loads(report)
                memory[got.pop("pid")] = got
            found = PING.findall(line)
            for pid, secs in found:
                if int(pid) not in pings:
                    seen.append(int(pid))
                pings[int(pid)] = max(pings.get(int(pid), 0.0), float(secs))
            if not found and any(s in line for s in ("died", "reason=", "Traceback", "Error")):
                notable.append(line.rstrip()[:300])

    threading.Thread(target=read_log, daemon=True).start()

    deadline = time.monotonic() + 180
    while True:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{args.port}/health", timeout=5)  # nosec B310 — loopback
            break
        except (OSError, urllib.error.URLError):
            if server.poll() is not None or time.monotonic() > deadline:
                print("\n".join(notable), "\nthe server did not come up")
                server.kill()
                return 1
            time.sleep(1)
    time.sleep(10)  # let the sibling workers finish booting before the first sample

    stop = threading.Event()
    done: dict[str, int] = {}
    failed: list[str] = []

    def client(n: int, mix) -> None:
        rng = random.Random(n)  # nosec B311 — load mix
        while not stop.is_set():
            try:
                name = mix(args.port, key, args.items, rng)
                done[name] = done.get(name, 0) + 1
            except Exception as exc:  # noqa: BLE001 — a lost request is a result here
                failed.append(str(exc)[:200])
                time.sleep(0.5)

    samples: list[tuple[int, dict[int, float]]] = []

    def sample(at: int) -> None:
        row = {p: m for p in list(seen) if (m := rss_mb(p)) is not None}
        samples.append((at, row))
        print(f"t={at:>4}s " + " ".join(f"{p}:{m:.0f}MB" for p, m in row.items())
              + f"  calls={sum(done.values())} failed={len(failed)}", flush=True)

    sample(0)
    threads = [threading.Thread(target=client, args=(n, one_call), daemon=True)
               for n in range(args.concurrency)]
    threads += [threading.Thread(target=client, args=(-1 - n, board_read), daemon=True)
                for n in range(args.board_reads)]
    for t in threads:
        t.start()
    started = time.monotonic()
    try:
        while time.monotonic() - started < args.duration:
            time.sleep(15)
            sample(int(time.monotonic() - started))
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=610)
        if sys.platform == "linux":
            time.sleep(5)
            sample(int(time.monotonic() - started))
            for pid in list(seen):
                if rss_mb(pid) is not None:
                    os.kill(pid, signal.SIGUSR2)
            time.sleep(15)
        server.terminate()
        try:
            server.wait(timeout=30)
        except subprocess.TimeoutExpired:
            server.kill()

    print("\nworker   first MB   last MB   peak MB   longest ping s")
    for pid in seen:
        mem = [row[pid] for _, row in samples if pid in row]
        if mem:
            print(f"{pid:<8} {mem[0]:>8.0f} {mem[-1]:>9.0f} {max(mem):>9.0f} "
                  f"{pings.get(pid, 0):>16.3f}")
    for pid, got in memory.items():
        print(f"memory {pid}: " + " ".join(f"{k}={v}" for k, v in got.items()))
    print(f"\nworkers seen: {len(seen)} (configured {args.workers})")
    print(f"calls: {done}; failed: {len(failed)}")
    for line in sorted(set(failed))[:5]:
        print("  failed:", line)
    print("server lines of note:", len(notable))
    for line in notable[:20]:
        print("  ", line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
