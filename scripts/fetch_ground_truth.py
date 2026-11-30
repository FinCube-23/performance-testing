#!/usr/bin/env python3
"""Fetch the canonical on-chain logs of one contract with eth_getLogs.

Why: the revision needs a ground truth for "what the chain emitted" that does not depend on the subgraph, the
audit-trail service or any other component under test. This script asks an Ethereum JSON-RPC node for every log of
the DAO contract in a block range and writes them, unchanged, to a JSONL file that can be fingerprinted and
compared with the other sources.

Defaults (Ethereum Sepolia, FincubeTesting contract, the range indexed by the local subgraph):
    contract   0x5202ca1edcbb5a8869d27ae02b5ec41f7f37facf
    blocks     8982308 .. 9010600 (both inclusive)
    window     10 blocks per eth_getLogs call (Alchemy free tier allows 10 blocks)

The RPC URL is a credential. It is read from an environment variable and never printed, logged or written:
  1. the variable is looked up in the process environment first;
  2. otherwise it is read from --env-file (or $RPC_ENV_FILE), a private KEY=VALUE file that is parsed here and not
     executed. Keep that file outside every repository.
Error messages are scrubbed of the URL and of any long token-like string before they are printed or stored.

Output, in ground-truth/ (override with --out-dir):
    sepolia_0x5202_8982308_9010600.jsonl         one log per line, sorted by (blockNumber, logIndex)
    sepolia_0x5202_8982308_9010600.jsonl.sha256  shasum -a 256 -c compatible
    sepolia_0x5202_8982308_9010600.meta.json     range, call count, provider name (no key), times, versions

Each JSONL line has: blockNumber (int), blockHash, transactionHash, logIndex (int), topics, data. Hashes, topics and
data are the lowercase hex strings the node returned. Lines are written with sorted keys and compact separators, so the
same logs always give the same bytes.

A window is only accepted when every log in it has the requested address, lies inside the window and is not marked
removed. Failed calls (HTTP 429/5xx, network errors, JSON-RPC errors) are retried with exponential backoff and jitter;
the script stops with a non-zero exit code if a window still fails after --retries attempts, and it never writes a
partial output file. Requests are spaced by at least --min-interval seconds. An interrupted run can be continued with
--resume: finished windows are kept in <out>.partial (JSON Lines, one record per window) next to the output.

Standard library only (Python 3.9+).

Usage:
    python3 scripts/fetch_ground_truth.py --env-file /path/to/private.env --env-var ETHEREUM_RPC
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import platform
import random
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CONTRACT = "0x5202ca1edcbb5a8869d27ae02b5ec41f7f37facf"
FROM_BLOCK = 8982308
TO_BLOCK = 9010600
WINDOW = 10
CHAIN_ID_SEPOLIA = 11155111
SCRIPT_VERSION = "1"

PROVIDERS = {"alchemy.com": "Alchemy", "infura.io": "Infura", "quiknode.pro": "QuickNode", "ankr.com": "Ankr"}


class FetchError(Exception):
    pass


def parse_env_file(path):
    """Read KEY=VALUE lines without executing anything."""
    values = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
            if not m or line.lstrip().startswith("#"):
                continue
            v = m.group(2)
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            values[m.group(1)] = v
    return values


def provider_name(url):
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    for suffix, name in PROVIDERS.items():
        if host == suffix or host.endswith("." + suffix):
            return name, host
    return "unknown", host


class Rpc:
    def __init__(self, url, min_interval, retries, timeout, backoff_base, backoff_max):
        self.url = url
        self.min_interval = min_interval
        self.retries = retries
        self.timeout = timeout
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.last_start = 0.0
        self.attempts = 0       # every HTTP request sent, including retries
        self.retried = 0        # requests that had to be repeated
        self.next_id = 1

    def scrub(self, text):
        """Remove the URL, its path and any long token-like string from a message."""
        text = str(text)
        parts = urllib.parse.urlparse(self.url)
        for secret in (self.url, parts.path.strip("/"), parts.query, parts.password or "", parts.username or ""):
            if secret and len(secret) >= 4:
                text = text.replace(secret, "<redacted>")
        return re.sub(r"[A-Za-z0-9_\-]{24,}", "<redacted>", text)

    def call(self, method, params, retries=None):
        retries = self.retries if retries is None else retries
        last = "no attempt"
        for attempt in range(1, retries + 1):
            wait = self.min_interval - (time.monotonic() - self.last_start)
            if wait > 0:
                time.sleep(wait)
            self.last_start = time.monotonic()
            self.attempts += 1
            body = json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}).encode()
            self.next_id += 1
            req = urllib.request.Request(
                self.url, data=body, method="POST",
                headers={"Content-Type": "application/json", "Accept": "application/json",
                         "User-Agent": "fetch-ground-truth/" + SCRIPT_VERSION})
            retry_after = None
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                if "error" in payload:
                    err = payload["error"]
                    code = err.get("code") if isinstance(err, dict) else None
                    msg = err.get("message") if isinstance(err, dict) else err
                    last = "JSON-RPC error %s: %s" % (code, self.scrub(msg))
                    # -32005 = rate limited / limit exceeded; -32000..-32099 = server side; 429 style: retry.
                    # -32602 invalid params and -32600 invalid request will not improve by retrying.
                    if code in (-32602, -32600, -32601):
                        raise FetchError(last)
                elif "result" in payload:
                    if attempt > 1:
                        self.retried += 1
                    return payload["result"]
                else:
                    last = "response has neither result nor error"
            except FetchError:
                raise
            except urllib.error.HTTPError as e:
                last = "HTTP %d %s" % (e.code, self.scrub(e.reason))
                ra = e.headers.get("Retry-After") if e.headers else None
                if ra and ra.replace(".", "", 1).isdigit():
                    retry_after = float(ra)
                if e.code in (400, 401, 403, 404):
                    raise FetchError(last)
            except (urllib.error.URLError, socket.timeout, ConnectionError, json.JSONDecodeError, OSError) as e:
                last = "%s: %s" % (type(e).__name__, self.scrub(e))
            if attempt < retries:
                delay = min(self.backoff_max, self.backoff_base * (2 ** (attempt - 1)))
                delay = max(delay * (0.5 + random.random()), retry_after or 0)
                print("  retry %d/%d for %s after %.1fs (%s)" % (attempt, retries - 1, method, delay, last),
                      file=sys.stderr)
                time.sleep(delay)
        raise FetchError("%s failed after %d attempts: %s" % (method, retries, last))


def hex_to_int(value, what):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]+", value):
        raise FetchError("bad %s: %r" % (what, value))
    return int(value, 16)


def normalise(raw, address, lo, hi):
    """Check one raw log and return the canonical record."""
    if str(raw.get("address", "")).lower() != address:
        raise FetchError("log from another address: %s" % raw.get("address"))
    if raw.get("removed"):
        raise FetchError("log marked removed at block %s" % raw.get("blockNumber"))
    block = hex_to_int(raw.get("blockNumber"), "blockNumber")
    if not lo <= block <= hi:
        raise FetchError("log at block %d outside window %d-%d" % (block, lo, hi))
    topics = [str(t).lower() for t in raw.get("topics", [])]
    for t in topics:
        if not re.fullmatch(r"0x[0-9a-f]{64}", t):
            raise FetchError("bad topic %r" % t)
    for key in ("blockHash", "transactionHash"):
        if not re.fullmatch(r"0x[0-9a-fA-F]{64}", str(raw.get(key, ""))):
            raise FetchError("bad %s: %r" % (key, raw.get(key)))
    return {
        "blockNumber": block,
        "blockHash": raw["blockHash"].lower(),
        "transactionHash": raw["transactionHash"].lower(),
        "logIndex": hex_to_int(raw.get("logIndex"), "logIndex"),
        "topics": topics,
        "data": str(raw.get("data", "0x")).lower(),
    }


def dumps(rec):
    return json.dumps(rec, sort_keys=True, separators=(",", ":"))


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def utc_now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--contract", default=CONTRACT)
    ap.add_argument("--from-block", type=int, default=FROM_BLOCK)
    ap.add_argument("--to-block", type=int, default=TO_BLOCK)
    ap.add_argument("--window", type=int, default=WINDOW, help="blocks per eth_getLogs call (default 10)")
    ap.add_argument("--env-var", default="ETHEREUM_RPC", help="name of the variable that holds the RPC URL")
    ap.add_argument("--env-file", default=os.environ.get("RPC_ENV_FILE"),
                    help="private KEY=VALUE file used when the variable is not in the environment "
                         "(default: $RPC_ENV_FILE)")
    ap.add_argument("--out-dir", default="ground-truth")
    ap.add_argument("--name", default=None, help="output base name (default sepolia_<contract4>_<from>_<to>)")
    ap.add_argument("--min-interval", type=float, default=0.25, help="minimum seconds between requests")
    ap.add_argument("--retries", type=int, default=8, help="attempts per call before giving up")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--backoff-base", type=float, default=1.0)
    ap.add_argument("--backoff-max", type=float, default=60.0)
    ap.add_argument("--resume", action="store_true", help="continue from <out>.partial")
    ap.add_argument("--expect-chain-id", type=int, default=CHAIN_ID_SEPOLIA)
    args = ap.parse_args()

    address = args.contract.lower()
    if not re.fullmatch(r"0x[0-9a-f]{40}", address):
        ap.error("--contract is not an address")
    if args.from_block > args.to_block or args.window < 1:
        ap.error("bad block range or window")

    url = os.environ.get(args.env_var)
    if not url and args.env_file:
        url = parse_env_file(args.env_file).get(args.env_var)
    if not url:
        print("RPC URL not found: set %s in the environment or pass --env-file with that variable." % args.env_var,
              file=sys.stderr)
        return 2
    prov, host = provider_name(url)

    base = args.name or "sepolia_%s_%d_%d" % (address[:6], args.from_block, args.to_block)
    os.makedirs(args.out_dir, exist_ok=True)
    out_jsonl = os.path.join(args.out_dir, base + ".jsonl")
    out_sha = out_jsonl + ".sha256"
    out_meta = os.path.join(args.out_dir, base + ".meta.json")
    partial = out_jsonl + ".partial"

    rpc = Rpc(url, args.min_interval, args.retries, args.timeout, args.backoff_base, args.backoff_max)
    started = utc_now()
    try:
        chain_id = hex_to_int(rpc.call("eth_chainId", []), "chainId")
        if chain_id != args.expect_chain_id:
            raise FetchError("chain id is %d, expected %d" % (chain_id, args.expect_chain_id))
        head = hex_to_int(rpc.call("eth_blockNumber", []), "head")
        if head < args.to_block + 64:
            raise FetchError("chain head %d is too close to the end of the range %d" % (head, args.to_block))
        try:
            node_client = rpc.call("web3_clientVersion", [], retries=2)
        except FetchError as e:
            node_client = "unavailable (%s)" % e
    except FetchError as e:
        print("setup failed: %s" % e, file=sys.stderr)
        return 1

    windows = []
    lo = args.from_block
    while lo <= args.to_block:
        windows.append((lo, min(lo + args.window - 1, args.to_block)))
        lo += args.window

    done = {}  # window start -> list of records
    if args.resume and os.path.exists(partial):
        with open(partial, encoding="utf-8") as fh:
            for line in fh:
                rec = json.loads(line)
                done[rec["from"]] = rec["logs"]
        print("resuming: %d of %d windows already fetched" % (len(done), len(windows)), file=sys.stderr)
    elif os.path.exists(partial):
        os.remove(partial)

    print("%s: %d windows of up to %d blocks, blocks %d-%d, contract %s, chain %d, head %d"
          % (prov, len(windows), args.window, args.from_block, args.to_block, address, chain_id, head),
          file=sys.stderr)

    calls = 0
    t0 = time.monotonic()
    try:
        with open(partial, "a", encoding="utf-8") as pf:
            for i, (wlo, whi) in enumerate(windows):
                if wlo in done:
                    continue
                raw = rpc.call("eth_getLogs", [{"fromBlock": hex(wlo), "toBlock": hex(whi), "address": address}])
                calls += 1
                if not isinstance(raw, list):
                    raise FetchError("eth_getLogs returned %s, not a list" % type(raw).__name__)
                recs = [normalise(r, address, wlo, whi) for r in raw]
                done[wlo] = recs
                pf.write(json.dumps({"from": wlo, "to": whi, "logs": recs}, sort_keys=True,
                                    separators=(",", ":")) + "\n")
                pf.flush()
                if (i + 1) % 100 == 0 or i + 1 == len(windows):
                    n = sum(len(v) for v in done.values())
                    print("  window %d/%d (to block %d): %d logs, %d requests, %.0fs"
                          % (i + 1, len(windows), whi, n, rpc.attempts, time.monotonic() - t0), file=sys.stderr)
    except FetchError as e:
        print("fetch failed, no output written (rerun with --resume): %s" % rpc.scrub(e), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted; rerun with --resume", file=sys.stderr)
        return 130
    finished = utc_now()

    logs = [r for w in windows for r in done[w[0]]]
    logs.sort(key=lambda r: (r["blockNumber"], r["logIndex"]))

    # Consistency of what was fetched (the validation against other sources is a separate step).
    seen, dup = set(), 0
    block_hash = {}
    for r in logs:
        key = (r["blockNumber"], r["logIndex"])
        if key in seen:
            dup += 1
        seen.add(key)
        if block_hash.setdefault(r["blockNumber"], r["blockHash"]) != r["blockHash"]:
            print("two block hashes for block %d" % r["blockNumber"], file=sys.stderr)
            return 1
    if dup:
        print("%d duplicate (blockNumber, logIndex) pairs; refusing to write" % dup, file=sys.stderr)
        return 1

    tmp = out_jsonl + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        for r in logs:
            fh.write(dumps(r) + "\n")
    os.replace(tmp, out_jsonl)
    digest = sha256_file(out_jsonl)
    with open(out_sha, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("%s  %s\n" % (digest, os.path.basename(out_jsonl)))

    topic0 = {}
    for r in logs:
        t = r["topics"][0] if r["topics"] else "(anonymous)"
        topic0[t] = topic0.get(t, 0) + 1
    meta = {
        "contract": address,
        "network": "ethereum-sepolia",
        "chain_id": chain_id,
        "from_block": args.from_block,
        "to_block": args.to_block,
        "blocks_in_range": args.to_block - args.from_block + 1,
        "window_blocks": args.window,
        "method": "eth_getLogs",
        "filter": "address only (no topics filter)",
        "windows": len(windows),
        "eth_getLogs_calls": len(windows),
        "eth_getLogs_calls_this_session": calls,
        "http_requests_this_session_including_setup_and_retries": rpc.attempts,
        "calls_that_needed_a_retry": rpc.retried,
        "min_interval_s": args.min_interval,
        "max_attempts_per_call": args.retries,
        "rpc_provider": prov,
        "rpc_host": host,
        "chain_head_block_at_fetch": head,
        "fetch_started_utc": started,
        "fetch_finished_utc": finished,
        "log_count": len(logs),
        "distinct_transactions": len({r["transactionHash"] for r in logs}),
        "distinct_blocks_with_logs": len(block_hash),
        "first_log_block": logs[0]["blockNumber"] if logs else None,
        "last_log_block": logs[-1]["blockNumber"] if logs else None,
        "logs_by_topic0": dict(sorted(topic0.items())),
        "duplicates_blockNumber_logIndex": dup,
        "output_file": os.path.basename(out_jsonl),
        "output_sha256": digest,
        "client_versions": {
            "node_client_web3_clientVersion": node_client,
            "python": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "platform": platform.platform(),
            "script": "scripts/fetch_ground_truth.py v" + SCRIPT_VERSION,
            "script_sha256": sha256_file(os.path.abspath(__file__)),
            "http_client": "urllib (standard library)",
        },
    }
    with open(out_meta, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(meta, fh, indent=2, sort_keys=True)
        fh.write("\n")
    if os.path.exists(partial):
        os.remove(partial)
    print("wrote %s (%d logs), sha256 %s" % (out_jsonl, len(logs), digest), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
