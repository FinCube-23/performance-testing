#!/usr/bin/env bash
# One ED-2 run. It is the command that scripts/run_experiment.sh executes (started by run_series.sh), so it runs
# inside the run's folder ($RUN_DIR) with telemetry already recording.
#
#   run_one.sh CONFIG RUN
#
# Steps
#   1. check: observer not running, replay port free, the three dori_* tables exist, canonical RPC answers
#   2. reset only the three dori_* tables (npm run dori:observer:reset); record the row counts of transactions,
#      "Proposal" and onchain_verifications, which are never touched
#   3. start the replay server with the run's faults as a container (ed2_replay, image ed2-replay:1, on the compose
#      network; see replay.Dockerfile for why it is not on the Mac), replay_events.csv and replay_run.json go to $RUN_DIR
#   3b. start the canonical proxy (ed2_canonical_proxy, same image, overridden entrypoint) on the compose network;
#       it enforces the token-bucket rate limit and writes proxy_metrics.json to $RUN_DIR on shutdown
#   4. start the observer (npm run dori:observer:start) with an env file made for this run (mode 600, in a private
#      temporary folder, deleted as soon as the container has started); DORI_CANONICAL_RPC_URL points at the proxy
#   5. wait for the replay to finish, then until no key has been in OBSERVED or CONFLICT for settle.quiet_s seconds,
#      at most settle.timeout_s seconds after the replay ended
#   6. stop the observer (docker stop: SIGTERM, the observer flushes and logs "stopped"; the container is kept so that
#      run_experiment.sh can save its log, run_series.sh removes it), save its stdout (redacted) as
#      observer_stdout.log, stop the proxy (writes proxy_metrics.json), stop the replay server, check replay_events.csv
#   7. manifest_extra.json: the run's parameters and outcome, merged into manifest.json by run_experiment.sh
#      (config, seed, gap window or corruption rate, sources, q, replay rate, settle outcome, row counts)
# The database export of dori_events, dori_observations and dori_admissions is done by run_experiment.sh
# (EXPORT_TABLES in run-overrides.env) into $RUN_DIR/db/ after this script ends.
#
# Exit codes: 0 the run finished (settled or timed out: the outcome is in manifest_extra.json "settle");
# 3 a precondition failed; 4 the observer did not start; 5 the replay did not start or the observer died;
# 6 the replay record is incomplete; 7 a secret was found in a saved log.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
CONFIG="${1:?usage: run_one.sh CONFIG RUN}"; RUN="${2:?usage: run_one.sh CONFIG RUN}"
: "${RUN_DIR:?RUN_DIR is not set (run_experiment.sh exports it)}"
: "${FINCUBE_DIR:?FINCUBE_DIR is not set}"
PY="${ED2_PYTHON:-$ROOT/.venv/bin/python}"
[[ -x "$PY" ]] || { echo "python with PyYAML and websockets not found at $PY (set ED2_PYTHON)" >&2; exit 3; }
OBS_DIR="$FINCUBE_DIR/backend/audit-trail-service"
DB_CONTAINER="${DORI_DB_CONTAINER:-audit-trail-pgsqldb}"
OBS_CONTAINER=dori_observer
REPLAY_CONTAINER=ed2_replay
PROXY_CONTAINER=ed2_canonical_proxy
REPLAY_IMAGE="${ED2_REPLAY_IMAGE:-ed2-replay:1}"
COMPOSE_NETWORK=fincube23_network

[[ -f "$ROOT/experiments.env" ]] && source "$ROOT/experiments.env"
[[ -n "${RUN_OVERRIDES:-}" ]] && source "$RUN_OVERRIDES"
export SECRET_ENV_FILES SECRET_EXTRA_NAMES

eval "$("$PY" "$HERE/plan.py" shell "$CONFIG" "$RUN")" || exit 3
PORT="$P_REPLAY_PORT"; PROXY_PORT="$P_PROXY_PORT"; RATE="$P_REPLAY_RATE_BLOCKS_PER_S"
START_BLOCK="$P_REPLAY_START_BLOCK"; END_BLOCK="$P_REPLAY_END_BLOCK"
EXPECTED_S=$(( (END_BLOCK - START_BLOCK) / RATE + 1 ))

