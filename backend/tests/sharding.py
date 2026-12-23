"""Split the suite across CI runners by test FILE (2026-11-01).

`GRAPHBAN_TEST_SHARD=k/N` (1-based) keeps only the files packed into shard k of N. Unset,
everything runs: local runs and any job that does not ask are unaffected.

Packing is largest-first onto the least-loaded shard, by the per-file seconds in
`shard_weights.json` (measured setup+call in a SERIAL Postgres run — see REFRESHING below).
A file that is not in the weights yet gets the median weight, so a new test file still lands
in exactly one shard; refresh the weights when the split drifts out of balance. Every shard
computes the same partition from the same collected file list, which is what makes "exactly
one shard" hold without the shards talking to each other.

By file, not by test, so a module's fixtures are built once per run, not once per shard.

A typed median is not a weight (GRPH-2630). `test_every_test_file_has_a_weight` counts a file
as unweighted when it has no entry OR its entry equals the table median (rounded as the file
stores it): `partition` already gives an unknown file the median, so typing it changes nothing
about the split and only silences the nudge. The median of an odd-sized table is always one of
its entries, so at least one measured file sits there too; the limit of 25 absorbs those, and
the check calls them "possibly not measured", not guesses. Measure the file as below instead.

REFRESHING (GRPH-1903). Time one SERIAL Postgres process over a large selection of files,
summing `report.duration` where `report.when in ("setup", "call")`, and keep the median of
three passes. Two ways to get a number that looks measured and is not:

- Not `-n 4`. This docstring used to say "4 workers", and that was never the committed
  scale: three seats measured a small `-n 4` selection 2.4x-7.6x off the committed values
  and not consistently in one direction, so it is contention noise, not a scale.
- Not one file at a time. Session-scoped setup lands on whichever file pays it, so a file
  measured ALONE reads heavy: `tests/test_stale_blocker.py` is 5.91s alone and 2.13s inside
  a 35-file session. CI runs ~173 files per shard in one `-n auto` process, so the
  in-session figure is the CI-faithful one.

The committed numbers are one scale as of 2026-12-11 (GRPH-2405): every file was re-measured
in one refresh, replacing the older mixed-scale table (which ran 0.56x-8.31x against a
2026-11-24 measurement). Three full-suite passes (all 619 files, 10011 tests, each ~51 min),
each a serial `pytest tests` in its own Postgres 16 container, run side by side on an
18-core host; the committed figure is the per-file median of the three. The whole table sums
to ~3070s, so it is about 3.3x the old one: compare a new file's weight against this table,
not against an older one. Across the three passes no file over 0.5s varied by more than 2.9x.
Appending today's measurements to these is mixing scales again, so when the split actually
drifts, re-measure the whole file in one pass instead of appending to it.

Two files landed on main after that refresh and are put on its scale, not appended raw. Each
was measured in three serial Postgres passes of a 35-file session (itself plus the same 34
other files), and its median divided by what those 34 summed to against their committed
weights:

- `tests/test_drain_merger_lease.py`: 4.46/5.40/5.58s (median 5.40), the 34 at 0.71x, so
  5.40/0.71 = 7.57.
- `tests/test_drain_spend.py`: 2.47/2.34/1.92s (median 2.34), the 34 at 0.703x, so
  2.34/0.703 = 3.33. Main carried it at 0.3, appended to the older table.
- `tests/test_drains_join.py`: 2.331/2.106/2.809s. Each pass divided by that pass's
  34-file ratio (1.276/1.318/1.550, the third pass ran slower) is 1.827/1.598/1.813,
  median 1.81.
- `tests/test_reservation_shrink.py`: 3.567/4.640/4.282s on the same passes, scaled to
  2.796/3.520/2.763, median 2.80. The two together were the 26th and 27th files with no
  weight, two past the budget of 25.
- `tests/test_drains_merger_gh.py`: 3.393/3.451/3.498s (median 3.451), the 34 at 1.76x, so
  3.451/1.76 = 1.96. Adding the file put the unweighted count at 26, one past the budget.
- `tests/test_decompose_view_existence.py`: 0.957/0.858/0.804s (median 0.858). Three
  serial Postgres passes beside 34 reference files in the 1.2s–3.0s band (committed
  sum 63.06). The references ran at 1.007x, 0.975x and 0.944x, so each pass divided
  by that pass's ratio is 0.95/0.88/0.85, median 0.88. Adding the file had put the
  unweighted count at 26, one past the budget of 25.

On 2026-12-17 the 26 files that still had no weight were put on that same scale,
not appended raw. One serial Postgres session held those 26 plus 34 reference
files whose committed weights sit between 1.2s and 3.0s (sum 63.89). Three
passes; the references ran at 1.320x, 1.252x and 1.305x, so each new file's
median setup+call was divided by 1.305.

Two files were already in the table at the flat median (3.12), so that session
left them unmeasured. GRPH-2628 weighed only those two, on this same scale:
three serial Postgres passes beside the same 34 reference files (committed sum
63.89). The references ran at 1.316x, 1.272x and 1.303x, so each median
setup+call was divided by 1.303.

- `tests/test_collision_shared_files.py`: 3.58/3.53/3.73s (median 3.58), so
  3.58/1.303 = 2.75.
- `tests/test_reservation_shrink.py`: 3.62/3.65/3.89s (median 3.65), so
  3.65/1.303 = 2.80. The same file, measured again, lands on the same 2.80.

On 2026-12-22 `tests/test_machine_repos.py` was the file that put the unweighted
count at 26. Three serial Postgres passes beside 34 reference files in the
1.2-3.0 band nearest 1.88s (committed sum 63.26). Each pass divided by that
pass's ratio (0.990/0.948/0.960) is 1.314/1.397/1.545, median 1.40.

On 2026-12-22 `tests/test_completeness_resolved.py` was the file that put the
unweighted count at 26. Three serial Postgres passes beside the same 34
reference files (committed sum 63.26), 268 passed each pass: 2.857/2.691/2.770s.
The references ran at 0.9895x, 0.9472x and 0.9695x, so each pass divided by
that pass's ratio is 2.888/2.842/2.857, median 2.86.

On 2026-12-22 `tests/test_prd_ref_in_project.py` was the file that put the
unweighted count at 26. Three serial Postgres passes beside the same 34
reference files (committed sum 63.26), 261 passed each pass: 0.678/0.838/0.571s.
The references ran at 0.9617x, 0.9338x and 0.9399x, so each pass divided by
that pass's ratio is 0.705/0.898/0.607, median 0.70.

On 2026-12-22 `tests/test_decompose_split_dependencies.py` (GRPH-2730) was the
file that put the unweighted count at 26. Three serial Postgres passes beside
the same 34 reference files (committed sum 63.26), 264 passed each pass:
1.154/1.408/1.368s. The references ran at 0.7951x, 0.7930x and 0.7732x, so each
pass divided by that pass's ratio is 1.451/1.776/1.769, median 1.77.

On 2026-12-22 `tests/test_decompose_touchpoints_existing_view.py` was the file
that put the unweighted count at 26. Three serial Postgres passes beside 34
reference files in the 1.2-3.0 band nearest 1.88s (committed sum 63.26):
4.306/3.603/3.704s. The references ran at 0.9272x, 0.9170x and 0.9192x, so
each pass divided by that pass's ratio is 4.644/3.929/4.030, median 4.03.

On 2026-12-22 `tests/test_sign_off_hand_pushed_head.py` (GRPH-2739) was the
file that put the unweighted count at 26. Three serial Postgres passes beside
34 reference files in the 1.2-3.0 band nearest 1.88s (committed sum 63.27),
263 passed each pass: 1.937/1.692/1.709s. The references ran at 1.0596x,
1.0468x and 1.0392x, so each pass divided by that pass's ratio is
1.828/1.617/1.645, median 1.64.

On 2026-12-22 `tests/test_decompose_p138.py` (GRPH-2740) was the file that
put the unweighted count at 26. Three serial Postgres passes beside 34
reference files in the 1.2-3.0 band nearest 1.88s (committed sum 63.27),
263 passed each pass: 0.509/0.547/0.524s. The references ran at 1.0262x,
0.9731x and 0.9545x, so each pass divided by that pass's ratio is
0.496/0.562/0.549, median 0.55.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from statistics import median

ENV = "GRAPHBAN_TEST_SHARD"
_WEIGHTS = Path(__file__).with_name("shard_weights.json")


def parse(value: str | None) -> tuple[int, int] | None:
    """`"2/3"` → (2, 3). Unset/blank → None (run everything). Anything else is an error:
    a typo must not quietly run zero tests and report green."""
    if not value or not value.strip():
        return None
    try:
        k, n = (int(x) for x in value.strip().split("/"))
    except ValueError:
        raise ValueError(f"{ENV} must look like k/N, got {value!r}") from None
    if not (n >= 1 and 1 <= k <= n):
        raise ValueError(f"{ENV}={value!r}: need 1 <= k <= N")
    return k, n


#: Per-file weights that differ on SQLite by enough to unbalance its shards (GRPH-1968),
#: laid over `shard_weights.json` when the run's DATABASE_URL is SQLite. Only outliers belong
#: here: `tests/test_roster_bind_parameters.py` builds a roster past SQLite's 32,766-parameter
#: limit and measured 58.78s for one call on SQLite (`-n 4`, darwin, 2026-11-30) against its
#: 0.98 in the Postgres table — enough on its own to make SQLite shard 1/3 take 112-140s while
#: 2/3 and 3/3 took 60-64s. Every SQLite shard reads the same URL scheme, so every shard still
#: computes the same partition.
_SQLITE_WEIGHTS = Path(__file__).with_name("shard_weights_sqlite.json")


def _is_sqlite() -> bool:
    return os.environ.get("DATABASE_URL", "sqlite").startswith("sqlite")


def load_weights() -> dict[str, float]:
    weights = json.loads(_WEIGHTS.read_text())
    if _is_sqlite():
        weights.update(json.loads(_SQLITE_WEIGHTS.read_text()))
    return weights


def partition(files: list[str], n: int, weights: dict[str, float]) -> list[list[str]]:
    """`files` split into `n` lists covering each file exactly once."""
    default = median(weights.values()) if weights else 1.0
    order = sorted(set(files), key=lambda f: (-weights.get(f, default), f))
    shards: list[list[str]] = [[] for _ in range(n)]
    load = [0.0] * n
    for f in order:
        i = min(range(n), key=lambda j: (load[j], j))
        shards[i].append(f)
        load[i] += weights.get(f, default)
    return shards


def select(items, value: str | None):
    """(kept, deselected) for the collected `items`, by their file."""
    spec = parse(value)
    if spec is None:
        return list(items), []
    k, n = spec
    files = [it.nodeid.split("::", 1)[0] for it in items]
    mine = set(partition(files, n, load_weights())[k - 1])
    kept = [it for it, f in zip(items, files) if f in mine]
    dropped = [it for it, f in zip(items, files) if f not in mine]
    return kept, dropped


def env_value() -> str | None:
    return os.environ.get(ENV)
