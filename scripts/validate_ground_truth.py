#!/usr/bin/env python3
"""Validate the ground-truth logs against the stress-test dataset and a subgraph.

Checks (read-only; standard library only, Python 3.9+):
  1. file integrity     the JSONL matches its .sha256 file; every line has exactly the six fields;
                        lines are sorted by (blockNumber, logIndex)
  2. duplicates         none by (blockNumber, logIndex), (transactionHash, logIndex) or full line;
                        one block hash per block and one block per transaction
  3. dataset coverage   every hash of datasets/etherscan-transaction-data.js, and of each data/tx_*.csv,
                        is a ProposalAdded log in the ground truth; the dataset has no duplicate hash
  4. beyond the dataset logs whose transaction is not in the dataset (reported, not a failure)
  5. subgraph           every ProposalAdded log has one subgraph entity and the other way round, and they agree on
                        transactionHash, logIndex (decoded little-endian from the last 4 bytes of the entity id),
                        blockNumber, proposalType (topic 1), proposalId (topic 2) and data (the ABI-encoded bytes)
  6. topics             every log carries the ProposalAdded topic0 (a log with another topic0 is a failure,
                        because the subgraph indexes only ProposalAdded)

Exit code 0 when every check passes, 1 on any disagreement, 2 on a usage or connection error.
The counts are printed as one line per figure, and with --json also as a JSON object.

Usage (from the repository root):
    python3 -I scripts/validate_ground_truth.py --subgraph http://localhost:18000/subgraphs/name/fincube-dori-sepolia
"""
import argparse
import collections
import csv
import glob
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROPOSAL_ADDED_TOPIC0 = "0xa7111a86c2f98a3baf7875ce595b4575567bb709a32769f65176d6e1cbed526e"
FIELDS = ["blockHash", "blockNumber", "data", "logIndex", "topics", "transactionHash"]
HASH = r"0x[0-9a-fA-F]{64}"


def load_logs(path):
    with open(path, "rb") as fh:
        raw = fh.read()
    return hashlib.sha256(raw).hexdigest(), [json.loads(line) for line in raw.decode("utf-8").splitlines()]


def load_dataset_hashes(path):
    with open(path, encoding="utf-8") as fh:
        return [h.lower() for h in re.findall(r'trx_hash:\s*"(%s)"' % HASH, fh.read())]


