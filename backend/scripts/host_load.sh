#!/usr/bin/env bash
# Say what the HOST was doing while a CI test run was running (GRPH-3198).
#
#   scripts/host_load.sh <seconds into the run> [warn]
#
# Several runners share one machine, so a test run can be slow because of what a neighbour
# runs. Shard 2/3 of run 52134373601 on rog-om-01-ci-3 was stopped by its 15-minute limit at
# 100% with 4011 tests passed, and its log held nothing about the host: not its load, not
# its memory, not which other runner was busy. This prints those, read from /proc, /sys and
# `ps`, with no sudo:
#   - the load average against the core count;
#   - pressure (PSI): the percent of the last 10 and 60 seconds in which some task waited
#     for cpu, memory or io;
#   - memory available, and swap in use;
#   - the cpu frequency governor and the frequencies now against the maximum;
#   - the worker bound this job runs `pytest -n auto` with;
#   - cpu by cgroup, busiest first. A runner is one systemd unit, so a line names a runner.
# A reading that could not be taken says `could not be read`; a missing line would read as
# "nothing there". With `warn` the first line is a GitHub warning that the run is slow.
# Always exits 0: it explains a run and never fails one.
set -u
at="${1:-?}"
warn="${2:-}"
root="${HOST_LOAD_ROOT:-}"
unread="could not be read"

host="$(uname -n 2>/dev/null || echo '?')"
runner="${RUNNER_NAME:-not set}"
cores="$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null || true)"
load="$(cut -d' ' -f1-3 "$root/proc/loadavg" 2>/dev/null || true)"

pressure() {
  local got
  got="$(sed -n 's/^some avg10=\([0-9.]*\) avg60=\([0-9.]*\).*/\1 and \2/p' \
    "$root/proc/pressure/$1" 2>/dev/null)"
  echo "$1 ${got:-$unread}"
}

memory() {
  awk '
    /^(MemTotal|MemAvailable|SwapTotal|SwapFree):/ { kb[$1] = $2; seen++ }
    END {
      if (seen < 4) exit 1
      printf "%d MiB available of %d MiB; swap %d MiB used of %d MiB\n",
        kb["MemAvailable:"] / 1024, kb["MemTotal:"] / 1024,
        (kb["SwapTotal:"] - kb["SwapFree:"]) / 1024, kb["SwapTotal:"] / 1024
    }' "$root/proc/meminfo" 2>/dev/null || echo "$unread"
}

frequency() {
  local dir="$root/sys/devices/system/cpu" governor now top
  governor="$(cat "$dir"/cpu*/cpufreq/scaling_governor 2>/dev/null | sort -u | paste -sd, -)"
  now="$(cat "$dir"/cpu*/cpufreq/scaling_cur_freq 2>/dev/null | sort -n |
    awk 'NR == 1 { low = $1 } { high = $1 } END { if (NR) printf "%d to %d MHz", low / 1000, high / 1000 }')"
  top="$(cat "$dir"/cpu*/cpufreq/cpuinfo_max_freq 2>/dev/null | sort -n | tail -n 1)"
  if [ -z "$governor" ] && [ -z "$now" ] && [ -z "$top" ]; then
    echo "$unread"
  else
    [ -n "$top" ] && top="$((top / 1000)) MHz"
    echo "governor ${governor:-$unread}; now ${now:-$unread}; maximum ${top:-$unread}"
  fi
}

# Percent of one core and process count per cgroup, from the last path part of each
# process's cgroup. `pcpu` is a process's cpu time over its own lifetime, not an instant.
by_cgroup() {
  ps -eo pcpu=,cgroup= 2>/dev/null | awk '
    NF >= 2 { n = split($2, part, "/"); unit = part[n] == "" ? "/" : part[n]
              cpu[unit] += $1; count[unit]++ }
    END { for (unit in cpu) printf "%.1f %d %s\n", cpu[unit], count[unit], unit }' |
    sort -rn | head -n 8
}

if [ "$warn" = "warn" ]; then
  echo "::warning title=Slow test run::Still running after ${at}s on $host (runner $runner): load average ${load:-$unread} on ${cores:-an unread number of} cores. A time limit stops this step; the host load printed in its log says what else the host was running (docs/ci-runners.md, A slow test run)."
fi
echo "::group::host load at ${at}s on $host (runner $runner)"
echo "load average, 1, 5 and 15 min: ${load:-$unread}; cores: ${cores:-$unread}"
echo "pressure, percent of the last 10s and 60s some task waited: $(pressure cpu); $(pressure memory); $(pressure io)"
echo "memory: $(memory)"
echo "cpu frequency: $(frequency)"
echo "workers for \`pytest -n auto\` in this job: PYTEST_XDIST_AUTO_NUM_WORKERS=${PYTEST_XDIST_AUTO_NUM_WORKERS:-not set, so one per core}"
echo "cpu by cgroup, percent of one core and process count, busiest first:"
units="$(by_cgroup)"
if [ -n "$units" ]; then
  sed 's/^/  /' <<<"$units"
else
  echo "  $unread"
fi
echo "::endgroup::"
exit 0
