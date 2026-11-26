#!/usr/bin/env bash
# Start or stop background recorders for one run.
#   scripts/telemetry.sh start <run_dir>
#   scripts/telemetry.sh stop  <run_dir>
# Recorders (each skipped if its tool is missing):
#   host.csv            host CPU per core, memory, swap, disk, network (psutil)
#   docker_stats.jsonl  per-container CPU, memory, network, block I/O, PIDs
#   thermal.log         macOS `pmset -g therm` (CPU speed limit / thermal warnings)
#   macmon.jsonl        Apple Silicon power, frequency, temperature (optional)
#   powermetrics.txt    Apple powermetrics (optional, POWERMETRICS=1, needs sudo)
set -uo pipefail
CMD="${1:?start|stop}"; RUN="${2:?run_dir}"
T="$RUN/telemetry"; mkdir -p "$T"
HERE="$(cd "$(dirname "$0")" && pwd)"
INTERVAL="${SAMPLE_INTERVAL:-1}"          # host sampler, seconds
DOCKER_INTERVAL="${DOCKER_INTERVAL:-2}"   # docker stats, seconds

bg() { # name, command...
  local name="$1"; shift
  ( "$@" ) >"$T/$name.stderr" 2>&1 &
  echo $! >> "$T/pids"
}

case "$CMD" in
start)
  : > "$T/pids"
  if python3 -c 'import psutil' 2>/dev/null; then
    bg host python3 "$HERE/host_sampler.py" "$T/host.csv" "$INTERVAL"
  else
    echo "psutil missing: pip install psutil" >&2
  fi
  if command -v docker >/dev/null 2>&1; then
    bg docker_stats bash -c "while true; do
        ts=\$(date -u +%Y-%m-%dT%H:%M:%S.000Z)
        docker stats --no-stream --format '{{json .}}' | sed \"s/^{/{\\\"ts_utc\\\":\\\"\$ts\\\",/\" >> '$T/docker_stats.jsonl'
        sleep $DOCKER_INTERVAL
      done"
  fi
  if [[ "$(uname -s)" == "Darwin" ]]; then
    bg thermal bash -c "while true; do echo \"## \$(date -u +%Y-%m-%dT%H:%M:%SZ)\"; pmset -g therm; sleep 15; done >> '$T/thermal.log'"
    if command -v macmon >/dev/null 2>&1; then
      # Check `macmon pipe --help` once; interval flag is in milliseconds.
      bg macmon bash -c "macmon pipe -i 1000 >> '$T/macmon.jsonl'"
    fi
    if [[ "${POWERMETRICS:-0}" == "1" ]]; then
      bg powermetrics sudo -n powermetrics --samplers cpu_power,gpu_power,thermal -i 1000 -o "$T/powermetrics.txt"
    fi
  fi
  echo "telemetry started: $(wc -l < "$T/pids") recorders"
  ;;
stop)
  [[ -f "$T/pids" ]] || { echo "no recorders running"; exit 0; }
  while read -r p; do
    pkill -TERM -P "$p" 2>/dev/null; kill -TERM "$p" 2>/dev/null
  done < "$T/pids"
  [[ "${POWERMETRICS:-0}" == "1" ]] && sudo -n pkill -TERM powermetrics 2>/dev/null
  sleep 1; rm -f "$T/pids"
  find "$T" -name '*.stderr' -empty -delete
  echo "telemetry stopped"
  ;;
*) echo "usage: telemetry.sh start|stop <run_dir>" >&2; exit 2 ;;
esac
