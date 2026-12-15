#!/bin/bash
# usage: ie.sh <log-subdir> <inspect eval args...>
# Interrupts the eval (SIGINT, so sandboxes are cleaned up) if / drops below MIN_FREE_GB.
S=${SBX_RUNS_ROOT:?set to a scratch dir holding venv/ and shim/}
MIN_FREE_GB=${MIN_FREE_GB:-25}
eval "$(bash -ic 'export_openai_api_key >/dev/null 2>&1; declare -p OPENAI_API_KEY' 2>/dev/null)"
export INSPECT_LOG_LEVEL=${INSPECT_LOG_LEVEL:-info}
export PATH=$S/shim:$PATH
cd $S/runs
name=$1; shift
$S/venv/bin/inspect eval "$@" --log-dir $S/runs/logs/$name --display plain &
pid=$!
min=999
while kill -0 $pid 2>/dev/null; do
  free=$(df -BG --output=avail / | tail -1 | tr -dc 0-9)
  [ "$free" -lt "$min" ] && min=$free
  if [ "$free" -lt "$MIN_FREE_GB" ]; then
    echo "DISK GUARD: ${free}G free < ${MIN_FREE_GB}G, interrupting eval" >&2
    kill -INT $pid; sleep 120; kill -0 $pid 2>/dev/null && kill -TERM $pid
    break
  fi
  sleep 2
done
wait $pid; rc=$?
echo "DISK: min free during run ${min}G" >&2
exit $rc