mark() { "$ROOT/scripts/mark.sh" "$@" >/dev/null 2>&1 || true; }
utc() { "$PY" -c 'import datetime as d; print(d.datetime.now(d.timezone.utc).isoformat(timespec="milliseconds"))'; }
log() { echo "[ed2 $(date -u +%H:%M:%S)] $*"; }
audit_psql() { docker exec -i "$DB_CONTAINER" sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"' sh "$@"; }
rpc_head() { # eth_blockNumber of the replay server (published on the Mac's loopback) as a decimal number, empty on failure
  local hex
  hex="$(curl -s -m 2 -X POST -H 'content-type: application/json' \
    -d '{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}' "http://127.0.0.1:$PORT" \
    | sed -n 's/.*"result":"0x\([0-9a-fA-F]*\)".*/\1/p')"
  [[ -n "$hex" ]] && echo $((16#$hex))
}
# docker logs of a container, redacted like the saved service logs, never raw: usage redacted_logs CONTAINER [docker logs args]
redacted_logs() { local c="$1"; shift; docker logs "$@" "$c" 2>&1 | python3 -I "$ROOT/scripts/redact_logs.py" redact "$RUN_DIR/.redaction_counts.json"; rm -f "$RUN_DIR/.redaction_counts.json"; }
observer_running() { [[ -n "$(docker ps -q --filter "name=^${OBS_CONTAINER}\$")" ]]; }
npm_in_observer() { ( cd "$OBS_DIR" && npm run --silent "$@" ); }

# table row counts of the tables a run must not touch: label|table, container and database from DB_TARGETS
UNTOUCHED="audit|transactions dao|\"Proposal\" ums|onchain_verifications"
count_untouched() { # prints JSON {"audit.transactions": n, ...}
  local out="" item label tbl t c db user n
  for item in $UNTOUCHED; do
    label="${item%%|*}"; tbl="${item#*|}"
    for t in $DB_TARGETS; do
      IFS='|' read -r tl c db user <<<"$t"
      [[ "$tl" == "$label" ]] || continue
      n="$(docker exec -i "$c" psql -X -At -U "$user" -d "$db" -c "SELECT count(*) FROM $tbl" 2>/dev/null)" || n="null"
      [[ -n "$n" ]] || n="null"
      out+="${out:+,}\"$label.${tbl//\"/}\": $n"
    done
  done
  echo "{$out}"
}

OBS_STARTED=0; STAGE=starting; OUTCOME=""; SETTLED=false; RC=0
REPLAY_STARTED=0; ENVDIR=""
PROXY_STARTED=0; PROXY_ENVDIR=""; PROXY_IMAGE_ID=""; PROXY_EXIT=""
T_REPLAY_START=""; T_REPLAY_END=""; T_SETTLE_END=""; HEAD_AT_END=""
OBS_EXIT=""; OBS_IMAGE=""; PENDING_FINAL="{}"; COUNTS_BEFORE="{}"; COUNTS_AFTER="{}"; QUIET_S_REACHED=0
EVENTS_ROWS=""; REPLAY_EXIT=""; REPLAY_IMAGE_ID=""

replay_running() { [[ -n "$(docker ps -q --filter "name=^${REPLAY_CONTAINER}\$")" ]]; }
stop_replay() {
  [[ "$REPLAY_STARTED" == 1 ]] || return 0
  REPLAY_STARTED=0
  # SIGTERM: the server writes replay_events.csv and replay_run.json before it exits
  docker stop -t 20 "$REPLAY_CONTAINER" >/dev/null 2>&1 || log "docker stop of the replay server failed"
  redacted_logs "$REPLAY_CONTAINER" > "$RUN_DIR/replay_server.log"
  REPLAY_EXIT="$(docker inspect -f '{{.State.ExitCode}}' "$REPLAY_CONTAINER" 2>/dev/null)"
  docker rm -f "$REPLAY_CONTAINER" >/dev/null 2>&1
}
stop_proxy() {
  [[ "$PROXY_STARTED" == 1 ]] || return 0
  PROXY_STARTED=0
  docker stop -t 20 "$PROXY_CONTAINER" >/dev/null 2>&1 || log "docker stop of the proxy failed"
  redacted_logs "$PROXY_CONTAINER" > "$RUN_DIR/proxy_server.log"
  PROXY_EXIT="$(docker inspect -f '{{.State.ExitCode}}' "$PROXY_CONTAINER" 2>/dev/null)"
  docker rm -f "$PROXY_CONTAINER" >/dev/null 2>&1
}
stop_observer() {
  [[ "$OBS_STARTED" == 1 ]] || return 0   # never stop an observer this run did not start
  observer_running || return 0
  log "stopping the observer (SIGTERM)"
  docker stop -t 30 "$OBS_CONTAINER" >/dev/null 2>&1 || log "docker stop failed"
  mark observer_stopped ""
}

write_extra() {
  "$PY" - "$RUN_DIR/manifest_extra.json" "$CONFIG" "$RUN" <<PYEOF
import json, subprocess, sys
out, config, run = sys.argv[1], sys.argv[2], int(sys.argv[3])
params = json.loads(subprocess.check_output(["$PY", "$HERE/plan.py", "params", config, str(run)]))
def js(s, default):
    try:
        return json.loads(s)
    except ValueError:
        return default
params["outcome"] = {
    "status": "$OUTCOME",
    "settled": "$SETTLED" == "true",
    "quiet_s_reached": int("${QUIET_S_REACHED:-0}"),
    "replay_started_utc": "$T_REPLAY_START" or None,
    "replay_ended_utc": "$T_REPLAY_END" or None,
    "settle_ended_utc": "$T_SETTLE_END" or None,
    "head_at_replay_end": int("${HEAD_AT_END:-0}") or None,
    "pending_keys_at_end": js('$PENDING_FINAL', {}),
    "observer_exit_code": int("${OBS_EXIT:-0}") if "${OBS_EXIT:-}" != "" else None,
    "observer_image_id": "$OBS_IMAGE" or None,
    "replay_image_id": "$REPLAY_IMAGE_ID" or None,
    "replay_exit_code": int("${REPLAY_EXIT:-0}") if "${REPLAY_EXIT:-}" != "" else None,
    "proxy_image_id": "$PROXY_IMAGE_ID" or None,
    "proxy_exit_code": int("${PROXY_EXIT:-0}") if "${PROXY_EXIT:-}" != "" else None,
    "replay_events_rows": int("${EVENTS_ROWS:-0}") if "${EVENTS_ROWS:-}" != "" else None,
    "run_one_exit_code": int("$RC"),
}
params["untouched_tables"] = {"before": js('$COUNTS_BEFORE', {}), "after": js('$COUNTS_AFTER', {})}
params["untouched_tables"]["unchanged"] = params["untouched_tables"]["before"] == params["untouched_tables"]["after"]
json.dump(params, open(out, "w"), indent=2, sort_keys=True)
PYEOF
}

cleanup() {
  local code=$?
  [[ "$RC" == 0 ]] && RC=$code
  [[ -n "$PROXY_ENVDIR" ]] && rm -rf "$PROXY_ENVDIR"
  [[ -n "$ENVDIR" ]] && rm -rf "$ENVDIR"   # first: it holds the credentials
  stop_observer
  stop_proxy
  stop_replay
  [[ "$OUTCOME" == settled || "$OUTCOME" == timeout ]] && [[ -f "$RUN_DIR/manifest_extra.json" ]] && return 0
  OUTCOME="failed:$STAGE"
  write_extra
}
trap cleanup EXIT
trap 'RC=130; exit 130' INT TERM
fail() { RC="$1"; shift; log "ERROR: $*"; exit "$RC"; }

log "ED-2 run: config=$CONFIG run=$RUN seed=$P_SEED fault=$P_FAULT sources=$P_SOURCES q=$P_Q rate=$RATE blocks/s"
[[ "$P_FAULT" == gap ]] && log "gap window: blocks $P_GAP_FROM..$P_GAP_TO ($P_GAP_LOGS logs), close socket once"
[[ "$P_FAULT" == corrupt ]] && log "corruption rate: $P_CORRUPT_RATE of the WebSocket notifications"

# ---- 1. checks
STAGE=preflight
observer_running && fail 3 "$OBS_CONTAINER is already running (npm run dori:observer:stop)"
docker image inspect "$REPLAY_IMAGE" >/dev/null 2>&1 || fail 3 "image $REPLAY_IMAGE is missing (run_series.sh builds it)"
docker rm -f "$REPLAY_CONTAINER" >/dev/null 2>&1   # one left by an earlier run
docker rm -f "$PROXY_CONTAINER" >/dev/null 2>&1    # one left by an earlier run
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then fail 3 "port $PORT is in use"; fi
if lsof -nP -iTCP:"$PROXY_PORT" -sTCP:LISTEN >/dev/null 2>&1; then fail 3 "proxy port $PROXY_PORT is in use"; fi
for t in dori_events dori_observations dori_admissions; do
  [[ "$(audit_psql -At -c "SELECT to_regclass('public.$t') IS NOT NULL" 2>/dev/null)" == t ]] || fail 3 "table $t is missing (run the migration)"
done
"$PY" "$HERE/plan.py" check >/dev/null || fail 3 "plan.py check failed"
"$PY" "$HERE/plan.py" probe-canonical || fail 3 "the canonical RPC check failed"
npm_in_observer dori:observer:stop >/dev/null 2>&1   # removes a stopped container left by an earlier run

# ---- 2. reset the three dori_* tables only
STAGE=reset
log "resetting the dori_* tables"
npm_in_observer dori:observer:reset || fail 3 "reset failed"
for t in dori_events dori_observations dori_admissions; do
  [[ "$(audit_psql -At -c "SELECT count(*) FROM $t")" == 0 ]] || fail 3 "$t is not empty after the reset"
done
COUNTS_BEFORE="$(count_untouched)"
log "untouched tables before: $COUNTS_BEFORE"

# ---- 3. replay server
STAGE=replay_start
REPLAY_ARGS=(--host 0.0.0.0 --port "$PORT" --rate "$RATE" --seed "$P_SEED" --start-on-subscribe --out-dir /out)
[[ "$P_FAULT" == gap ]] && REPLAY_ARGS+=(--gap "$P_GAP_FROM:$P_GAP_TO")
[[ "$P_FAULT" == gap && "$P_GAP_CLOSE" == 1 ]] && REPLAY_ARGS+=(--gap-close)
[[ "$P_FAULT" == corrupt ]] && REPLAY_ARGS+=(--corrupt "$P_CORRUPT_RATE")
docker run -d --name "$REPLAY_CONTAINER" --network "$COMPOSE_NETWORK" -p "127.0.0.1:$PORT:$PORT" \
  -v "$ROOT/replay:/app/replay:ro" -v "$ROOT/ground-truth:/app/ground-truth:ro" -v "$RUN_DIR:/out" \
  "$REPLAY_IMAGE" "${REPLAY_ARGS[@]}" >/dev/null || fail 5 "the replay container did not start"
REPLAY_STARTED=1
REPLAY_IMAGE_ID="$(docker inspect -f '{{.Image}}' "$REPLAY_CONTAINER" 2>/dev/null | cut -c1-19)"
for _ in $(seq 1 40); do
  [[ -n "$(rpc_head)" ]] && break
  replay_running || { redacted_logs "$REPLAY_CONTAINER" --tail 5 >&2; fail 5 "the replay server exited"; }
  sleep 0.5
done
[[ -n "$(rpc_head)" ]] || fail 5 "the replay server does not answer on port $PORT"
mark replay_server_up "container=$REPLAY_CONTAINER args=${REPLAY_ARGS[*]}"

# ---- 3b. canonical proxy
STAGE=proxy_start
PROXY_ENVDIR="$(umask 077 && mktemp -d "${TMPDIR:-/tmp}/ed2-proxy.XXXXXX")"
"$PY" "$HERE/plan.py" proxy-env "$CONFIG" "$RUN" "$PROXY_ENVDIR/proxy.env" || fail 3 "cannot build the proxy env file"
docker run -d --name "$PROXY_CONTAINER" --network "$COMPOSE_NETWORK" \
  -p "127.0.0.1:$PROXY_PORT:$PROXY_PORT" \
  -v "$ROOT/experiments/ed2:/app/ed2:ro" \
  -v "$RUN_DIR:/out" \
  --env-file "$PROXY_ENVDIR/proxy.env" \
  --entrypoint python \
  "$REPLAY_IMAGE" -u /app/ed2/canonical_proxy.py --port "$PROXY_PORT" --out-dir /out >/dev/null \
  || fail 3 "the proxy container did not start"
PROXY_STARTED=1
rm -rf "$PROXY_ENVDIR"; PROXY_ENVDIR=""
PROXY_IMAGE_ID="$(docker inspect -f '{{.Image}}' "$PROXY_CONTAINER" 2>/dev/null | cut -c1-19)"
for _ in $(seq 1 20); do
  curl -sf -m 1 "http://127.0.0.1:$PROXY_PORT/health" >/dev/null 2>&1 && break
  sleep 0.5
done
curl -sf -m 1 "http://127.0.0.1:$PROXY_PORT/health" >/dev/null 2>&1 || fail 3 "canonical proxy is not ready on port $PROXY_PORT"
log "canonical proxy up (container $PROXY_CONTAINER port $PROXY_PORT)"
log "replay server up (container $REPLAY_CONTAINER); the clock starts at the observer's WebSocket subscription"

# ---- 4. observer
STAGE=observer_start
ENVDIR="$(umask 077 && mktemp -d "${TMPDIR:-/tmp}/ed2-env.XXXXXX")"
"$PY" "$HERE/plan.py" observer-env "$CONFIG" "$RUN" "$ENVDIR/observer.env" || fail 4 "cannot build the observer env file"
mark observer_start "config=$CONFIG"
OBS_STARTED=1   # from here a container of this name is ours, even if the start reports an error
npm_in_observer dori:observer:start -- "$ENVDIR/observer.env" || fail 4 "the observer did not start"
rm -rf "$ENVDIR"; ENVDIR=""   # the container has read it
OBS_IMAGE="$(docker inspect -f '{{.Image}}' "$OBS_CONTAINER" 2>/dev/null | cut -c1-19)"
for i in $(seq 1 120); do
  OUT="$(docker logs "$OBS_CONTAINER" 2>&1)"
  [[ "$OUT" == *'"event":"ready"'* ]] && break
  if ! observer_running; then
    redacted_logs "$OBS_CONTAINER" --tail 12 | cut -c1-300 >&2
    fail 4 "the observer exited before it was ready"
  fi
  sleep 1
done
[[ "$OUT" == *'"event":"ready"'* ]] || fail 4 "the observer was not ready after 120 s"
mark observer_ready ""
log "observer ready"

# ---- 5. wait for the replay, then for the settle
STAGE=replay_wait
HEAD=""
for i in $(seq 1 60); do
  HEAD="$(rpc_head)"; [[ -n "$HEAD" && "$HEAD" -gt "$START_BLOCK" ]] && break
  sleep 1
done
[[ -n "$HEAD" && "$HEAD" -gt "$START_BLOCK" ]] || fail 5 "the replay clock did not start within 60 s of the observer being ready (no WebSocket subscription?)"
T_REPLAY_START="$(utc)"; mark replay_started "head=$HEAD"
log "replay running, head $HEAD; about ${EXPECTED_S}s to go"
DEADLINE=$(( $(date +%s) + EXPECTED_S + 120 ))
while :; do
  HEAD="$(rpc_head)"
  [[ -n "$HEAD" && "$HEAD" -ge "$END_BLOCK" ]] && break
  observer_running || fail 5 "the observer stopped during the replay"
  [[ $(date +%s) -lt $DEADLINE ]] || fail 5 "the replay did not reach block $END_BLOCK in time (head ${HEAD:-?})"
  sleep 1
done
HEAD_AT_END="$HEAD"; T_REPLAY_END="$(utc)"; mark replay_ended "head=$HEAD"
log "replay finished (head $HEAD); waiting for no OBSERVED or CONFLICT key for ${P_SETTLE_QUIET_S}s (at most ${P_SETTLE_TIMEOUT_S}s)"

STAGE=settling
T_END_EPOCH=$(date +%s); QUIET_SINCE=""
while :; do
  observer_running || fail 5 "the observer stopped while settling"
  NOW=$(date +%s)
  ROW="$(audit_psql -At -F, -c "SELECT count(*) FILTER (WHERE state IN ('OBSERVED','CONFLICT')), count(*) FROM dori_events" 2>/dev/null)"
  PENDING="${ROW%%,*}"; TOTAL="${ROW##*,}"
  if [[ "$PENDING" == 0 && "${TOTAL:-0}" -gt 0 ]]; then
    [[ -n "$QUIET_SINCE" ]] || QUIET_SINCE=$NOW
    QUIET_S_REACHED=$(( NOW - QUIET_SINCE ))
    if (( QUIET_S_REACHED >= P_SETTLE_QUIET_S )); then SETTLED=true; OUTCOME=settled; break; fi
  else
    QUIET_SINCE=""; QUIET_S_REACHED=0
  fi
  if (( NOW - T_END_EPOCH >= P_SETTLE_TIMEOUT_S )); then OUTCOME=timeout; break; fi
  sleep 2
done
T_SETTLE_END="$(utc)"
PENDING_FINAL="$(audit_psql -At -c "SELECT coalesce(json_object_agg(state, n), '{}'::json) FROM (SELECT state, count(*) AS n FROM dori_events GROUP BY state) s" 2>/dev/null)"
STAGE=saving
mark settle_ended "status=$OUTCOME"
log "settle: $OUTCOME; events by state $PENDING_FINAL"
[[ "$OUTCOME" == timeout ]] && log "WARNING: not settled $P_SETTLE_TIMEOUT_S s after the replay ended; the keys still open are recorded"

# ---- 6. stop, save
stop_observer
OBS_EXIT="$(docker inspect -f '{{.State.ExitCode}}' "$OBS_CONTAINER" 2>/dev/null)"
docker logs "$OBS_CONTAINER" 2>&1 | python3 -I "$ROOT/scripts/redact_logs.py" redact "$RUN_DIR/.observer_redaction.json" > "$RUN_DIR/observer_stdout.log"
rm -f "$RUN_DIR/.observer_redaction.json"
[[ "$(cat "$RUN_DIR/observer_stdout.log")" == *'"event":"stopped"'* ]] || log "WARNING: no 'stopped' line in the observer's output"
[[ "$OBS_EXIT" == 0 ]] || log "WARNING: the observer exited with code ${OBS_EXIT:-?}"
stop_proxy
[[ -f "$RUN_DIR/proxy_metrics.json" ]] || log "WARNING: proxy_metrics.json not written by the proxy"
stop_replay
COUNTS_AFTER="$(count_untouched)"
log "untouched tables after:  $COUNTS_AFTER"
[[ "$COUNTS_BEFORE" == "$COUNTS_AFTER" ]] || log "WARNING: a table that must not change did change"

EVENTS_ROWS=$(( $(wc -l < "$RUN_DIR/replay_events.csv" 2>/dev/null || echo 1) - 1 ))
if [[ ! -f "$RUN_DIR/replay_run.json" || "$EVENTS_ROWS" != 2693 ]]; then
  fail 6 "replay record incomplete: replay_events.csv has $EVENTS_ROWS rows (expected 2693) or replay_run.json is missing"
fi
# a secret must not be in any saved text of this folder
python3 -I "$ROOT/scripts/redact_logs.py" check "$RUN_DIR" >/dev/null || { rm -f "$RUN_DIR/observer_stdout.log"; fail 7 "a secret value was found in a saved log; observer_stdout.log deleted"; }

RC=0
write_extra
log "run finished: $OUTCOME"
exit 0