def gql(url, query, timeout):
    req = urllib.request.Request(url, data=json.dumps({"query": query}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.load(resp)
    if "errors" in body:
        raise RuntimeError("subgraph returned errors: %s" % body["errors"])
    return body["data"]


def fetch_entities(url, timeout):
    entities, last = [], ""
    while True:
        q = ('{proposalAddeds(first:1000, orderBy:id, orderDirection:asc, where:{id_gt:"%s"})'
             '{id transactionHash blockNumber proposalId proposalType data}}' % last)
        page = gql(url, q, timeout)["proposalAddeds"]
        if not page:
            return entities
        entities += page
        last = page[-1]["id"]


def abi_bytes(data_hex):
    """Decode the single dynamic `bytes` argument of ProposalAdded(uint8 indexed, uint256 indexed, bytes)."""
    d = data_hex[2:]
    offset = int(d[0:64], 16) * 2
    length = int(d[offset:offset + 64], 16)
    return "0x" + d[offset + 64:offset + 64 + 2 * length]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--subgraph", required=True, help="GraphQL URL of the subgraph")
    ap.add_argument("--jsonl", default=os.path.join(ROOT, "ground-truth", "sepolia_0x5202_8982308_9010600.jsonl"))
    ap.add_argument("--dataset", default=os.path.join(ROOT, "datasets", "etherscan-transaction-data.js"))
    ap.add_argument("--csv-glob", default=os.path.join(ROOT, "data", "tx_*.csv"))
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--json", action="store_true", help="also print the counts as a JSON object")
    args = ap.parse_args()

    failures = []
    counts = collections.OrderedDict()

    def check(name, ok, detail=""):
        if not ok:
            failures.append("%s%s" % (name, ": " + detail if detail else ""))

    # 1. file integrity
    digest, logs = load_logs(args.jsonl)
    counts["logs"] = len(logs)
    counts["jsonl_sha256"] = digest
    sha_file = args.jsonl + ".sha256"
    if os.path.exists(sha_file):
        with open(sha_file, encoding="utf-8") as fh:
            expected = fh.read().split()[0]
        check("sha256 file", expected == digest, "file says %s, content is %s" % (expected, digest))
        counts["sha256_matches_file"] = expected == digest
    else:
        check("sha256 file", False, "%s is missing" % sha_file)
    bad_fields = sum(1 for l in logs if sorted(l) != FIELDS)
    counts["lines_with_wrong_fields"] = bad_fields
    check("fields", bad_fields == 0, "%d lines" % bad_fields)
    is_sorted = logs == sorted(logs, key=lambda l: (l["blockNumber"], l["logIndex"]))
    counts["sorted_by_block_and_logindex"] = is_sorted
    check("order", is_sorted)

    # 6. topics
    not_pa = [l for l in logs if not l["topics"] or l["topics"][0] != PROPOSAL_ADDED_TOPIC0]
    counts["proposal_added_logs"] = len(logs) - len(not_pa)
    counts["other_event_logs"] = len(not_pa)
    check("topic0", not not_pa, "%d logs are not ProposalAdded" % len(not_pa))
    pa = [l for l in logs if l["topics"] and l["topics"][0] == PROPOSAL_ADDED_TOPIC0]

    # 2. duplicates
    def dup_count(keyf):
        return sum(1 for v in collections.Counter(keyf(l) for l in logs).values() if v > 1)
    counts["duplicates_block_logindex"] = dup_count(lambda l: (l["blockNumber"], l["logIndex"]))
    counts["duplicates_tx_logindex"] = dup_count(lambda l: (l["transactionHash"], l["logIndex"]))
    counts["duplicates_full_line"] = dup_count(lambda l: json.dumps(l, sort_keys=True))
    block_hashes, tx_blocks = collections.defaultdict(set), collections.defaultdict(set)
    for l in logs:
        block_hashes[l["blockNumber"]].add(l["blockHash"])
        tx_blocks[l["transactionHash"]].add(l["blockNumber"])
    counts["blocks_with_two_hashes"] = sum(1 for v in block_hashes.values() if len(v) > 1)
    counts["transactions_in_two_blocks"] = sum(1 for v in tx_blocks.values() if len(v) > 1)
    for k in ("duplicates_block_logindex", "duplicates_tx_logindex", "duplicates_full_line",
              "blocks_with_two_hashes", "transactions_in_two_blocks"):
        check(k, counts[k] == 0, str(counts[k]))
    counts["distinct_transactions"] = len(tx_blocks)
    counts["distinct_blocks_with_logs"] = len(block_hashes)
    counts["first_block"] = min(l["blockNumber"] for l in logs)
    counts["last_block"] = max(l["blockNumber"] for l in logs)

    # 3. dataset coverage
    chain_tx = set(tx_blocks)
    pa_tx = {l["transactionHash"] for l in pa}
    ds = load_dataset_hashes(args.dataset)
    dset = set(ds)
    counts["dataset_hashes"] = len(ds)
    counts["dataset_distinct_hashes"] = len(dset)
    counts["dataset_hashes_not_on_chain_as_proposal_added"] = len(dset - pa_tx)
    check("dataset duplicates", len(ds) == len(dset), "%d repeated hashes" % (len(ds) - len(dset)))
    check("dataset coverage", not dset - pa_tx, "%d dataset hashes have no ProposalAdded log" % len(dset - pa_tx))
    csv_files = sorted(glob.glob(args.csv_glob))
    check("csv files", bool(csv_files), "no file matches %s" % args.csv_glob)
    for f in csv_files:
        with open(f, newline="", encoding="utf-8") as fh:
            hs = [r["trx_hash"].lower() for r in csv.DictReader(fh)]
        name = os.path.basename(f)
        counts[name + " rows"] = len(hs)
        counts[name + " distinct_hashes"] = len(set(hs))
        counts[name + " not_in_dataset"] = len(set(hs) - dset)
        counts[name + " not_on_chain"] = len(set(hs) - pa_tx)
        check(name, len(hs) == len(set(hs)) and not set(hs) - dset and not set(hs) - pa_tx,
              "%d repeated, %d not in the dataset, %d not on chain"
              % (len(hs) - len(set(hs)), len(set(hs) - dset), len(set(hs) - pa_tx)))

    # 4. beyond the dataset (information)
    beyond = [l for l in logs if l["transactionHash"] not in dset]
    counts["logs_beyond_dataset"] = len(beyond)
    counts["logs_beyond_dataset_transactions"] = len({l["transactionHash"] for l in beyond})
    if beyond:
        counts["logs_beyond_dataset_first_block"] = min(l["blockNumber"] for l in beyond)
        counts["logs_beyond_dataset_last_block"] = max(l["blockNumber"] for l in beyond)
    in_ds = [l["blockNumber"] for l in logs if l["transactionHash"] in dset]
    counts["dataset_last_block"] = max(in_ds) if in_ds else None

    # 5. subgraph
    try:
        meta = gql(args.subgraph, "{_meta{block{number} hasIndexingErrors deployment}}", args.timeout)["_meta"]
        entities = fetch_entities(args.subgraph, args.timeout)
    except (urllib.error.URLError, OSError, RuntimeError, ValueError, KeyError) as e:
        print("cannot read the subgraph: %s" % e, file=sys.stderr)
        return 2
    counts["subgraph_head_block"] = meta["block"]["number"]
    counts["subgraph_has_indexing_errors"] = meta["hasIndexingErrors"]
    check("subgraph indexing errors", not meta["hasIndexingErrors"])
    check("subgraph head", meta["block"]["number"] >= counts["last_block"],
          "head %s is before the last log %s" % (meta["block"]["number"], counts["last_block"]))
    counts["subgraph_entities"] = len(entities)
    counts["subgraph_distinct_ids"] = len({e["id"] for e in entities})
    check("subgraph ids", len(entities) == counts["subgraph_distinct_ids"], "repeated ids")
    sg, id_mismatch, bad_id = {}, 0, 0
    for e in entities:
        i = e["id"]
        if not re.fullmatch(r"0x[0-9a-f]{72}", i):
            bad_id += 1
            continue
        tx, log_index = i[:66], int.from_bytes(bytes.fromhex(i[66:]), "little")
        if tx != e["transactionHash"].lower():
            id_mismatch += 1
        sg[(tx, log_index)] = e
    counts["subgraph_ids_not_32_plus_4_bytes"] = bad_id
    counts["subgraph_id_vs_transactionHash_mismatches"] = id_mismatch
    check("subgraph id format", bad_id == 0, str(bad_id))
    check("subgraph id vs transactionHash", id_mismatch == 0, str(id_mismatch))
    chain = {(l["transactionHash"], l["logIndex"]): l for l in pa}
    only_chain, only_sg = sorted(set(chain) - set(sg)), sorted(set(sg) - set(chain))
    counts["on_chain_not_in_subgraph"] = len(only_chain)
    counts["subgraph_not_on_chain"] = len(only_sg)
    check("on chain, not in subgraph", not only_chain, "%d, first %s" % (len(only_chain), only_chain[:1]))
    check("in subgraph, not on chain", not only_sg, "%d, first %s" % (len(only_sg), only_sg[:1]))
    mism = collections.Counter()
    agree = 0
    for key in set(chain) & set(sg):
        c, e = chain[key], sg[key]
        ok = True
        if str(c["blockNumber"]) != str(e["blockNumber"]):
            mism["blockNumber"] += 1
            ok = False
        if int(c["topics"][1], 16) != int(e["proposalType"]):
            mism["proposalType"] += 1
            ok = False
        if int(c["topics"][2], 16) != int(e["proposalId"]):
            mism["proposalId"] += 1
            ok = False
        if abi_bytes(c["data"]) != e["data"].lower():
            mism["data"] += 1
            ok = False
        agree += ok
    counts["subgraph_logs_in_full_agreement"] = agree
    for field in ("blockNumber", "proposalType", "proposalId", "data"):
        counts["subgraph_mismatch_" + field] = mism[field]
        check("subgraph " + field, mism[field] == 0, str(mism[field]))
    check("subgraph agreement", agree == len(pa), "%d of %d agree" % (agree, len(pa)))

    width = max(len(k) for k in counts)
    for k, v in counts.items():
        print("%-*s  %s" % (width, k, v))
    if args.json:
        print(json.dumps(counts, indent=2))
    if failures:
        print("\nFAILED (%d):" % len(failures))
        for f in failures:
            print("  - " + f)
        return 1
    print("\nOK: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
