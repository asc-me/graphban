"""`app.serve` listens where `HOST` says, and on every interface without it (GRPH-3577)."""
from __future__ import annotations

import os
import pathlib
import plistlib
import shutil
import socket
import subprocess
import sys
import time
from unittest import mock

import pytest

from app import serve

BACKEND = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND.parent / "scripts"))
import graphban_service as gs  # noqa: E402
import graphban_systemd as gsd  # noqa: E402


@pytest.mark.parametrize("env, expected", [
    ("127.0.0.1", "127.0.0.1"), (None, "0.0.0.0"), ("", "0.0.0.0"),
])
def test_the_host_handed_to_uvicorn(monkeypatch, env, expected):
    if env is None:
        monkeypatch.delenv("HOST", raising=False)
    else:
        monkeypatch.setenv("HOST", env)
    with mock.patch.object(serve.uvicorn, "run") as run, \
            mock.patch.object(serve, "configure_logging"), \
            mock.patch.object(serve, "limit_malloc_arenas"), \
            mock.patch.object(serve, "explain_replacements"):
        serve.main()
    assert run.call_args.kwargs["host"] == expected


def _systemd_env(port: int, capsys) -> dict[str, str]:
    assert gsd.main(["unit", "--port", str(port)]) == 0
    lines = capsys.readouterr().out.splitlines()
    return dict(line.removeprefix("Environment=").split("=", 1)
                for line in lines if line.startswith("Environment="))


def _launchd_env(port: int, capsys) -> dict[str, str]:
    assert gs.main(["plist", "--port", str(port)]) == 0
    return plistlib.loads(capsys.readouterr().out.encode())["EnvironmentVariables"]


def _listening_addresses(port: int) -> set[str]:
    """The local addresses with a listener on `port`, as the kernel reports them."""
    proc = pathlib.Path("/proc/net/tcp")
    if proc.exists():
        found = set()
        for table in (proc, pathlib.Path("/proc/net/tcp6")):
            if not table.exists():
                continue
            for row in table.read_text().splitlines()[1:]:
                fields = row.split()
                address, hex_port = fields[1].split(":")
                if fields[3] == "0A" and int(hex_port, 16) == port:
                    # IPv4 is one little-endian word.
                    found.add(socket.inet_ntoa(bytes.fromhex(address)[::-1])
                              if len(address) == 8 else f"ipv6:{address}")
        return found
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    out = subprocess.run([lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fn"],
                         capture_output=True, text=True).stdout
    return {line[1:].rsplit(":", 1)[0] for line in out.splitlines() if line.startswith("n")}


@pytest.mark.parametrize("unit_env", [_systemd_env, _launchd_env],
                         ids=["systemd", "launchd"])
def test_a_default_native_unit_listens_on_loopback_only(unit_env, capsys, tmp_path):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if k != "HOST"}
    env.update(unit_env(port, capsys))
    # An empty database of its own, and a cwd with no `.env` in it.
    env.update(DATABASE_URL=f"sqlite:///{tmp_path / 'serve.db'}",
               SEED_ON_START="false", PYTHONPATH=str(BACKEND))
    log = tmp_path / "serve.log"
    with log.open("wb") as out:
        child = subprocess.Popen([sys.executable, "-m", "app.serve"], env=env,
                                 cwd=tmp_path, stdout=out, stderr=subprocess.STDOUT)
    try:
        # No wall-clock budget: how long a loaded host takes to start says nothing
        # about the bind address. A child that exits before binding still fails here.
        while not (addresses := _listening_addresses(port)):
            assert child.poll() is None, log.read_text()[-3000:]
            time.sleep(0.2)
        assert addresses == {"127.0.0.1"}
    finally:
        child.terminate()
        try:
            child.wait(timeout=20)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
