#!/usr/bin/env python3
"""Run planning for the ED-2 experiments (used by run_series.sh and run_one.sh). Needs PyYAML (requirements.txt).

  plan.py check                          the matrix, the configuration files and the gap windows agree
  plan.py shell CONFIG RUN               the parameters of one run as shell assignments (values are shell-quoted)
  plan.py params CONFIG RUN              the same parameters as JSON, for the run manifest (no secrets)
  plan.py observer-env CONFIG RUN OUT    write the observer's env file: the configuration file, the replay server
                                         addresses, the database login read from the audit-trail service's .env,
                                         and DORI_CANONICAL_RPC_URL pointing at the canonical proxy container.
                                         The file is created with mode 600; its content is never printed.
  plan.py proxy-env CONFIG RUN OUT       write the canonical proxy's env file: CANONICAL_TARGET_URL (the real
                                         Alchemy URL read from FinCube's web3/subgraph/.env) and PROXY_RPS.
                                         The file is created with mode 600; the URL is never printed.
  plan.py probe-canonical                ask the canonical RPC for its chain id and for the receipt of the first
                                         ground-truth transaction; prints only the outcome, never the URL
  plan.py configs                        configuration names in matrix order

CONFIG is a name from matrix.yaml, RUN a number 1..len(seeds). Secrets (the database password, the canonical URL)
are read at run time from FinCube's own env files and go only into the mode-600 env file and the request to the
canonical RPC; they are not printed, logged or written anywhere else, and error messages are scrubbed of the URL.
"""
import hashlib
import json
import os
import re
import shlex
import stat
import sys
import urllib.error
import urllib.request

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
MATRIX = os.path.join(HERE, "matrix.yaml")
sys.path.insert(0, HERE)
import make_windows  # noqa: E402  (same folder)

FINCUBE_DIR = os.environ.get("FINCUBE_DIR", "/Users/bs01875/Projects/DORI-FinCube/DAO-Proposal-Governance")
# the replay server and canonical proxy run as containers on the FinCube compose network (run_one.sh)
REPLAY_HOST = "ed2_replay"
PROXY_HOST = "ed2_canonical_proxy"
PROXY_PORT = 28547
DEFAULT_PROXY_RPS = 5
DB_VARS = ["DB_HOST", "DB_PORT", "POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"]
# Set by this tool, never by a configuration file.
RESERVED = set(DB_VARS) | {"DORI_CANONICAL_RPC_URL", "DORI_WS_URL", "DORI_RPC_URL", "DORI_HEAD_RPC_URL"}
ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


class PlanError(Exception):
    pass


