#!/usr/bin/env bash
# Run one experiment repetition with full provenance.
#
#   scripts/run_experiment.sh --exp test1-gap --config B --run 3 --seed 1003 [--reset] -- <command...>
#
# Example:
#   scripts/run_experiment.sh --exp test3-delivery --config legacy --run 1 --seed 1 --reset -- \
#     k6 run -e BASE_URL=http://localhost:3000 -e ITERATIONS=1800 \
#        --summary-export '$RUN_DIR/k6_summary.json' --out csv='$RUN_DIR/k6.csv.gz' test-methods/onchain-sync.js
#   ($RUN_DIR inside single quotes is expanded by this script.)
#
# RUN_OVERRIDES=/path/to/file.env: sourced after experiments.env (also by db_tools.sh and service_logs.sh), so one experiment
# can set its own EXPORT_TABLES_*, RESET_TABLES_*, TOKEN_FILE, LOG_CONTAINERS and SECRET_EXTRA_NAMES.
#
# API token: if TOKEN_FILE is set and readable (create it with scripts/get_token.sh), the command runs with
# BEARER_TOKEN from it. The run refuses to start when the token expires in less than 60 minutes. The value is never
# printed or stored; manifest.json records only "token_file_used": true or false.
#
# Fixtures: unless FIXTURE_CHECK=0 (default 1), scripts/setup_fixtures.sh --check runs before anything is reset or
# recorded, and the run refuses to start (exit 5) if organization ORG_ID or its admin wallet is not as the sync test
# needs it. Fix it with scripts/setup_fixtures.sh. Runs that need no token or organization set FIXTURE_CHECK=0.
#
# Creates results/<exp>/<config>/run-<NN>_<UTC>/ containing
#   manifest.json        experiment, config, run, seed, command, start/end, exit code, git commits, and "params"
#                        from manifest_extra.json when the command wrote one
#   machine/             machine_info.txt (no serials or UUIDs)
#   telemetry/           host.csv, docker_stats.jsonl, thermal.log, macmon.jsonl (if available)
#   events.csv           markers (run_start, load_end, post_wait_end, faults via scripts/mark.sh)
#   db/                  health snapshots before/after, exported tables
#   logs/                redacted docker logs of LOG_CONTAINERS for the run window, redaction_report.txt (SERVICE_LOGS=1, default)
#   db/forensic/         pg_dump + row counts at pre_reset (with --reset), pre_run and post_run (FORENSIC_DUMP=1, default);
#                        the dumps contain account data and must stay private, only their hashes are published
#   stdout.log           command output
#   SHA256SUMS           checksums of every file
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[[ -f "$ROOT/experiments.env" ]] && source "$ROOT/experiments.env"
# RUN_OVERRIDES: a file sourced after experiments.env, for one experiment's own settings (tables, token, log containers).
if [[ -n "${RUN_OVERRIDES:-}" ]]; then source "$RUN_OVERRIDES" || exit 2; export RUN_OVERRIDES; fi
export PERF_DIR="$ROOT" FINCUBE_DIR="${FINCUBE_DIR:-}"

FORENSIC_DUMP="${FORENSIC_DUMP:-1}"   # 1 = database snapshots before and after the run
SERVICE_LOGS="${SERVICE_LOGS:-1}"     # 1 = redacted service logs for the run window
EXP="" CONFIG="default" RUN="" SEED="" RESET=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --exp) EXP="$2"; shift 2 ;;
    --config) CONFIG="$2"; shift 2 ;;
    --run) RUN="$2"; shift 2 ;;
    --seed) SEED="$2"; shift 2 ;;
    --reset) RESET=1; shift ;;
    --) shift; break ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
