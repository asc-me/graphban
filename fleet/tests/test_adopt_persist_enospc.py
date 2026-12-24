"""A full /tmp must not kill the watcher: roster write failures are logged and retried."""
from __future__ import annotations

import errno
import json
from pathlib import Path

from gbfleet import adopt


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
