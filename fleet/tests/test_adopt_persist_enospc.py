"""A full /tmp must not kill the watcher: roster write failures are logged and retried."""
from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from gbfleet import adopt
from gbfleet.spawn import Child
from gbfleet.supervisor import Limits, Wave, watch_tick


class _Quiet:
    def fleet_status(self) -> dict:
        return {"agents": []}

    def post_attempt(self, **payload):
        return None

    def call(self, tool, **args):
        return {}


def _boom(*a, **k):
    raise OSError(errno.ENOSPC, "No space left on device")


def test_persist_swallows_enospc_and_logs_once(tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(adopt, "emit", lambda name, **kw: events.append((name, kw)))
    monkeypatch.setattr(adopt, "save", _boom)
    p = tmp_path / "r.children.json"
    adopt._persist_failed.clear()
    adopt.persist(p, [])
    adopt.persist(p, [])
    assert [e[0] for e in events] == ["roster_write_failed"]
    assert events[0][1]["errno"] == errno.ENOSPC and events[0][1]["path"] == str(p)


def test_failed_write_keeps_old_roster_and_next_succeeds(tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(adopt, "emit", lambda name, **kw: events.append(name))
    p = tmp_path / "r.children.json"
    adopt.save(p, [])
    before = p.read_text()
    adopt._persist_failed.clear()
    real = Path.write_text
    calls = {"n": 0}

    def flaky(self, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            real(self, "{trunc", encoding="utf-8")
            raise OSError(errno.ENOSPC, "full")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", flaky)
    adopt.persist(p, [])
    assert p.read_text() == before
    assert not list(tmp_path.glob("*.tmp"))
    adopt.persist(p, [])
    assert json.loads(p.read_text())["children"] == []
    assert events == ["roster_write_failed", "roster_write_recovered"]


def test_errno_change_logs_again(tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(adopt, "emit", lambda name, **kw: events.append((name, kw)))
    p = tmp_path / "r.children.json"
    adopt._persist_failed.clear()
    codes = iter([errno.ENOSPC, errno.ENOSPC, errno.EACCES])

    def fail(*a, **k):
        code = next(codes)
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(adopt, "save", fail)
    for _ in range(3):
        adopt.persist(p, [])
    failed = [kw["errno"] for name, kw in events if name == "roster_write_failed"]
    assert failed == [errno.ENOSPC, errno.EACCES]


def test_watch_tick_survives_enospc_with_child_still_supervised(tmp_path, monkeypatch):
    """The drain-killer: watch_tick -> persist -> save raising ENOSPC."""
    monkeypatch.setattr(adopt, "emit", lambda name, **kw: None)
    monkeypatch.setattr(adopt, "save", _boom)
    adopt._persist_failed.clear()
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        child = Child(adapter="fake", worktree=tmp_path / "wt", branch="gb/w-1", base="",
                      seat_path=tmp_path / "seat.json", process=sleeper,
                      started_at=time.monotonic(), log_dir=log_dir, seat_id=None)
        children = [child]
        roster = tmp_path / "r.children.json"
        watch_tick(Wave(), children, Limits(), _Quiet(), debug=False,
                   persist=lambda: adopt.persist(roster, children))
        assert children == [child] and child.running
        assert not roster.exists()
    finally:
        sleeper.kill()
        sleeper.wait(timeout=10)
