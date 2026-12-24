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
# Always exits 0: the job has already failed, and this only explains it.
set -u
since="${1:-}"
errors="$(mktemp)"
trap 'rm -f "$errors"' EXIT

journal="$(LC_ALL=C journalctl -k --no-pager -o short-iso --since "@$since" 2>"$errors")"
status=$?
events="$(grep -Ei 'out of memory|oom-kill' <<<"$journal")"

if [ -n "$events" ]; then
  echo "::warning title=Host out of memory::The kernel on $(uname -n) killed processes for lack of memory while this job ran. The failure above may be the host's, not the code's."
  echo "$events"
  echo "Memory now:"
  grep -E '^(MemTotal|MemAvailable):' /proc/meminfo 2>/dev/null || echo "MemAvailable: could not be read"
elif [ "$status" -ne 0 ] || [ -s "$errors" ]; then
  echo "Host OOM check: the kernel log on $(uname -n) could not be read (journalctl exit $status: $(head -n 1 "$errors")), so an OOM kill during this job is not ruled out."
fi
exit 0