[[ -n "$EXP" && -n "$RUN" && $# -gt 0 ]] || { sed -n 3,6p "$0"; exit 2; }

# Paper runs must come from committed code.
for d in "$ROOT" "$FINCUBE_DIR"; do
  [[ -n "$d" && -d "$d/.git" ]] || continue
  if [[ -n "$(git -C "$d" status --porcelain)" && "${ALLOW_DIRTY:-0}" != "1" ]]; then
    echo "uncommitted changes in $d; commit first (or ALLOW_DIRTY=1 for a trial run)" >&2; exit 3
  fi
done

# Optional API token. Checked before anything is created or reset; the value is never printed.
TOKEN_FILE_USED=false
TOKEN_MIN_MINUTES=60
if [[ -n "${TOKEN_FILE:-}" ]]; then
  if [[ -r "$TOKEN_FILE" ]]; then
    python3 -I "$ROOT/scripts/token_tool.py" check "$TOKEN_FILE" "$TOKEN_MIN_MINUTES" || exit "$?"
    TOKEN_FILE_USED=true
  else
    echo "WARNING: TOKEN_FILE is set but not readable ($TOKEN_FILE); running without a token" >&2
  fi
fi

# Fixtures must be in place before anything is reset or recorded.
FIXTURE_CHECK="${FIXTURE_CHECK:-1}"
if [[ "$FIXTURE_CHECK" == "1" ]]; then
  "$ROOT/scripts/setup_fixtures.sh" --check || { echo "refusing to start: fixture check failed (see above; FIXTURE_CHECK=0 skips it)" >&2; exit 5; }
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
export RUN_DIR="$ROOT/results/$EXP/$CONFIG/run-$(printf '%02d' "$RUN")_$STAMP"
export SEED
mkdir -p "$RUN_DIR"/{machine,db}
now() { python3 -c 'import datetime as d; print(d.datetime.now(d.timezone.utc).isoformat(timespec="milliseconds"))'; }
commit() { [[ -n "$1" && -d "$1/.git" ]] && git -C "$1" rev-parse HEAD || echo ""; }

have_db() { command -v docker >/dev/null && [[ -n "${DB_TARGETS:-}" ]]; }
forensic() { # tag; a failed snapshot is reported but does not abort the run
  [[ "$FORENSIC_DUMP" == "1" ]] && have_db || return 0
  "$ROOT/scripts/db_tools.sh" dump "$RUN_DIR/db" "$1" || echo "WARNING: forensic snapshot '$1' failed" >&2
}

[[ "$RESET" == "1" ]] && forensic pre_reset
[[ "$RESET" == "1" ]] && "$ROOT/scripts/db_tools.sh" reset --yes
"$ROOT/scripts/machine_info.sh" "$RUN_DIR/machine" >/dev/null
have_db && "$ROOT/scripts/db_tools.sh" health "$RUN_DIR/db" pre
forensic pre_run
"$ROOT/scripts/telemetry.sh" start "$RUN_DIR"
trap '"$ROOT/scripts/telemetry.sh" stop "$RUN_DIR" >/dev/null 2>&1' EXIT INT TERM

START="$(now)"; "$ROOT/scripts/mark.sh" run_start "seed=$SEED"
CMDLINE=("$@"); CMDLINE=("${CMDLINE[@]//\$RUN_DIR/$RUN_DIR}")
if [[ "$TOKEN_FILE_USED" == true ]]; then
  # The token is loaded in a subshell, so it is not in this script's environment or in the steps after the command.
  ( source "$TOKEN_FILE" && export BEARER_TOKEN && exec "${CMDLINE[@]}" ) 2>&1 | tee "$RUN_DIR/stdout.log"
else
  "${CMDLINE[@]}" 2>&1 | tee "$RUN_DIR/stdout.log"
fi
CODE="${PIPESTATUS[0]}"
"$ROOT/scripts/mark.sh" load_end "exit=$CODE"

WAIT="${POST_RUN_WAIT:-0}"
if [[ "$WAIT" -gt 0 ]]; then echo "recording $WAIT s more for batch jobs to finish..."; sleep "$WAIT"; fi
"$ROOT/scripts/mark.sh" post_wait_end ""
END="$(now)"

forensic post_run
LOGS_RC=0
if [[ "$SERVICE_LOGS" == "1" ]]; then
  "$ROOT/scripts/service_logs.sh" "$RUN_DIR" "$START" "$END" || { LOGS_RC=$?; echo "ERROR: service logs failed (exit $LOGS_RC); see messages above" >&2; }
fi
if have_db; then
  "$ROOT/scripts/db_tools.sh" health "$RUN_DIR/db" post
  "$ROOT/scripts/db_tools.sh" export "$RUN_DIR/db"
fi
"$ROOT/scripts/telemetry.sh" stop "$RUN_DIR"; trap - EXIT INT TERM

python3 - "$RUN_DIR/manifest.json" <<EOF
import json, os, sys
manifest = {
  "experiment": "$EXP", "config": "$CONFIG", "run": int("$RUN"), "seed": "$SEED",
  "start_utc": "$START", "end_utc": "$END", "post_run_wait_s": int("$WAIT"), "exit_code": int("$CODE"),
  "command": $(python3 -c 'import json,sys; print(json.dumps(sys.argv[1:]))' "${CMDLINE[@]}"),
  "commits": {"performance-testing": "$(commit "$ROOT")", "fincube": "$(commit "$FINCUBE_DIR")"},
  "allow_dirty": "${ALLOW_DIRTY:-0}" == "1",
  "token_file_used": "$TOKEN_FILE_USED" == "true",
  "env": {k: v for k, v in {"SAMPLE_INTERVAL": "${SAMPLE_INTERVAL:-1}", "DOCKER_INTERVAL": "${DOCKER_INTERVAL:-2}", "FORENSIC_DUMP": "$FORENSIC_DUMP", "SERVICE_LOGS": "$SERVICE_LOGS", "FIXTURE_CHECK": "$FIXTURE_CHECK"}.items()},
}
# An experiment's own parameters: the command writes them to $RUN_DIR/manifest_extra.json (no secrets).
extra = os.path.join(os.path.dirname(sys.argv[1]), "manifest_extra.json")
if os.path.exists(extra):
    manifest["params"] = json.load(open(extra))
json.dump(manifest, open(sys.argv[1], "w"), indent=2)
EOF
( cd "$RUN_DIR" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 $(command -v shasum >/dev/null && echo "shasum -a 256" || echo sha256sum) > SHA256SUMS )
echo "run saved: $RUN_DIR (exit $CODE)"
[[ "$CODE" == 0 && "$LOGS_RC" != 0 ]] && exit 4   # a run without its redacted logs is incomplete
exit "$CODE"