def load_matrix(path=MATRIX):
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def sha256_file(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def parse_env_file(path):
    """KEY=VALUE lines, optionally quoted. Comments and blank lines are skipped."""
    out = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            m = ENV_LINE.match(line)
            if not m:
                continue
            k, v = m.groups()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            out[k] = v
    return out


def config_path(matrix, name):
    return os.path.join(HERE, matrix["configs"][name]["env"])


def run_params(matrix, name, run):
    """Everything a run needs, without secrets."""
    if name not in matrix["configs"]:
        raise PlanError("unknown configuration %r (known: %s)" % (name, ", ".join(matrix["configs"])))
    cfg = matrix["configs"][name]
    seeds = matrix["seeds"]
    if not (1 <= run <= len(seeds)):
        raise PlanError("run must be 1..%d" % len(seeds))
    rep = matrix["replay"]
    p = {
        "experiment": matrix["experiment"],
        "config": name,
        "test": cfg["test"],
        "run": run,
        "seed": seeds[run - 1],
        "fault": cfg["fault"],
        "sources": list(cfg["sources"]),
        "q": cfg["q"],
        "replay_rate_blocks_per_s": rep["rate_blocks_per_s"],
        "replay_start_block": rep["start_block"],
        "replay_end_block": rep["end_block"],
        "replay_port": rep["host_port"],
        "proxy_port": PROXY_PORT,
        "settle_quiet_s": matrix["settle"]["quiet_s"],
        "settle_timeout_s": matrix["settle"]["timeout_s"],
        "gap_from": None, "gap_to": None, "gap_logs": None, "gap_close": None,
        "corrupt_rate": None,
    }
    if cfg["fault"] == "gap":
        w = matrix["windows"][run - 1]
        if w["run"] != run or w["seed"] != p["seed"]:
            raise PlanError("matrix windows are not in run order")
        p.update(gap_from=w["from"], gap_to=w["to"], gap_logs=w["logs"],
                 gap_close=bool(matrix["faults"]["gap"]["close_socket"]))
    elif cfg["fault"] == "corrupt":
        p["corrupt_rate"] = matrix["faults"]["corrupt"]["corrupt"]
    else:
        raise PlanError("unknown fault %r" % cfg["fault"])
    p["config_env"] = os.path.relpath(config_path(matrix, name), ROOT)
    p["config_env_sha256"] = sha256_file(config_path(matrix, name))
    p["matrix_sha256"] = sha256_file(MATRIX)
    p["ground_truth"] = rep["ground_truth"]
    p["ground_truth_sha256"] = rep["ground_truth_sha256"]
    return p


def cmd_check(matrix):
    problems = []
    rep = matrix["replay"]
    gt = os.path.join(ROOT, rep["ground_truth"])
    if sha256_file(gt) != rep["ground_truth_sha256"]:
        problems.append("ground truth SHA-256 differs from matrix.yaml")
    seeds = matrix["seeds"]
    if len(seeds) != 10 or len(set(seeds)) != 10:
        problems.append("expected ten distinct seeds")
    for name, cfg in matrix["configs"].items():
        path = config_path(matrix, name)
        if not os.path.exists(path):
            problems.append("%s: missing %s" % (name, path))
            continue
        env = parse_env_file(path)
        if env.get("DORI_SOURCES") != ",".join(cfg["sources"]):
            problems.append("%s: DORI_SOURCES %r != matrix sources %r" % (name, env.get("DORI_SOURCES"), cfg["sources"]))
        if env.get("DORI_Q") != str(cfg["q"]):
            problems.append("%s: DORI_Q %r != matrix q %r" % (name, env.get("DORI_Q"), cfg["q"]))
        if env.get("DORI_BACKFILL_FROM_BLOCK") != str(rep["start_block"]) or \
                env.get("DORI_BACKFILL_TO_BLOCK") != str(rep["end_block"]):
            problems.append("%s: backfill range differs from the replay range" % name)
        bad = sorted(RESERVED & set(env))
        if bad:
            problems.append("%s: the configuration file must not set %s" % (name, ", ".join(bad)))
        for k, v in env.items():
            if re.search(r"KEY|SECRET|PASS|TOKEN|MNEMONIC", k, re.I) or re.search(r"/v[23]/[0-9A-Za-z_-]{16,}", v):
                problems.append("%s: %s looks like a secret" % (name, k))
    # paired design: both configurations of a test are driven by the same seeds and the same faults
    by_test = {}
    for name, cfg in matrix["configs"].items():
        by_test.setdefault(cfg["test"], []).append(name)
    for test, names in by_test.items():
        if len(names) != 2:
            problems.append("test %s has %d configurations, expected 2" % (test, len(names)))
            continue
        for run in range(1, len(seeds) + 1):
            a, b = (run_params(matrix, n, run) for n in names)
            for k in ("seed", "fault", "gap_from", "gap_to", "gap_logs", "gap_close", "corrupt_rate",
                      "replay_rate_blocks_per_s"):
                if a[k] != b[k]:
                    problems.append("test %s run %d: %s differs between %s and %s" % (test, run, k, *names))
    # the gap windows
    blocks, _ = make_windows.load_blocks(gt)
    if matrix["windows"] != make_windows.compute_windows(blocks):
        problems.append("windows differ from experiments/ed2/make_windows.py (run its check command)")
    for w in matrix["windows"]:
        if not (100 <= w["logs"] <= 200):
            problems.append("window %d holds %d logs, not 100..200" % (w["run"], w["logs"]))
    if problems:
        for p in problems:
            print("FAIL:", p, file=sys.stderr)
        return 1
    print("OK: matrix, %d configurations, %d seeds and %d windows are consistent"
          % (len(matrix["configs"]), len(seeds), len(matrix["windows"])))
    return 0


def cmd_shell(matrix, name, run):
    p = run_params(matrix, name, run)
    for k, v in p.items():
        if v is None:
            v = ""
        elif isinstance(v, bool):
            v = "1" if v else "0"
        elif isinstance(v, list):
            v = ",".join(v)
        print("P_%s=%s" % (k.upper(), shlex.quote(str(v))))
    return 0


def scrub(text, secrets):
    for s in secrets:
        if s:
            text = text.replace(s, "<redacted>")
    return re.sub(r"https?://[^\s'\"]+", "<url>", text)


def read_secrets():
    """Database login and canonical URL from FinCube's env files. Never printed."""
    audit_env = os.path.join(FINCUBE_DIR, "backend", "audit-trail-service", ".env")
    sub_env = os.path.join(FINCUBE_DIR, "web3", "subgraph", ".env")
    try:
        audit = parse_env_file(audit_env)
        sub = parse_env_file(sub_env)
    except OSError as exc:
        raise PlanError("cannot read a FinCube env file: %s" % exc.strerror)
    missing = [v for v in DB_VARS if not audit.get(v)]
    if missing:
        raise PlanError("%s lacks %s" % (audit_env, ", ".join(missing)))
    canon = sub.get("ETHEREUM_RPC", "")
    if not canon:
        raise PlanError("ETHEREUM_RPC is not set in web3/subgraph/.env")
    return {k: audit[k] for k in DB_VARS}, canon


def cmd_observer_env(matrix, name, run, out):
    p = run_params(matrix, name, run)
    db, canon = read_secrets()
    port = p["replay_port"]
    lines = []
    with open(config_path(matrix, name), encoding="utf-8") as fh:
        for line in fh:
            if line.strip() and not line.lstrip().startswith("#"):
                lines.append(line.rstrip("\n"))
    env = parse_env_file(config_path(matrix, name))
    bad = sorted(RESERVED & set(env))
    if bad:
        raise PlanError("the configuration file must not set %s" % ", ".join(bad))
    lines += ["%s=%s" % (k, v) for k, v in db.items()]
    lines += [
        "DORI_WS_URL=ws://%s:%d" % (REPLAY_HOST, port),
        "DORI_RPC_URL=http://%s:%d" % (REPLAY_HOST, port),
        "DORI_HEAD_RPC_URL=http://%s:%d" % (REPLAY_HOST, port),
        "DORI_CANONICAL_RPC_URL=http://%s:%d" % (PROXY_HOST, PROXY_PORT),
    ]
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(out, stat.S_IRUSR | stat.S_IWUSR)
    print("observer env written: %d settings, mode 600" % len(lines))
    return 0


def cmd_proxy_env(matrix, name, run, out):
    p = run_params(matrix, name, run)
    _, canon = read_secrets()
    rps = int(os.environ.get("DORI_CANONICAL_RPS", str(DEFAULT_PROXY_RPS)))
    lines = [
        "CANONICAL_TARGET_URL=%s" % canon,
        "PROXY_RPS=%d" % rps,
    ]
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(out, stat.S_IRUSR | stat.S_IWUSR)
    print("proxy env written: port=%d rps=%d mode 600" % (p["proxy_port"], rps))
    return 0


def rpc(url, method, params, timeout=20):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, data=body, headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def cmd_probe_canonical(matrix):
    _, canon = read_secrets()
    rep = matrix["replay"]
    with open(os.path.join(ROOT, rep["ground_truth"]), encoding="utf-8") as fh:
        first = json.loads(fh.readline())
    try:
        chain = rpc(canon, "eth_chainId", [])
        if chain.get("result") != "0xaa36a7":
            print("FAIL: the canonical RPC reports chain id %r, expected 0xaa36a7 (Sepolia)" % chain.get("result"),
                  file=sys.stderr)
            return 1
        rec = rpc(canon, "eth_getTransactionReceipt", [first["transactionHash"]]).get("result")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print("FAIL: canonical RPC unreachable: %s" % scrub(str(exc), [canon]), file=sys.stderr)
        return 1
    ok = bool(rec) and any(l.get("logIndex") == hex(first["logIndex"]) for l in rec.get("logs", []))
    if not ok:
        print("FAIL: the canonical RPC has no receipt log for the first ground-truth log", file=sys.stderr)
        return 1
    print("OK: canonical RPC is Ethereum Sepolia (0xaa36a7) and returns the receipt of the first log")
    return 0


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    try:
        matrix = load_matrix()
        if cmd == "check":
            return cmd_check(matrix)
        if cmd == "configs":
            print("\n".join(matrix["configs"]))
            return 0
        if cmd == "shell":
            return cmd_shell(matrix, argv[2], int(argv[3]))
        if cmd == "params":
            print(json.dumps(run_params(matrix, argv[2], int(argv[3])), indent=2, sort_keys=True))
            return 0
        if cmd == "observer-env":
            return cmd_observer_env(matrix, argv[2], int(argv[3]), argv[4])
        if cmd == "proxy-env":
            return cmd_proxy_env(matrix, argv[2], int(argv[3]), argv[4])
        if cmd == "probe-canonical":
            return cmd_probe_canonical(matrix)
    except PlanError as exc:
        print("plan.py: %s" % exc, file=sys.stderr)
        return 1
    except (IndexError, ValueError):
        print(__doc__)
        return 2
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
