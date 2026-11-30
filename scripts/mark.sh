#!/usr/bin/env bash
# Append a timestamped marker to the current run, e.g. when a fault is injected.
#   RUN_DIR=results/... scripts/mark.sh fault_start "gap 50 blocks"
set -euo pipefail
: "${RUN_DIR:?RUN_DIR not set (run_experiment.sh exports it)}"
f="$RUN_DIR/events.csv"
[[ -f "$f" ]] || echo "ts_utc,event,detail" > "$f"
# macOS `date` has no milliseconds, so use Python for the timestamp.
ts="$(python3 -c 'import datetime as d; print(d.datetime.now(d.timezone.utc).isoformat(timespec="milliseconds"))')"
printf '%s,%s,"%s"\n' "$ts" "${1:?event}" "${2:-}" >> "$f"
