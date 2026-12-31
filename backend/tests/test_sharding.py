"""The CI shard split must run every test file exactly once across the shards."""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from statistics import median
from types import SimpleNamespace

import pytest

from tests import sharding

_FILES = sorted(f"tests/{p.name}" for p in Path(__file__).parent.glob("test_*.py"))


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5])
@pytest.mark.pure
def test_every_file_lands_in_exactly_one_shard(n, database_refusals):
    shards = sharding.partition(_FILES, n, sharding.load_weights())
    flat = [f for s in shards for f in s]
    assert sorted(flat) == _FILES and len(flat) == len(set(flat))

    # The collection hook calls select, not partition. Exercise that boundary
    # with multiple IDs in each file, including parameters, in collection order.
    items = [SimpleNamespace(nodeid=f"{path}::test_case[{i}]") for path in _FILES for i in (1, 2)]
    assert sharding.select(iter(items), None) == (items, [])
    for k, files in enumerate(shards, 1):
        kept, dropped = sharding.select(iter(items), f"{k}/{n}")
        mine = set(files)
        assert kept == [it for it in items if it.nodeid.split("::")[0] in mine]
        assert dropped == [it for it in items if it.nodeid.split("::")[0] not in mine]

    # Exercise the real autouse _clean_database fixture. A stale read of the
    # previous test's rows must fail even without an explicit database fixture.
    from app.db import engine

    with pytest.raises(pytest.fail.Exception, match="Database access in a pure test"):
        with engine.connect():
            pass
    # Refused at the pool, before any driver is asked: that is what stops a connection
    # the previous test left checked in. Sabotage: drop the `Pool.connect` patch in
    # `_database_refused` and the driver refuses instead, so this names the wrong seam.
    assert database_refusals.take() == ["Pool.connect"]


@pytest.mark.pure
def test_raw_drivers_also_refuse_database_access(database_refusals):
    import sqlite3

    import psycopg

    for connect in (sqlite3.connect, sqlite3.dbapi2.connect, psycopg.connect):
        with pytest.raises(pytest.fail.Exception, match="Database access in a pure test"):
            connect(":memory:")
    assert database_refusals.take() == ["sqlite3.connect", "sqlite3.dbapi2.connect", "psycopg.connect"]


@pytest.mark.pure
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("caught", [False, True])
def test_a_refusal_off_the_test_thread_still_fails_the_pure_test(refuse_database, caught):
    """The refusal raises in the thread that made the call, so a session opened in a worker
    thread left the mislabelled test green: with only a warning when the thread died of it,
    with nothing at all when the thread caught it (`decompose._work` catches BaseException).
    The guard's exit is what fails the test. Sabotage: drop the `left` check at the end of
    `_database_refused` and both cases DID NOT RAISE."""
    from app.db import SessionLocal
    from app.models import Project

    def go():
        try:
            with SessionLocal() as db:
                db.add(Project(id="thr", name="n", tag="T"))
                db.commit()
        except BaseException:
            if not caught:
                raise

    with pytest.raises(pytest.fail.Exception, match="did not fail the test") as failed:
        with refuse_database():
            thread = threading.Thread(target=go, name="off-thread")
            thread.start()
            thread.join()
    assert "Pool.connect in off-thread" in str(failed.value)


def test_a_connection_already_in_the_pool_is_refused(refuse_database):
    """Unmarked on purpose: it commits a row, which leaves its connection checked in, and
    only then arms the guard — the state a pure test inherits from the test before it.
    Checking that connection out calls no driver, so the driver patches never see it.
    Sabotage: drop the `Pool.connect` patch in `_database_refused` and the read below
    succeeds and returns the leaked row."""
    from app.db import SessionLocal, engine
    from app.models import Project

    with SessionLocal() as db:
        db.add(Project(id="k", name="leaked", tag="K"))
        db.commit()
    assert engine.pool.checkedin() >= 1
    with refuse_database() as refusals:
        with pytest.raises(pytest.fail.Exception, match="Database access in a pure test"):
            with SessionLocal() as db:
                db.get(Project, "k")
        assert refusals.take() == ["Pool.connect"]


