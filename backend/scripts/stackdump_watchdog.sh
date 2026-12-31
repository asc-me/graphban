#!/usr/bin/env bash
# Run a command (CI's pytest step) and, if it is still running at each of the given offsets,
# make every pytest process dump its running test and every thread's stack (GRPH-2384).
#
#   scripts/stackdump_watchdog.sh <seconds>[,<seconds>...] -- <command...>
#
# The pytest processes are the ones that registered with tests/stackdump.py: each wrote a
# `stacks-<pid>` file into $GB_STACKDUMP_DIR at start, so no process-name matching is needed
# to find xdist workers. The offsets sit before the pytest step's `timeout-minutes`, so a
# wedged shard leaves its stacks in the log instead of a bare cancellation. The command's exit status is
# this script's exit status; the watchdog never raises a bound or retries anything.
#
# GRPH-3198: it also prints what the host was doing (scripts/host_load.sh) when the command
# starts and at each offset, where it adds a warning that the run is slow. A run that is
# still going at an offset is slow or wedged; the stacks tell the two apart, and the host
# load says whether a neighbour's job, memory or the cpu itself is why.
set -u
: "${GB_STACKDUMP_DIR:?GB_STACKDUMP_DIR must be set}"
offsets="$1"; shift
[ "${1:-}" = "--" ] && shift
mkdir -p "$GB_STACKDUMP_DIR"
here="$(cd "$(dirname "$0")" && pwd)"

# One write that starts on a new line. pytest's progress dots share this stream, and GitHub
# reads `::warning` and `::group::` only at the start of a line.
host_load() {
  printf '\n%s\n' "$("$here/host_load.sh" "$@" 2>&1)"
}

dump() {
  echo "::group::stackdump at ${1}s: running test and every thread's stack, per pytest process"
  for f in "$GB_STACKDUMP_DIR"/stacks-*; do
    [ -e "$f" ] || continue
    pid="${f##*/stacks-}"
    kill -USR1 "$pid" 2>/dev/null || echo "pid $pid: gone"
  done
  sleep 3
  for f in "$GB_STACKDUMP_DIR"/stacks-*; do
    [ -e "$f" ] || continue
    pid="${f##*/stacks-}"
    echo "=== pid $pid running: $(cat "$GB_STACKDUMP_DIR/current-$pid" 2>/dev/null || echo '?')"
    cat "$f"
  done
  echo "::endgroup::"
}

# The command runs in the foreground, as it would without the watchdog, so a cancellation
# reaches it exactly as before; the watchdog is the background child.
host_load 0
(
  elapsed=0
  for at in ${offsets//,/ }; do
    # A wait that was killed means the command is over (the `pkill` below): stop here.
    # Without this the loop went on to the offset's dump, and now its warning, at the end
    # of a run that was never slow, whenever it got there before the `kill` did.
    sleep $((at - elapsed)) || exit 0
    elapsed=$at
    host_load "$at" warn
    dump "$at"
  done
) &
watchdog=$!
"$@"
status=$?
pkill -P "$watchdog" 2>/dev/null
kill "$watchdog" 2>/dev/null
wait "$watchdog" 2>/dev/null
exit "$status"
