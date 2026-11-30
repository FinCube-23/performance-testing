#!/usr/bin/env bash
# Fixtures for authenticated runs against FinCube through Kong.
#
#   scripts/setup_fixtures.sh            # verify, and fix the admin wallet if it does not match
#   scripts/setup_fixtures.sh --check    # only verify; exit 1 on a mismatch, 2 if a precondition fails
#
# Why: the UMS consumer silently drops a transaction event unless context.organizationId is an existing organization
# and onChainData.signedBy equals the wallet_address of that organization's admin (case-insensitive). The k6 sync
# script signs every request as FIXTURE_WALLET, so organization ORG_ID must exist and its admin must hold that wallet.
#
# Steps: (1) GET organizations/<ORG_ID> and report its name and status; (2) read the token user's profile and require
# that user to be the organization's admin; (3) if the admin's wallet_address is not FIXTURE_WALLET, set it with
# PATCH users/profile/update. Idempotent: nothing is changed when it already matches.
#
# Settings (environment or experiments.env): TOKEN_FILE (required), KONG_BASE_URL (default http://localhost:3000),
# ORG_ID (default 1), FIXTURE_WALLET (default 0x8152f498E91df80bE19a28C83d8596F59FbA80bD, the address the archived
# k6 script used). The token is read from TOKEN_FILE and handed to curl on stdin, never on a command line or to
# the terminal; only status and field names are printed.
set -uo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
[[ -f "$HERE/experiments.env" ]] && source "$HERE/experiments.env"

MODE=apply
case "${1:-}" in
  "") ;;
  --check) MODE=check ;;
  *) echo "usage: setup_fixtures.sh [--check]" >&2; exit 2 ;;
esac
BASE="${KONG_BASE_URL:-http://localhost:3000}/user-management-service/api"
ORG_ID="${ORG_ID:-1}"
WALLET="${FIXTURE_WALLET:-0x8152f498E91df80bE19a28C83d8596F59FbA80bD}"
die() { echo "fixtures: $*" >&2; exit 2; }

[[ "$ORG_ID" =~ ^[0-9]+$ ]] || die "ORG_ID must be an integer"
[[ "$WALLET" =~ ^0x[0-9a-fA-F]{40}$ ]] || die "FIXTURE_WALLET is not a 42-character 0x address"
[[ -n "${TOKEN_FILE:-}" && -r "$TOKEN_FILE" ]] || die "TOKEN_FILE is not set or not readable (create it with scripts/get_token.sh)"
python3 -I "$HERE/scripts/token_tool.py" check "$TOKEN_FILE" 5 || die "the token is not usable"

# api METHOD PATH [JSON_BODY] -> prints the body, then the HTTP status on its own last line.
api() {
  local method="$1" path="$2" body="${3:-}"
  ( source "$TOKEN_FILE" && printf 'header = "Authorization: Bearer %s"\n' "$BEARER_TOKEN" ) |
    curl -sS -m 20 -K - -X "$method" -H 'Content-Type: application/json' ${body:+-d "$body"} -w '\n%{http_code}' "$BASE/$path"
}
# jq-like helper: jget '<python expression over d>' reads JSON on stdin.
jget() { python3 -I -c 'import sys,json; d=json.load(sys.stdin); v=eval(sys.argv[1]); print("" if v is None else v)' "$1" 2>/dev/null; }
parse() { BODY="${1%$'\n'*}"; CODE="${1##*$'\n'}"; }

# (1) organization
parse "$(api GET "organizations/$ORG_ID")"
[[ "$CODE" == 200 ]] || die "organization $ORG_ID not readable (HTTP $CODE)"
ORG_NAME="$(jget 'd["name"]' <<<"$BODY")"; ORG_STATUS="$(jget 'd["offchain_status"]' <<<"$BODY")"
ORG_ACTIVE="$(jget 'd["is_active"]' <<<"$BODY")"; ADMIN_ID="$(jget 'd["organization_admin"]["id"]' <<<"$BODY")"
ADMIN_WALLET="$(jget 'd["organization_admin"]["wallet_address"]' <<<"$BODY")"
[[ -n "$ADMIN_ID" ]] || die "organization $ORG_ID has no admin"
echo "organization $ORG_ID: name=\"$ORG_NAME\" status=$ORG_STATUS active=$ORG_ACTIVE"

# (2) the token user must be that admin (only the admin may change the admin's profile)
parse "$(api GET users/profile)"
[[ "$CODE" == 200 ]] || die "profile not readable (HTTP $CODE)"
ME_ID="$(jget 'd["id"]' <<<"$BODY")"
IS_ADMIN="$(python3 -I -c 'import sys,json; d=json.load(sys.stdin); print(any(o["id"]==int(sys.argv[1]) and o["is_admin"] for o in d["organizations"]))' "$ORG_ID" <<<"$BODY")"
[[ "$ME_ID" == "$ADMIN_ID" && "$IS_ADMIN" == True ]] || die "the token user is not the admin of organization $ORG_ID"

# (3) wallet
lc() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }
if [[ -n "$ADMIN_WALLET" && "$(lc "$ADMIN_WALLET")" == "$(lc "$WALLET")" ]]; then
  echo "admin wallet already matches FIXTURE_WALLET: nothing to do"; exit 0
fi
WAS="empty"; [[ -n "$ADMIN_WALLET" ]] && WAS="a different address"
if [[ "$MODE" == check ]]; then
  echo "MISMATCH: the admin wallet of organization $ORG_ID is $WAS, not FIXTURE_WALLET (run scripts/setup_fixtures.sh)" >&2
  exit 1
fi
parse "$(api PATCH users/profile/update "{\"wallet_address\": \"$WALLET\"}")"
[[ "$CODE" == 200 ]] || die "setting the admin wallet failed (HTTP $CODE): $(printf '%s' "$BODY" | head -c 300)"
parse "$(api GET "organizations/$ORG_ID")"
NEW="$(jget 'd["organization_admin"]["wallet_address"]' <<<"$BODY")"
[[ "$CODE" == 200 && -n "$NEW" && "$(lc "$NEW")" == "$(lc "$WALLET")" ]] || die "the admin wallet did not change as expected"
echo "set the admin wallet of organization $ORG_ID to FIXTURE_WALLET (was $WAS)"