@pytest.mark.parametrize("name", ["first", "second"])
def test_unmarked_cases_can_commit_the_same_key_in_either_order(name):
    from app.db import SessionLocal
    from app.models import Project

    key = "snapshot-isolation"
    with SessionLocal() as db:
        assert db.get(Project, key) is None
        db.add(Project(id=key, name=name, tag="ISO"))
        db.commit()
    with SessionLocal() as db:
        assert db.get(Project, key).name == name


def _ci_jobs():
    import yaml

    path = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]


def _matrix_count(job):
    """The job's shard count, having checked the matrix and `k/N` agree on it."""
    shards = job["strategy"]["matrix"]["shard"]
    assert shards == list(range(1, len(shards) + 1)), shards
    assert job["env"][sharding.ENV] == "${{ matrix.shard }}/" + str(len(shards))
    assert job["name"].endswith("(${{ matrix.shard }}/" + str(len(shards)) + ")")
    return len(shards)


@pytest.mark.pure
def test_postgres_runs_as_four_balanced_shards(monkeypatch):
    """GRPH-3531: three Postgres shards had grown to nearly the 15-minute pytest bound.

    Weighed with the Postgres table, not the SQLite overlay this run may be using.
    Sabotage: put the backend-postgres matrix back to `[1, 2, 3]` and the count fails."""
    n = _matrix_count(_ci_jobs()["backend-postgres"])
    assert n == 4
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@h/db")
    w = sharding.load_weights()
    shards = sharding.partition(_FILES, n, w)
    assert len(shards) == n
    assert sorted(f for s in shards for f in s) == _FILES
    default = median(w.values())
    loads = [sum(w.get(f, default) for f in s) for s in shards]
    assert max(loads) <= 1.10 * (sum(loads) / n), loads


@pytest.mark.pure
def test_sqlite_stays_at_three_shards_and_the_ratchet_merges_three():
    """GRPH-3531 split Postgres only. Sabotage: change `--shards 3` in the ratchet job."""
    jobs = _ci_jobs()
    n = _matrix_count(jobs["backend-sqlite"])
    assert n == 3
    merge = [s["run"].split() for s in jobs["backend-sqlite-ratchet"]["steps"]
             if "schema_probe.py merge" in (s.get("run") or "")]
    assert len(merge) == 1
    assert merge[0][merge[0].index("--shards") + 1] == str(n)


@pytest.mark.pure
def test_the_backend_shard_time_limits_are_unchanged():
    """The limits are the owner's: more shards, not a longer bound (GRPH-3531)."""
    jobs = _ci_jobs()
    for name in ("backend-sqlite", "backend-postgres"):
        assert jobs[name]["timeout-minutes"] == 30, name
        step = [s for s in jobs[name]["steps"] if s.get("name") == "pytest (this shard)"]
        assert [s.get("timeout-minutes") for s in step] == [15], name
    assert "backend-postgres" in jobs["ci"]["needs"]


@pytest.mark.pure
def test_a_file_with_no_weight_still_lands_somewhere():
    files = [*_FILES, "tests/test_brand_new_file.py"]
    shards = sharding.partition(files, 3, sharding.load_weights())
    assert sum(s.count("tests/test_brand_new_file.py") for s in shards) == 1


@pytest.mark.pure
def test_the_split_is_balanced_by_measured_weight():
    """Loads count an unweighted file at the median, as `partition` packs it (GRPH-2405).
    Counting it at 0 made this check blind to exactly the files that drift the split."""
    w = sharding.load_weights()
    default = median(w.values())
    loads = [sum(w.get(f, default) for f in s) for s in sharding.partition(_FILES, 3, w)]
    assert max(loads) <= 1.15 * (sum(loads) / 3), loads


