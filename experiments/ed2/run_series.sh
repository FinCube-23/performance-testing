#!/usr/bin/env bash
# Run the ED-2 experiments: each run goes through scripts/run_experiment.sh, so it gets its manifest, telemetry,
# checksums, database snapshots and redacted service logs (the observer container's log included).
#
#   experiments/ed2/run_series.sh <config|all> [--runs N] [--from K] [--pilot]
#
#   <config>   t1-rpc-only | t1-dual-source | t2-q1 | t2-q2 (names in matrix.yaml), or all
#   --runs N   runs 1..N of every selected configuration (default: all ten seeds)
#   --from K   start at run K (to continue a series that stopped)
#   --pilot    one run (run 1, seed 1001) of every selected configuration; results go to results/ed2-pilot/
#
# Order: run k of every selected configuration before run k+1, so the two configurations of a pair are run close
# together in time. The series stops at the first run that fails (exit code of run_one.sh other than 0).
# Results: results/ed2/<config>/run-NN_<UTC>/ (results/ed2-pilot/... with --pilot); both are git-ignored.
# Run-specific overrides (run-overrides.env) make a run need no API token and no fixtures, export only the three
# dori_* tables, and add the observer container to the service logs. Never resets or exports transactions, "Proposal"
# or onchain_verifications. Committed code only: run_experiment.sh refuses a dirty tree (ALLOW_DIRTY=1 for a trial).
#
# Needs: Docker with the FinCube stack up (audit-trail database, graph-node with the dataset indexed), the observer
# image (audit-trail-service-audit-app), the replay server image ed2-replay:1 (built here when missing), .venv with requirements.txt, and ETHEREUM_RPC in FinCube's web3/subgraph/.env.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
PY="${ED2_PYTHON:-$ROOT/.venv/bin/python}"
export ED2_PYTHON="$PY"
SUBGRAPH_HOST_URL="${SUBGRAPH_HOST_URL:-http://localhost:18000/subgraphs/name/fincube-dori-sepolia}"

usage() { sed -n 3,11p "$0"; exit 2; }
[[ $# -ge 1 ]] || usage
SEL="$1"; shift
RUNS=10; FROM=1; PILOT=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --runs) RUNS="${2:?}"; shift 2 ;;
    --from) FROM="${2:?}"; shift 2 ;;
    --pilot) PILOT=1; shift ;;
    *) usage ;;
  esac
done
[[ "$RUNS" =~ ^[0-9]+$ && "$FROM" =~ ^[0-9]+$ ]] || usage
[[ -x "$PY" ]] || { echo "python not found at $PY (create .venv and pip install -r requirements.txt, or set ED2_PYTHON)" >&2; exit 3; }

ALL_CONFIGS=($("$PY" "$HERE/plan.py" configs)) || exit 3
if [[ "$SEL" == all ]]; then CONFIGS=("${ALL_CONFIGS[@]}"); else
  [[ " ${ALL_CONFIGS[*]} " == *" $SEL "* ]] || { echo "unknown configuration '$SEL' (known: ${ALL_CONFIGS[*]})" >&2; exit 2; }
  CONFIGS=("$SEL")
fi
EXP=ed2
if [[ "$PILOT" == 1 ]]; then EXP=ed2-pilot; RUNS=1; FROM=1; fi
(( RUNS >= FROM && RUNS <= 10 && FROM >= 1 )) || { echo "--runs must be 1..10 and not below --from" >&2; exit 2; }

# The Mac must not sleep during a series: a sleep freezes the Docker VM and the replay clock in the middle of a run
# (seen in a pilot: 9.5 minutes without a single telemetry sample). caffeinate holds the Mac awake until this script ends.
if command -v caffeinate >/dev/null 2>&1; then caffeinate -i -m -s -w $$ >/dev/null 2>&1 & fi

source "$ROOT/experiments.env" 2>/dev/null || true
FINCUBE_DIR="${FINCUBE_DIR:?set FINCUBE_DIR in experiments.env}"
export FINCUBE_DIR
OBS_DIR="$FINCUBE_DIR/backend/audit-trail-service"

