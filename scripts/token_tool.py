#!/usr/bin/env python3
"""Token helper for scripts/get_token.sh and scripts/run_experiment.sh.
Never prints a token, an email or a password.

  token_tool.py save <login_response.json> <token_file>
        Store tokens.access from the login response as ONE line,
        export BEARER_TOKEN='<token>', in <token_file> (mode 600, replaced atomically)
        and print: token saved to <token_file>, expires at <UTC time>
  token_tool.py check <token_file> <min_minutes>
        Exit 0 if the token is valid for at least <min_minutes> more minutes,
        5 if it expires sooner (or already has), 6 if the file is unreadable or malformed.
"""
import base64
import datetime as dt
import json
import os
import re
import stat
import sys

JWT = r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
FILE_RE = re.compile(r"^export BEARER_TOKEN='(" + JWT + r")'\n?$")
JWT_RE = re.compile(r"^" + JWT + r"$")


def jwt_exp(token):
    """exp claim (seconds since the epoch) of a JWT, or None. The signature is not checked here."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        return int(exp) if exp is not None else None
    except (ValueError, IndexError, TypeError):
        return None


def utc(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def save(response_path, token_file):
    try:
        with open(response_path, encoding="utf-8") as fh:
            token = json.load(fh)["tokens"]["access"]
    except (OSError, ValueError, KeyError, TypeError):
        print("error: the login response has no tokens.access", file=sys.stderr)
        return 1
    if not isinstance(token, str) or not JWT_RE.match(token):
        print("error: the access token is not in JWT form", file=sys.stderr)
        return 1
    exp = jwt_exp(token)
    tmp = f"{token_file}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(f"export BEARER_TOKEN='{token}'\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, token_file)
    print(f"token saved to {token_file}, expires at {utc(exp) if exp else 'unknown (no exp claim)'}")
    return 0


def check(token_file, min_minutes):
    try:
        mode = os.stat(token_file).st_mode
        with open(token_file, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        print(f"error: cannot read the token file {token_file}: {exc.strerror}", file=sys.stderr)
        return 6
    if stat.S_IMODE(mode) & 0o077:
        print(f"WARNING: {token_file} is readable by other users; run: chmod 600 {token_file}", file=sys.stderr)
    m = FILE_RE.match(text)
    if not m:
        print(f"error: {token_file} has an unexpected format; expected one line: export BEARER_TOKEN='<jwt>'. "
              "Create it with scripts/get_token.sh", file=sys.stderr)
        return 6
    exp = jwt_exp(m.group(1))
    if exp is None:
        print("error: the token has no exp claim, so its expiry cannot be checked", file=sys.stderr)
        return 6
    left = (exp - dt.datetime.now(dt.timezone.utc).timestamp()) / 60
    if left < min_minutes:
        state = "has expired" if left <= 0 else f"expires in {left:.0f} min"
        print(f"error: the token {state} (at {utc(exp)}); at least {min_minutes:g} min are required. "
              "Run scripts/get_token.sh to get a new one", file=sys.stderr)
        return 5
    print(f"token valid until {utc(exp)} ({left:.0f} min left)")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "save":
        sys.exit(save(sys.argv[2], sys.argv[3]))
    if len(sys.argv) == 4 and sys.argv[1] == "check":
        try:
            sys.exit(check(sys.argv[2], float(sys.argv[3])))
        except ValueError:
            sys.exit("min_minutes must be a number")
    sys.exit(__doc__)