@pytest.mark.pure
def test_every_process_computes_the_same_split():
    """Each CI shard is a separate process and they never talk, so "exactly one shard" holds
    only if the partition is a pure function of the file list. Anything seeded per process
    (`hash()` under PYTHONHASHSEED, set iteration order) would let a file land in two shards
    or none, and every shard would still pass this file's in-process checks."""
    code = ("import json; from tests import sharding as s; "
            "print(json.dumps(s.partition(json.loads(input()), 3, s.load_weights())))")
    backend = Path(__file__).parent.parent
    files = [*_FILES, "tests/test_brand_new_file.py"]
    runs = {
        subprocess.run([sys.executable, "-c", code], input=json.dumps(files), cwd=backend,
                       env={**os.environ, "PYTHONHASHSEED": seed},
                       capture_output=True, text=True, check=True).stdout
        for seed in ("1", "2", "3")
    }
    assert len(runs) == 1, "the shard split depends on the process — shards would disagree"


@pytest.mark.parametrize("bad", ["0/3", "4/3", "x/3", "3", "1/0"])
@pytest.mark.pure
def test_a_malformed_shard_is_an_error_not_an_empty_run(bad):
    with pytest.raises(ValueError):
        sharding.parse(bad)


@pytest.mark.pure
def test_unset_means_everything():
    assert sharding.parse(None) is None and sharding.parse("  ") is None


def _weight_gaps(files, weights, limit=25):
    """None when at most `limit` of `files` are unweighted, else the failure message.

    Unweighted is no entry OR an entry equal to the table median, rounded as the file stores
    it (GRPH-2630): `partition` already gives an unknown file the median, so a typed median
    changes nothing about the split and only silences this nudge. The median of an odd table
    is one of its entries, so a measured file can sit there too — the message says "possibly"."""
    missing, at_median, at = sharding.unweighted_split(files, weights)
    if len(missing) + len(at_median) <= limit:
        return None
    return (f"{len(missing) + len(at_median)} files are unweighted (limit {limit}); "
            f"no entry ({len(missing)}): {missing}; "
            f"at the median {at}, possibly not measured ({len(at_median)}): {at_median}. "
            "Re-measure them as REFRESHING in tests/sharding.py says; typing the median "
            "into shard_weights.json does not count as a weight.")


def _decoy_weights():
    """Measured stand-ins whose median is 51.0, so a fixture file is not sitting on it."""
    return {f"tests/test_ref_{i}.py": float(i) for i in range(1, 102)}


@pytest.mark.pure
def test_every_test_file_has_a_weight():
    """A pull request is not failed by main's unweighted count (GRPH-2771).

    Main already has 25 unweighted files — the old limit — and the PR adds one more with
    no weight. The head is 26, which is what used to fail this test for a change the PR
    did not cause. The verdict stays green and the summary names only the new file.
    Sabotage: in `pr_weight_verdict`, set `failed = head_count > limit` and this assert
    on `failed` goes red.
    """
    base = [f"tests/test_main_{i}.py" for i in range(25)]
    new = "tests/test_added_by_pr.py"
    weights = _decoy_weights()
    verdict = sharding.pr_weight_verdict(base, [*base, new], weights, weights)
    assert verdict["failed"] is False
    assert verdict["main_unweighted_count"] == 25
    assert verdict["main_over_limit"] is False
    assert verdict["head_unweighted_count"] == 26
    assert verdict["new_unweighted"] == [new]
    summary = sharding.weight_summary(verdict)
    assert new in summary and "not failed" in summary
    assert "test_main_0.py" not in summary


