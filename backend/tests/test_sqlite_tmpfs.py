"""GRPH-2965: CI's SQLite test database must be on tmpfs, not the checkout's disk.

On the loaded self-hosted host, SQLite commits to a database in the checkout (ext4) blocked
for minutes. `test_item_reach.py::test_command_shaped_prose_is_refused_without_an_acknowledgement`
timed out at 60 s from disk and passed in 7 s from tmpfs. CI sets
GB_SQLITE_REQUIRE_TMPFS=1, and conftest refuses a database that is off tmpfs. The workflow's
half is held in test_ci_shape.py.

Sabotage, the call: delete the `GB_SQLITE_REQUIRE_TMPFS` block from tests/conftest.py and
`test_conftest_refuses_a_database_in_the_checkout` fails.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

from tests.dbnames import sqlite_off_disk_refusal

BACKEND = Path(__file__).resolve().parents[1]
CHECKOUT = "/work/repo"
MOUNTS = textwrap.dedent("""\
    /dev/nvme0n1p2 / ext4 rw,relatime 0 0
    tmpfs /dev/shm tmpfs rw,nosuid,nodev 0 0
    tmpfs /tmp tmpfs rw 0 0
    /dev/sdb1 /tmp/disk ext4 rw 0 0
    tmpfs /mnt/with\\040space tmpfs rw 0 0
""")


def test_a_database_on_tmpfs_is_accepted():
    assert sqlite_off_disk_refusal("sqlite:////dev/shm/ci-1-1-2/.pytest.db", MOUNTS,
                                   CHECKOUT) is None
    assert sqlite_off_disk_refusal("sqlite:////dev/shm/ci/.pytest_gw3.db", MOUNTS,
                                   CHECKOUT) is None
    assert sqlite_off_disk_refusal("sqlite:////mnt/with space/x.db", MOUNTS, CHECKOUT) is None


def test_a_database_on_disk_is_refused_and_named():
    reason = sqlite_off_disk_refusal("sqlite:////var/lib/x/.pytest.db", MOUNTS, CHECKOUT)
    assert reason and "ext4" in reason and "/var/lib/x/.pytest.db" in reason, reason


def test_the_longest_mount_wins():
    # /tmp is tmpfs, but /tmp/disk is a disk mounted inside it.
    reason = sqlite_off_disk_refusal("sqlite:////tmp/disk/a.db", MOUNTS, CHECKOUT)
    assert reason and "ext4" in reason and "/tmp/disk" in reason, reason
    # A sibling sharing the prefix is not inside that mount.
    assert sqlite_off_disk_refusal("sqlite:////tmp/diskette/a.db", MOUNTS, CHECKOUT) is None


def test_a_database_in_the_checkout_is_refused_even_on_tmpfs():
    mounts = MOUNTS + "tmpfs /work tmpfs rw 0 0\n"
    reason = sqlite_off_disk_refusal("sqlite:////work/repo/backend/.pytest.db", mounts, CHECKOUT)
    assert reason and "inside the checkout" in reason, reason


def test_non_file_urls_are_not_judged():
    assert sqlite_off_disk_refusal("postgresql+psycopg://u@h/db", MOUNTS, CHECKOUT) is None
    assert sqlite_off_disk_refusal("sqlite:///:memory:", MOUNTS, CHECKOUT) is None


def test_conftest_refuses_a_database_in_the_checkout(tmp_path):
    """The call: a real pytest with this repository's conftest, the flag set, and the
    database in the checkout must not run a single test."""
    root = tmp_path / "inner"
    root.mkdir()
    case = root / "test_case.py"
    case.write_text("def test_never_runs():\n    pass\n")
    env = dict(os.environ)
    env["DATABASE_URL"] = f"sqlite:///{BACKEND / '.pytest_grph2965_probe.db'}"
    env["GB_SQLITE_REQUIRE_TMPFS"] = "1"
    for name in ("PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT", "GRAPHBAN_TEST_SHARD",
                 "GB_SCHEMA_PROBE_DIR", "GB_STACKDUMP_DIR", "PYTEST_CURRENT_TEST"):
        env.pop(name, None)
    try:
        run = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "tests.conftest", "-p",
             "no:cacheprovider", "-p", "no:xdist", "--rootdir", str(root), "--confcutdir",
             str(root), "-c", os.devnull, str(case)],
            cwd=BACKEND, env=env, capture_output=True, text=True, timeout=240)
    finally:
        for leftover in BACKEND.glob(".pytest_grph2965_probe.db*"):
            leftover.unlink(missing_ok=True)
    out = run.stdout + run.stderr
    assert run.returncode != 0, out
    assert "GB_SQLITE_REQUIRE_TMPFS=1 but" in out and "inside the checkout" in out, out
    assert "1 passed" not in out, out
