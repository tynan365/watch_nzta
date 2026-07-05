#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOCK_FILE="$ROOT_DIR/watcher.lock"

find_pids() {
  local watcher_pids driver_pids parent_pids ppid parent_args

  watcher_pids="$(
    ps -eo pid=,args= |
      awk -v root="$ROOT_DIR" '
        index($0, root "/.venv/bin/python3 watch_nzta.py") ||
        index($0, root "/.venv/bin/python3 " root "/watch_nzta.py") {print $1}
      '
  )"
  driver_pids="$(
    ps -eo pid=,args= |
      awk -v root="$ROOT_DIR" 'index($0, root "/.venv/lib/") && index($0, "/site-packages/playwright/driver/node") {print $1}'
  )"

  parent_pids=""
  for pid in $watcher_pids; do
    ppid="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ')"
    if [[ -z "$ppid" || "$ppid" == "1" ]]; then
      continue
    fi
    parent_args="$(ps -o args= -p "$ppid" 2>/dev/null || true)"
    if [[ "$parent_args" == "uv run python watch_nzta.py" ]]; then
      parent_pids+="$ppid "
    fi
  done

  {
    printf "%s\n" $driver_pids
    printf "%s\n" $watcher_pids
    printf "%s\n" $parent_pids
  } | awk 'NF && !seen[$1]++'
}

PIDS="$(find_pids)"
if [[ -z "$PIDS" ]]; then
  echo "No NZTA watcher process found."
  rm -f "$LOCK_FILE"
  exit 0
fi

echo "Stopping NZTA watcher processes:"
ps -fp $PIDS || true

kill $PIDS 2>/dev/null || true
sleep 3

REMAINING="$(find_pids)"
if [[ -n "$REMAINING" ]]; then
  echo "Some processes are still running; forcing stop:"
  ps -fp $REMAINING || true
  kill -KILL $REMAINING 2>/dev/null || true
  sleep 1
fi

rm -f "$LOCK_FILE"

FINAL="$(find_pids)"
if [[ -n "$FINAL" ]]; then
  echo "Failed to stop all watcher processes:"
  ps -fp $FINAL || true
  exit 1
fi

echo "NZTA watcher stopped."
