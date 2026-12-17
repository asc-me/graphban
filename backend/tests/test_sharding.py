"""The CI shard split must run every test file exactly once across the shards."""
import json
import os
import subprocess
import sys
from pathlib import Path
from statistics import median

import pytest

from tests import sharding

_FILES = sorted(f"tests/{p.name}" for p in Path(__file__).parent.glob("test_*.py"))


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5])
def test_every_file_lands_in_exactly_one_shard(n):
    shards = sharding.partition(_FILES, n, sharding.load_weights())
    flat = [f for s in shards for f in s]
    assert sorted(flat) == _FILES and len(flat) == len(set(flat))


def test_a_file_with_no_weight_still_lands_somewhere():
    files = [*_FILES, "tests/test_brand_new_file.py"]
    shards = sharding.partition(files, 3, sharding.load_weights())
    assert sum(s.count("tests/test_brand_new_file.py") for s in shards) == 1


def test_the_split_is_balanced_by_measured_weight():
    """Loads count an unweighted file at the median, as `partition` packs it (GRPH-2405).
    Counting it at 0 made this check blind to exactly the files that drift the split."""
    w = sharding.load_weights()
    default = median(w.values())
    loads = [sum(w.get(f, default) for f in s) for s in sharding.partition(_FILES, 3, w)]
    assert max(loads) <= 1.15 * (sum(loads) / 3), loads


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
def test_a_malformed_shard_is_an_error_not_an_empty_run(bad):
    with pytest.raises(ValueError):
        sharding.parse(bad)


def test_unset_means_everything():
    assert sharding.parse(None) is None and sharding.parse("  ") is None


def _weight_gaps(files, weights, limit=25):
    """None when at most `limit` of `files` are unweighted, else the failure message.

    Unweighted is no entry OR an entry equal to the table median, rounded as the file stores
    it (GRPH-2630): `partition` already gives an unknown file the median, so a typed median
    changes nothing about the split and only silences this nudge. The median of an odd table
    is one of its entries, so a measured file can sit there too — the message says "possibly"."""
    at = round(median(weights.values()), 2) if weights else None
    missing = [f for f in files if f not in weights]
    at_median = [f for f in files if f in weights and round(weights[f], 2) == at]
    if len(missing) + len(at_median) <= limit:
        return None
    return (f"{len(missing) + len(at_median)} files are unweighted (limit {limit}); "
            f"no entry ({len(missing)}): {missing}; "
            f"at the median {at}, possibly not measured ({len(at_median)}): {at_median}. "
            "Re-measure them as REFRESHING in tests/sharding.py says; typing the median "
            "into shard_weights.json does not count as a weight.")


def test_every_test_file_has_a_weight():
    """Not a correctness rule (unknown files get the median), a freshness nudge: a file
    with no weight means the weights are due a refresh from a timed run. Reads the committed
    Postgres table, not the SQLite overlay."""
    weights = json.loads(Path(sharding.__file__).with_name("shard_weights.json").read_text())
    gaps = _weight_gaps(_FILES, weights)
    assert gaps is None, gaps


def test_a_typed_median_counts_as_unweighted():
    """GRPH-2630: more than 25 files entered at exactly the median fail the check; the same
    files at measured values do not count. Sabotage: drop the median comparison in
    `_weight_gaps` and the first assert fails."""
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
