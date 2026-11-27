#!/usr/bin/env bash
# Log in through Kong and save the access token for authenticated runs.
#
#   scripts/get_token.sh            # asks for the email and password (nothing is echoed)
#   scripts/get_token.sh --stdin    # reads the email and the password from two lines on stdin (automation)
#
# POSTs {"email", "password"} to ${KONG_BASE_URL:-http://localhost:3000}/user-management-service/api/users/login
# and stores tokens.access as exactly one line, export BEARER_TOKEN='<token>', in ${TOKEN_FILE:-$HOME/.fincube_token}
# (created with umask 077, mode 600). The path must be outside every git repository.
# It prints only "token saved to <path>, expires at <UTC time>" or an error with the HTTP status. It never prints
# the token, the email or the password, and puts none of them on a command line.
set -euo pipefail
umask 077
HERE="$(cd "$(dirname "$0")" && pwd)"
URL="${KONG_BASE_URL:-http://localhost:3000}/user-management-service/api/users/login"
TOKEN_FILE="${TOKEN_FILE:-$HOME/.fincube_token}"

TOKEN_DIR="$(dirname "$TOKEN_FILE")"
[[ -d "$TOKEN_DIR" ]] || { echo "error: the folder for the token file does not exist: $TOKEN_DIR" >&2; exit 2; }
if git -C "$TOKEN_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "error: refusing to write the token inside a git repository ($TOKEN_DIR); set TOKEN_FILE to a path outside it" >&2
  exit 2
fi

if [[ "${1:-}" == "--stdin" ]]; then
  IFS= read -r EMAIL || true
  IFS= read -r PASSWORD || true
else
  [[ -t 0 ]] || { echo "error: this needs a terminal to ask for the login; run it in your own terminal" >&2; exit 2; }
  IFS= read -rs -p "Email: " EMAIL; echo >&2
  IFS= read -rs -p "Password: " PASSWORD; echo >&2
fi
[[ -n "${EMAIL:-}" && -n "${PASSWORD:-}" ]] || { echo "error: the email and the password are both required" >&2; exit 2; }

RESP="$(mktemp "${TMPDIR:-/tmp}/fincube-login.XXXXXX")"
trap 'rm -f "$RESP"' EXIT

# The login travels from printf (a shell builtin) through python to curl's stdin, so it is never in a command line.
set +e
CODE="$(printf '%s\n%s\n' "$EMAIL" "$PASSWORD" \
  | python3 -I -c 'import json,sys; sys.stdout.write(json.dumps({"email": sys.stdin.readline().rstrip("\n"), "password": sys.stdin.readline().rstrip("\n")}))' \
  | curl -sS -m 30 -o "$RESP" -w '%{http_code}' -X POST "$URL" -H 'Content-Type: application/json' --data-binary @-)"
RC=$?
set -e
unset EMAIL PASSWORD

if [[ $RC -ne 0 ]]; then
  echo "error: could not reach $URL (curl exit $RC); are Kong and the user-management service running?" >&2
  exit 1
fi
if [[ "$CODE" != "200" ]]; then
  case "$CODE" in
    400) hint="the login was rejected: wrong email or password, or an inactive user" ;;
    500) hint="the service rejected the request body: check the email format and that the password has at least 8 characters" ;;
    *) hint="unexpected response" ;;
  esac
  echo "error: login failed with HTTP $CODE ($hint)" >&2
  exit 1
fi

python3 -I "$HERE/token_tool.py" save "$RESP" "$TOKEN_FILE"
