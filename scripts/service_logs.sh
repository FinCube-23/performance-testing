#!/usr/bin/env bash
# Redacted service logs for one run.
#   scripts/service_logs.sh <run_dir> <since_utc> <until_utc>
#   scripts/service_logs.sh --check <logs_dir>...     # only re-run the secret check
#
# For each container in LOG_CONTAINERS: docker logs --timestamps --since <since> --until <until>
# (stdout and stderr) -> redact in the pipe -> <run_dir>/logs/<container>.log. Raw logs never touch the disk.
# Redaction (scripts/redact_logs.py), replacing with <redacted>:
#   a) the literal values of every variable named *KEY*, *SECRET*, *PASSWORD*, *TOKEN*, *PASS* or *MNEMONIC*
#      in the files listed in SECRET_ENV_FILES, plus every variable named in SECRET_EXTRA_NAMES, read at run
#      time and never written anywhere. A value matches
#      only as a whole token (not next to a letter, digit or underscore), so a short password does not blank
#      out container names such as kong_gateway;
#   b) patterns: Alchemy/Infura keys (/v2/<key>, /v3/<key>), Bearer tokens, JWTs, credentials in URLs
#      (scheme://user:pass@), and key=/token=/password=/secret= assignments.
# Writes logs/redaction_report.txt (replacement counts per rule and container, never values), then scans
# logs/*.log (only those files) for every known secret value, as whole tokens. Any hit deletes the logs folder
# and exits 3.
# Times are RFC 3339, for example 2026-11-28T10:00:00.000+00:00.
set -uo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
[[ -f "$HERE/experiments.env" ]] && source "$HERE/experiments.env"
[[ -n "${RUN_OVERRIDES:-}" ]] && { source "$RUN_OVERRIDES" || exit 2; }   # one experiment's own log containers, see run_experiment.sh
export SECRET_ENV_FILES="${SECRET_ENV_FILES:-}"
export SECRET_EXTRA_NAMES="${SECRET_EXTRA_NAMES:-}"
REDACT="$HERE/scripts/redact_logs.py"

if [[ "${1:-}" == "--check" ]]; then
  shift; [[ $# -gt 0 ]] || { echo "usage: service_logs.sh --check <logs_dir>..." >&2; exit 2; }
  exec python3 -I "$REDACT" check "$@"
fi

RUN_DIR="${1:?usage: service_logs.sh <run_dir> <since_utc> <until_utc>}"
SINCE="${2:?since_utc}"; UNTIL="${3:?until_utc}"
: "${LOG_CONTAINERS:?set LOG_CONTAINERS in experiments.env}"
: "${SECRET_ENV_FILES:?set SECRET_ENV_FILES in experiments.env}"
LOGS="$RUN_DIR/logs"
LOADED="$(python3 -I "$REDACT" load)" || { echo "cannot load the secret list; no logs written" >&2; exit 2; }
mkdir -p "$LOGS"
CNT="$(mktemp -d "${TMPDIR:-/tmp}/redact-counts.XXXXXX")"   # holds replacement counts only
trap 'rm -rf "$CNT"' EXIT

rc=0
for c in $LOG_CONTAINERS; do
  docker logs --timestamps --since "$SINCE" --until "$UNTIL" "$c" 2>&1 | python3 -I "$REDACT" redact "$CNT/$c.json" > "$LOGS/$c.log"
  st=("${PIPESTATUS[@]}")
  if [[ "${st[0]}" != 0 || "${st[1]}" != 0 || ! -f "$CNT/$c.json" ]]; then
    echo "service log failed: $c (docker=${st[0]}, redact=${st[1]})" >&2
    rm -f "$LOGS/$c.log" "$CNT/$c.json"; rc=1
  fi
done

python3 -I - "$CNT" "$LOGS/redaction_report.txt" "$SINCE" "$UNTIL" "$LOG_CONTAINERS" "$LOADED" <<'PY'
import json, os, sys
cnt, out, since, until, containers, loaded = sys.argv[1:7]
rules = ["literal_secret_values", "alchemy_infura_key", "url_credentials", "bearer_token", "jwt", "key_assignment"]
rows = {}
for c in containers.split():
    p = os.path.join(cnt, c + ".json")
    if os.path.exists(p):
        rows[c] = json.load(open(p))
with open(out, "w") as fh:
    fh.write("Redaction report (replacement counts only, no values)\n")
    fh.write(f"window: {since} .. {until}\n")
    fh.write(f"known secrets: {loaded}\n\n")
    w = max([len(c) for c in rows] + [9])
    fh.write(f"{'container':<{w}}  {'lines':>8}  " + "  ".join(f"{r:>21}" for r in rules) + "\n")
    tot = {r: 0 for r in rules}; tl = 0
    for c, d in rows.items():
        fh.write(f"{c:<{w}}  {d['lines']:>8}  " + "  ".join(f"{d.get(r, 0):>21}" for r in rules) + "\n")
        tl += d["lines"]
        for r in rules: tot[r] += d.get(r, 0)
    fh.write(f"{'total':<{w}}  {tl:>8}  " + "  ".join(f"{tot[r]:>21}" for r in rules) + "\n")
PY

echo "secret check:"
if python3 -I "$REDACT" check "$LOGS" | tee "$CNT/check.txt"; then
  { echo; echo "secret check (every known secret value, whole-token match, in logs/*.log): PASS"; sed -n '/^PASS /p' "$CNT/check.txt"; } >> "$LOGS/redaction_report.txt"
else
  echo "SECRET FOUND IN LOGS: deleting $LOGS" >&2
  rm -rf "$LOGS"; exit 3
fi
exit "$rc"
