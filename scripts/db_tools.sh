#!/usr/bin/env bash
# Database helpers for experiment runs. Reads experiments.env.
#   scripts/db_tools.sh health <out_dir> <tag>   # snapshot: deadlocks, conflicts, long/idle-in-transaction sessions, locks
#   scripts/db_tools.sh export <out_dir>         # each EXPORT_TABLES_<label> table to CSV
#   scripts/db_tools.sh reset --yes              # TRUNCATE RESET_TABLES_<label>, purge RESET_QUEUES
# The reset never terminates sessions of running services; stop writers first if needed.
set -uo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
[[ -f "$HERE/experiments.env" ]] && source "$HERE/experiments.env"
: "${DB_TARGETS:?set DB_TARGETS in experiments.env}"

psqlc() { # container db user sql
  docker exec -i "$1" psql -X -v ON_ERROR_STOP=1 -U "$3" -d "$2" -c "$4"
}

cmd="${1:?health|export|reset}"; shift
case "$cmd" in
health)
  out="${1:?out_dir}"; tag="${2:-snapshot}"; mkdir -p "$out"
  for t in $DB_TARGETS; do
    IFS='|' read -r label c db user <<<"$t"
    f="$out/${label}_${tag}"
    psqlc "$c" "$db" "$user" "\\copy (SELECT now() AS ts, datname, numbackends, xact_commit, xact_rollback, deadlocks, conflicts, temp_files, blks_read, blks_hit FROM pg_stat_database WHERE datname = current_database()) TO STDOUT WITH CSV HEADER" > "${f}_stat_database.csv" 2>"${f}.err"
    psqlc "$c" "$db" "$user" "\\copy (SELECT now() AS ts, pid, usename, application_name, state, wait_event_type, wait_event, now() - xact_start AS xact_age, now() - state_change AS state_age, left(query, 200) AS query FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()) TO STDOUT WITH CSV HEADER" > "${f}_activity.csv" 2>>"${f}.err"
    psqlc "$c" "$db" "$user" "\\copy (SELECT now() AS ts, l.locktype, l.mode, l.granted, l.relation::regclass AS relation, l.pid FROM pg_locks l JOIN pg_stat_activity a USING (pid) WHERE a.datname = current_database() AND NOT l.granted) TO STDOUT WITH CSV HEADER" > "${f}_waiting_locks.csv" 2>>"${f}.err"
    [[ -s "${f}.err" ]] || rm -f "${f}.err"
  done
  ;;
export)
  out="${1:?out_dir}"; mkdir -p "$out"
  for t in $DB_TARGETS; do
    IFS='|' read -r label c db user <<<"$t"
    var="EXPORT_TABLES_${label}"
    for tbl in ${!var:-}; do
      safe="$(echo "$tbl" | tr -d '"')"
      psqlc "$c" "$db" "$user" "\\copy (SELECT * FROM ${tbl}) TO STDOUT WITH CSV HEADER" > "$out/${label}__${safe}.csv" \
        || echo "export failed: $label $tbl" >&2
    done
  done
  ;;
reset)
  [[ "${1:-}" == "--yes" ]] || { echo "refusing: add --yes (this empties the configured tables)" >&2; exit 2; }
  for t in $DB_TARGETS; do
    IFS='|' read -r label c db user <<<"$t"
    var="RESET_TABLES_${label}"; tables="${!var:-}"
    [[ -n "$tables" ]] || continue
    list="$(echo "$tables" | sed 's/ /, /g')"
    echo "TRUNCATE $label: $list"
    psqlc "$c" "$db" "$user" "TRUNCATE ${list} RESTART IDENTITY CASCADE;" || exit 1
  done
  for q in ${RESET_QUEUES:-}; do
    docker exec "${RABBIT_CONTAINER:-rabbitmq}" rabbitmqctl purge_queue "$q" >/dev/null && echo "purged $q"
  done
  ;;
*) echo "usage: db_tools.sh health|export|reset" >&2; exit 2 ;;
esac