@pytest.mark.pure
def test_main_past_25_does_not_fail_the_pr():
    """Passing 25 is more than 25, and it still does not fail the pull request.

    It is the signal CI uses to file one refresh item. The PR's new file is named; main's
    twenty-six are not listed as the PR's."""
    base = [f"tests/test_main_{i}.py" for i in range(26)]
    new = "tests/test_added_by_pr.py"
    weights = _decoy_weights()
    verdict = sharding.pr_weight_verdict(base, [*base, new], weights, weights)
    assert verdict["failed"] is False
    assert verdict["main_unweighted_count"] == 26
    assert verdict["main_over_limit"] is True
    assert verdict["new_unweighted"] == [new]
    summary = sharding.weight_summary(verdict, item_key="GRPH-L-refresh")
    assert "Refresh item: GRPH-L-refresh" in summary
    assert "Main has 26 unweighted" in summary
    # Nothing named, and no note, must not read as "no item was needed".
    assert "No refresh item was named" in sharding.weight_summary(verdict)


@pytest.mark.pure
def test_a_new_file_typed_at_the_median_is_named_and_a_measured_one_is_not():
    weights = _decoy_weights()
    at = round(median(weights.values()), 2)
    typed = "tests/test_typed_median.py"
    measured = "tests/test_measured_new.py"
    head_weights = {**weights, typed: at, measured: 7.25}
    assert round(median(head_weights.values()), 2) == at
    verdict = sharding.pr_weight_verdict(
        [], [typed, measured], weights, head_weights)
    assert verdict["failed"] is False
    assert verdict["new_unweighted"] == [typed]
    assert measured not in sharding.weight_summary(verdict)


@pytest.mark.pure
def test_ci_warns_about_shard_weights_without_failing_the_gate():
    """The warning is a step in the existing `ci` job, not a new job, and it cannot turn
    a green suite red: `continue-on-error` plus a script that exits 0."""
    yml = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml").read_text()
    start = yml.index("name: Warn when shard weights are stale")
    step = yml[start:yml.index("name: Record the commit this run observed", start)]
    assert "scripts/shard_weight_refresh.py" in step
    assert "if: always()" in step
    assert "continue-on-error: true" in step
    assert "${{" not in step.split("run:", 1)[1]


@pytest.mark.pure
def test_a_typed_median_counts_as_unweighted():
    """GRPH-2630: more than 25 files entered at exactly the median fail the check; the same
    files at measured values do not count. Sabotage: drop the median comparison in
    `unweighted_split` and the first assert fails."""
    base = {f"tests/test_ref_{i}.py": float(i) for i in range(1, 102)}  # median 51.0
    typed = [f"tests/test_typed_{i}.py" for i in range(26)]
    guessed = {**base, **{f: 51.0 for f in typed}}
    assert round(median(guessed.values()), 2) == 51.0
    msg = _weight_gaps(typed, guessed)
    assert msg is not None and "at the median 51.0, possibly not measured (26)" in msg
    assert "no entry (0)" in msg and "REFRESHING" in msg
    measured = {**base, **{f: 7.1 + i for i, f in enumerate(typed)}}
    assert round(median(measured.values()), 2) not in {measured[f] for f in typed}
    assert _weight_gaps(typed, measured) is None
    assert "no entry (26)" in _weight_gaps(typed, base)


@pytest.mark.pure
def test_sqlite_overlays_its_own_outliers(monkeypatch):
    """GRPH-1968: one file is ~60x heavier on SQLite than its Postgres weight, which left SQLite
    shard 1/3 twice as long as the others. The overlay applies on SQLite only, so the Postgres
    split is untouched. Sabotage: drop the `update` in `load_weights` and the SQLite figure is
    the Postgres one again."""
    import json as _json

    sqlite_only = _json.loads((Path(sharding.__file__).with_name("shard_weights_sqlite.json"))
                              .read_text())
    assert sqlite_only, "the overlay is empty — nothing here is engine-specific any more"
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@h/db")
    pg = sharding.load_weights()
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./.pytest.db")
    lite = sharding.load_weights()
    for f, w in sqlite_only.items():
        assert lite[f] == w and pg.get(f) != w
    assert {k: v for k, v in lite.items() if k not in sqlite_only} == \
        {k: v for k, v in pg.items() if k not in sqlite_only}
