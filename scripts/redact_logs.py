#!/usr/bin/env python3
"""Redaction helper for scripts/service_logs.sh. Never prints or stores secret values.

  redact_logs.py redact <counts_json>   stdin -> stdout, replacing secrets with <redacted>;
                                        writes the number of replacements per rule to <counts_json>
  redact_logs.py load                   read the secret files and print how many variables were found (exit 2 if unreadable)
  redact_logs.py check <dir>...         for every known secret value, scan the *.log files directly inside each
                                        folder (nothing else, so not redaction_report.txt) and require 0 hits;
                                        prints pass/fail per variable NAME, exits 1 on any hit

Known secret values are read at run time from the files listed in SECRET_ENV_FILES (space separated),
for variable names containing KEY, SECRET, PASSWORD, TOKEN, PASS or MNEMONIC, and for every variable named in
SECRET_EXTRA_NAMES (space separated, exact names) even when the name contains none of those words, for example
ALCHEMY_ENDPOINT. They are held in memory only.

A secret value is matched only as a whole token: not preceded or followed by a letter, digit or underscore.
A short value such as a four-letter password therefore does not blank out container names like kong_gateway,
while ":<value>@", "=<value>" and a standalone value are still replaced. The redactor and the check use the
same matcher, so the check reports exactly what the redactor would have replaced.
"""
import glob
import json
import os
import re
import sys
import urllib.parse

NAME_RE = re.compile(r"KEY|SECRET|PASSWORD|TOKEN|PASS|MNEMONIC", re.I)
LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
MIN_LEN = 4  # shorter values would blank out ordinary log text
PLACEHOLDERS = {"true", "false", "null", "none", "yes", "no", "changeme", "<redacted>"}
R = "<redacted>"
HEX_RE = re.compile(r"(?:0x)?[0-9a-fA-F]{32,}")


def variants(value):
    """Forms of one secret value to match: itself, its URL-encoded form and, for long hex values such as
    private keys, the form with or without the 0x prefix (otherwise 0x<hex> would not be a whole token)."""
    forms = {value, urllib.parse.quote(value, safe="")}
    if HEX_RE.fullmatch(value):
        bare = value[2:] if value[:2].lower() == "0x" else value
        forms |= {bare, "0x" + bare}
    return forms


def token_regex(values):
    """One regex matching any of the values as a whole token (longest alternative first)."""
    values = sorted({v for v in values if v}, key=len, reverse=True)
    if not values:
        return None
    return re.compile(r"(?<!\w)(?:" + "|".join(re.escape(v) for v in values) + r")(?!\w)")


def load_secrets():
    """Return ({name: value}, files_read, skipped). Exits 2 if a listed file is unreadable."""
    files = os.environ.get("SECRET_ENV_FILES", "").split()
    if not files:
        sys.exit("SECRET_ENV_FILES is empty: refusing to write logs without a secret list")
    extra_names = set(os.environ.get("SECRET_EXTRA_NAMES", "").split())
    secrets, skipped = {}, 0
    for path in files:
        try:
            fh = open(path, encoding="utf-8", errors="replace")
        except OSError as exc:
            sys.exit(f"cannot read secret env file {path}: {exc.strerror}")
        with fh:
            for line in fh:
                if line.lstrip().startswith("#"):
                    continue
                m = LINE_RE.match(line.rstrip("\n"))
                if not m or not (NAME_RE.search(m.group(1)) or m.group(1) in extra_names):
                    continue
                name, val = m.group(1), m.group(2)
                if val[:1] in "\"'" and val.endswith(val[:1]) and len(val) >= 2:
                    val = val[1:-1]
                else:
                    val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
                if not val:
                    continue
                if len(val) < MIN_LEN or val.lower() in PLACEHOLDERS:
                    skipped += 1
                    continue
                secrets[f"{os.path.basename(os.path.dirname(os.path.abspath(path)))}/{name}"] = val
    return secrets, len(files), skipped


def build_rules(secrets):
    values = set()
    for v in secrets.values():
        values |= variants(v)
    rules = []
    literal = token_regex(values)
    if literal is not None:
        rules.append(("literal_secret_values", literal, R))
    # Order matters: URL credentials and keys before the generic assignment rule.
    rules += [
        ("alchemy_infura_key", re.compile(r"(?i)((?:alchemy|infura)[\w.\-]*(?::\d+)?/(?:[\w\-]+/)*?v\d+/)[A-Za-z0-9_\-]{8,}"), r"\1" + R),
        ("alchemy_infura_key", re.compile(r"(/v[23]/)(?=[A-Za-z0-9_\-]*\d)[A-Za-z0-9_\-]{16,}"), r"\1" + R),
        ("url_credentials", re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)[^\s/:@\"']+:(?!<redacted>@)[^\s/\"']*@"), r"\1" + R + "@"),
        ("bearer_token", re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=\-]{8,}"), r"\1" + R),
        ("jwt", re.compile(r"eyJ[A-Za-z0-9_\-]{8,}(?:\.[A-Za-z0-9_\-]*){0,2}"), R),
        ("key_assignment", re.compile(r"(?i)(\b[\w.\-]*(?:key|token|password|passwd|secret)[\w.\-]*\s*=\s*[\"']?)(?!<redacted>)[^\s\"'&,;)\]}]{4,}"), r"\1" + R),
        ("key_assignment", re.compile(r"(?i)(\\*\"[\w.\-]*(?:key|token|password|passwd|secret)[\w.\-]*\\*\"\s*:\s*\\*\")(?!<redacted>)[^\"\\]{4,}"), r"\1" + R),
        ("key_assignment", re.compile(r"(?i)(\bx-api-key\s*:\s*)(?!<redacted>)[^\s\"',]{4,}"), r"\1" + R),
    ]
    return rules


def redact(counts_path):
    secrets, _, _ = load_secrets()
    rules = build_rules(secrets)
    counts = {name: 0 for name, _, _ in rules}
    counts["lines"] = 0
    out = sys.stdout.buffer
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", errors="replace")
        for name, rx, repl in rules:
            line, n = rx.subn(repl, line)
            counts[name] += n
        counts["lines"] += 1
        out.write(line.encode("utf-8"))
    out.flush()
    with open(counts_path, "w") as fh:
        json.dump(counts, fh)


def check(dirs):
    secrets, _, skipped = load_secrets()
    files = []
    for d in dirs:
        if not os.path.isdir(d):
            print(f"not a directory: {d}", file=sys.stderr)
            return 2
        files += sorted(glob.glob(os.path.join(d, "*.log")))
    if not files:
        print("warning: no *.log files to scan", file=sys.stderr)
    texts = []
    for path in files:
        with open(path, encoding="utf-8", errors="replace") as fh:
            texts.append(fh.read())
    failed = 0
    for name in sorted(secrets):
        rx = token_regex(variants(secrets[name]))
        hit = any(rx.search(text) for text in texts)
        failed += hit
        print(f"{'FAIL' if hit else 'PASS'} {name}")
    print(f"secret check: {len(secrets)} variables, {failed} with hits in {len(files)} log files "
          f"({skipped} skipped: shorter than {MIN_LEN} characters or a placeholder)")
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "load":
        sec, nfiles, skipped = load_secrets()
        print(f"{len(sec)} secret variables from {nfiles} files ({skipped} skipped: shorter than {MIN_LEN} characters or a placeholder)")
    elif len(sys.argv) == 3 and sys.argv[1] == "redact":
        redact(sys.argv[2])
    elif len(sys.argv) >= 3 and sys.argv[1] == "check":
        sys.exit(check(sys.argv[2:]))
    else:
        sys.exit(__doc__)