# ---- checks before the first run
"$PY" "$HERE/plan.py" check || exit 3
if [[ "${ALLOW_DIRTY:-0}" != 1 ]]; then
  for d in "$ROOT" "$FINCUBE_DIR"; do
    [[ -z "$(git -C "$d" status --porcelain)" ]] || { echo "uncommitted changes in $d; commit first (ALLOW_DIRTY=1 for a trial)" >&2; exit 3; }
  done
fi
docker info >/dev/null 2>&1 || { echo "docker is not running" >&2; exit 3; }
docker image inspect "${DORI_OBSERVER_IMAGE:-audit-trail-service-audit-app}" >/dev/null 2>&1 || { echo "observer image missing (build audit-trail-service)" >&2; exit 3; }
if ! docker image inspect "${ED2_REPLAY_IMAGE:-ed2-replay:1}" >/dev/null 2>&1; then
  echo "building the replay server image ed2-replay:1 (replay.Dockerfile)"
  docker build -q -t ed2-replay:1 -f "$HERE/replay.Dockerfile" "$HERE" >/dev/null || { echo "image build failed" >&2; exit 3; }
fi
SG="$(curl -s -m 10 -X POST -H 'content-type: application/json' -d '{"query":"{_meta{block{number} hasIndexingErrors}}"}' "$SUBGRAPH_HOST_URL")"
SG_BLOCK="$(echo "$SG" | sed -n 's/.*"number":\([0-9]*\).*/\1/p')"
[[ -n "$SG_BLOCK" && "$SG_BLOCK" -ge 9010600 && "$SG" == *'"hasIndexingErrors":false'* ]] || { echo "the local subgraph is not ready (needs block >= 9010600, no indexing errors): $SG" >&2; exit 3; }
echo "subgraph indexed to block $SG_BLOCK; canonical RPC and replay port are checked by every run"

N=$(( (RUNS - FROM + 1) * ${#CONFIGS[@]} ))
echo "ED-2 series: ${CONFIGS[*]} | runs $FROM..$RUNS | results/$EXP | $N runs, about $(( N * 7 )) minutes"

cleanup() { ( cd "$OBS_DIR" && npm run --silent dori:observer:stop >/dev/null 2>&1 ); }
trap 'cleanup; exit 130' INT TERM

SUMMARY=()
for (( k = FROM; k <= RUNS; k++ )); do
  for cfg in "${CONFIGS[@]}"; do
    eval "$("$PY" "$HERE/plan.py" shell "$cfg" "$k")" || exit 3
    echo; echo "=== $EXP $cfg run $k (seed $P_SEED) ==="
    RUN_OVERRIDES="$HERE/run-overrides.env" POST_RUN_WAIT=0 \
      "$ROOT/scripts/run_experiment.sh" --exp "$EXP" --config "$cfg" --run "$k" --seed "$P_SEED" -- "$HERE/run_one.sh" "$cfg" "$k"
    code=$?
    cleanup   # removes the stopped observer container once its log is saved
    dir="$(ls -d "$ROOT/results/$EXP/$cfg/run-$(printf '%02d' "$k")_"* 2>/dev/null | tail -1)"
    sums="no run folder"
    if [[ -n "$dir" && -f "$dir/SHA256SUMS" ]]; then
      if ( cd "$dir" && shasum -a 256 -c SHA256SUMS >/dev/null 2>&1 ); then sums="SHA256SUMS ok"; else sums="SHA256SUMS FAIL"; fi
    fi
    SUMMARY+=("$cfg run $k exit $code $sums ${dir#$ROOT/}")
    if [[ "$code" != 0 ]]; then
      echo "run failed (exit $code); the series stops here" >&2
      printf '%s\n' "${SUMMARY[@]}"
      exit "$code"
    fi
  done
done
echo; echo "series done:"; printf '%s\n' "${SUMMARY[@]}"
