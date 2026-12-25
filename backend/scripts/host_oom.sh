#!/usr/bin/env bash
# Say whether the HOST ran out of memory while a failed CI job was running (GRPH-2921).
#
#   scripts/host_oom.sh <since, seconds since the epoch>
#
# Several runners share one machine, and /tmp (pytest's tmp_path) can be a RAM-backed tmpfs
# there, so a neighbour's memory use can fail this job's tests. Three answers:
#   - the kernel logged an OOM kill in the window: its lines, and the memory left now;
#   - the kernel log was read and has none: nothing at all;
#   - the kernel log could not be read: one line saying so, because silence would read as
#     "no OOM". journalctl exits 0 for a user who may not see system messages and says so
#     only in a hint on stderr, so any stderr counts as "not fully read".
# With an OOM kill, it also prints this runner's own systemd unit limits, and warns when the
# unit lacks the drop-in docs/ci-runners.md prescribes (MemoryMax set, OOMPolicy=continue):
# without it the kill is a host-wide one that can land on any runner's worker, and systemd
# stops the runner afterwards (GRPH-3064: run 51829059283, ms-s1-ubt-ci-10, no drop-in).
# Always exits 0: the job has already failed, and this only explains it.
set -u
since="${1:-}"
errors="$(mktemp)"
trap 'rm -f "$errors"' EXIT

# This job's runner unit, from the cgroup it runs in, and whether it carries the drop-in.
runner_unit_limits() {
  local unit limits max policy
  unit="$(grep -oE '[^/]+\.service$' "${HOST_OOM_CGROUP_FILE:-/proc/self/cgroup}" 2>/dev/null | tail -n 1)"
  if [ -z "$unit" ]; then
    echo "Runner unit: not found in this job's cgroup, so its memory limits were not read."
    return
  fi
  limits="$(systemctl show "$unit" -p MemoryMax -p OOMPolicy 2>/dev/null)"
  max="$(sed -n 's/^MemoryMax=//p' <<<"$limits")"
  policy="$(sed -n 's/^OOMPolicy=//p' <<<"$limits")"
  echo "Runner unit $unit: MemoryMax=${max:-?} OOMPolicy=${policy:-?}"
  if [ -z "$max" ] || [ -z "$policy" ]; then
    echo "Runner unit $unit: its limits could not be read."
  elif [ "$max" = "infinity" ] || [ "$policy" != "continue" ]; then
    echo "::warning title=Runner has no memory drop-in::$unit runs with MemoryMax=$max and OOMPolicy=$policy. docs/ci-runners.md (Runner setup) gives every CI runner MemoryMax and OOMPolicy=continue; without them any runner's job can take the host's memory, and the kernel then kills whichever worker is largest."
  fi
}

journal="$(LC_ALL=C journalctl -k --no-pager -o short-iso --since "@$since" 2>"$errors")"
status=$?
events="$(grep -Ei 'out of memory|oom-kill' <<<"$journal")"

if [ -n "$events" ]; then
  echo "::warning title=Host out of memory::The kernel on $(uname -n) killed processes for lack of memory while this job ran. The failure above may be the host's, not the code's."
  echo "$events"
  echo "Memory now:"
  grep -E '^(MemTotal|MemAvailable):' /proc/meminfo 2>/dev/null || echo "MemAvailable: could not be read"
  runner_unit_limits
elif [ "$status" -ne 0 ] || [ -s "$errors" ]; then
  echo "Host OOM check: the kernel log on $(uname -n) could not be read (journalctl exit $status: $(head -n 1 "$errors")), so an OOM kill during this job is not ruled out."
fi
exit 0
