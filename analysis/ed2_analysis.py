#!/usr/bin/env python3
"""Analysis of the ED-2 observer experiments (Refs: ED-2, R1-5, R2-2, R2-5).

  .venv/bin/python analysis/ed2_analysis.py [--results results/ed2] [--out reports/ed2]
                                            [--matrix experiments/ed2/matrix.yaml]

Reads every run under --results (written by experiments/ed2/run_series.sh), recomputes the EventKey and the evidence
digest of every ground-truth log in Python, and compares them with what the observer recorded.

Ground truth. ground-truth/sepolia_0x5202_8982308_9010600.jsonl, 2,693 logs (N_GT). Keys and digests follow
FinCube's src/dori/event-key.ts, with abi.encode = 32-byte big-endian words:
  EventKey = keccak256( "DORI-EVENT-v1" || enc(uint256 chainId, address contract, bytes32 txHash, uint256 logIndex) )
  Digest   = keccak256( enc(uint256 blockNumber, bytes32 txHash, uint256 logIndex, uint256 proposalId,
                            uint256 proposalType, bytes32 keccak256(data)) )
where data is the VALUE of the event's bytes parameter (the log's ABI-encoded data decoded: offset word, length word,
payload), proposalType is topic 1 and proposalId topic 2. Before anything else the script asserts that the key of the
first log equals 0x6fbdd8fe...51f3, the key FinCube reports for it, and it checks the Python digests against the
observer's own: in every run the digest of every observation by source getlogs (which serves the true log) must equal
the ground-truth digest ("integrity" columns).
Keccak is the pinned package pycryptodome (Crypto.Hash.keccak, the original Keccak-256 used by Ethereum, not SHA3).

Per-run metrics (one row per run, ed2_runs.csv). "Admission" = a row of dori_admissions for the key.
  n_gt                       ground-truth logs (2,693)
  admitted                   ground-truth keys with an admission
  missed_events              ground-truth keys with no admission (rejected, still open, or never observed)
  missed_open                of those, keys still in OBSERVED or CONFLICT when the run ended
  missed_rejected            of those, keys in REJECTED
  missed_unseen              of those, keys with no row in dori_events (no source ever reported them)
  false_admissions           admissions whose digest differs from the ground-truth digest of the same key
  conflict_after_admit       admissions flagged conflict_after_admit (a dissenting digest arrived after admission)
  false_flagged              false admissions that carry the flag (the false admission was detected afterwards)
  false_unflagged            false admissions without the flag (undetected)
  flag_on_correct            flagged admissions whose digest is right (a dissent against a correct admission)
  false_or_flagged           keys that are false admissions or flagged: the union of the two, no double counting
  phantom_admissions         admissions of a key that is not a ground-truth key (expected 0)
  conflicts_detected         keys that entered CONFLICT (dori_events.conflict_at is set) = digest_conflicts +
                             quorum_shortfall_canonical; conflict_after_admit is a different event, not included
  digest_conflicts           keys that entered CONFLICT because two sources reported different digests. The observer
                             stores one CONFLICT state for both causes and no reason column (the reason is only in the
                             state_change log line, whose eventKey is redacted), so the script classifies each key from
                             dori_observations: conflict_at set and at least 2 distinct digests among its non-removed
                             observations
  quorum_shortfall_canonical keys that entered CONFLICT with all observations agreeing on one digest: the hold timeout
                             (DORI_HOLD_MS) expired with fewer than q agreeing sources and the key went to the canonical
                             lookup (the missed-notification path). conflict_at set and exactly 1 distinct digest
  conflicts_logged           state_change lines to CONFLICT in the observer's stdout (cross-check of conflicts_detected)
  digest_conflicts_logged    of those, lines with reason digest_conflict (cross-check of digest_conflicts)
  hold_expired               state_change lines with reason hold_expired (cross-check of quorum_shortfall_canonical)
  via_quorum, via_canonical  admissions by path
  canonical_calls            eth_getTransactionReceipt calls the observer made. The database records the call in
                             dori_events.attempts when it failed (no receipt, RPC error) and when it ended in
                             REJECTED (the observer increments attempts there too), but not when it ended in an
                             admission, so: sum(attempts) + admissions via canonical. A key still unresolved has
                             made sum(attempts) calls.
  rejected_canonical         keys REJECTED by the canonical lookup (reason other than removed)
Recovery time (seconds) = admitted_at - the instant the replay head passed the event's block (head_passed_unix in
replay_events.csv, the replay server's clock on the same Mac). It is defined only for admitted events; missed events
have none and are counted in missed_events. Both clocks are the host's wall clock as seen by Docker Desktop, so
clock_offset_s (below) is reported to show any skew.
  rec_all_{n,mean,median,p95,max}   over all admitted ground-truth events
  rec_gap_{n,mean,median,p95,max}   over admitted events whose block lies inside the gap window (Test 1 only)
  rec_faulty_*                      over events the replay server corrupted (Test 2 only)
  gap_logs, gap_admitted, gap_missed, gap_via_canonical, gap_via_quorum   the gap window's own counts
  gap_first_backfill_obs_s_*        (Test 1) per gap event: observed_at of its first getlogs observation minus the instant
                                    the replay head passed its block (same origin as recovery time); _n, _mean, _median,
                                    _p95, _max over the gap events that have a getlogs observation
  gap_admission_s_*                 (Test 1) per gap event: admitted_at minus the same origin (equals the recovery time)
  gap_admission_minus_backfill_s_*  (Test 1) per gap event: admission_s - first_backfill_obs_s, the time the observer
                                    spent between the first backfill observation and the admission
  time_to_correct_admission_s_*     (Test 2) per corrupted event: admitted_at minus the head-passed instant, only for
                                    events admitted with the ground-truth digest; corrupted events admitted with the
                                    wrong digest, or not admitted, have no value (n counts the correct ones)
  unannounced_loss                  (Test 1) secondary metric: logs outside the gap window that the WebSocket also
                                    missed because the socket was down during reconnect backoff. The getlogs backfill
                                    triggered by the gap callback covers them (same code path as gap events, just
                                    slower), so they are admitted, not missed. Not included in missed_events.
                                    The replay record says "emitted" for them, but no ws observation of them exists.
  gap_ws_observed                   (Test 1) ws observations of events inside the gap window (expected 0)
  clock_offset_s                    min over events of (first_observed_at - head_passed_unix): about 0 or a little
                                    above when the clocks agree; clearly negative means the observer's clock is behind
Throttling columns (from proxy_metrics.json written by the canonical proxy on shutdown)
  proxy_requests     total POST requests forwarded to the Alchemy endpoint
  proxy_429s         HTTP 429 responses received from Alchemy (should be 0 with the token-bucket proxy)
  proxy_retries      retry attempts across all requests (each 429 triggers one retry)
  proxy_queue_wait_s total time (s) requests spent waiting for a token-bucket slot
  proxy_rpc_s        total time (s) spent waiting for Alchemy responses (excluding queue wait)
  None for all five when proxy_metrics.json is absent (run predates the proxy or proxy crashed).

Per-run infrastructure columns
  observer_cpu_mean_pct, observer_cpu_max_pct, observer_mem_max_mib   docker stats of container dori_observer
                             between replay start and the end of the run (100% = one core), from telemetry/
  host_sample_gap_max_s      longest gap between two host telemetry samples (1 s interval). A gap of more than a few
                             seconds means the Mac was suspended or stalled during the run: a warning is printed and the
                             run should not be used
  settled, settle_status     whether the run settled (60 s without an OBSERVED or CONFLICT key) or timed out
  checksums_ok               SHA256SUMS of the run folder verifies
  untouched_tables_ok        row counts of transactions, "Proposal" and onchain_verifications equal before and after

Per configuration (ed2_config_summary.csv): n runs, mean, SD (sample, n-1) and the 95% confidence interval of the
mean, mean +/- t(0.975, n-1) * SD / sqrt(n), for every per-run metric. With one run (the pilot) SD and CI are empty.

Paired differences (ed2_paired_differences.csv): in each test run k of both configurations used the same seed and the
same fault, so d_k = metric(second configuration, run k) - metric(first, run k), second - first in the order of
matrix.yaml: t1-dual-source minus t1-rpc-only, t2-q2 minus t2-q1. Reported: mean difference, SD, 95% CI (t), the
paired t-test p-value and the Wilcoxon signed-rank p-value (exact, zero differences dropped; empty when fewer than
5 pairs or all differences are zero). A metric that is undefined in a run (a recovery time when nothing was
admitted) drops that pair.

Outputs in --out: ed2_runs.csv, ed2_config_summary.csv, ed2_paired_differences.csv, ed2_events.csv.gz (one row per
run and ground-truth log: admitted, via, digest_ok, recovery_s, in_gap, replay action), and the figures
fig_ed2_recovery_ecdf.pdf, fig_ed2_counts.pdf, fig_ed2_paired_differences.pdf.
Run selection: per configuration and run number the newest folder whose manifest has exit_code 0 and a settle outcome
of settled or timeout; other folders are listed on stderr and ignored.
"""
import argparse
import csv
import datetime as dt
import glob
import gzip
import hashlib
import io
import json
import math
import os
import sys

import numpy as np
import pandas as pd
import yaml
from Crypto.Hash import keccak

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXPECTED_FIRST_KEY_PREFIX, EXPECTED_FIRST_KEY_SUFFIX = "0x6fbdd8fe", "51f3"
EVENT_KEY_DOMAIN = b"DORI-EVENT-v1"
CANONICAL_REJECT_REASONS = {"reverted", "log_missing", "log_mismatch", "out_of_scope"}


# ------------------------------------------------------------------ keccak, keys, digests
def keccak256(data: bytes) -> bytes:
    return keccak.new(digest_bits=256, data=data).digest()


def word(n: int) -> bytes:
    return int(n).to_bytes(32, "big")


def addr_word(a: str) -> bytes:
    return bytes(12) + bytes.fromhex(a[2:].lower())


def event_key(chain_id: int, contract: str, tx_hash: str, log_index: int) -> str:
    enc = word(chain_id) + addr_word(contract) + bytes.fromhex(tx_hash[2:]) + word(log_index)
    return "0x" + keccak256(EVENT_KEY_DOMAIN + enc).hex()


def digest(block: int, tx_hash: str, log_index: int, proposal_id: int, proposal_type: int, data_value: bytes) -> str:
    enc = (word(block) + bytes.fromhex(tx_hash[2:]) + word(log_index) + word(proposal_id) + word(proposal_type)
           + keccak256(data_value))
    return "0x" + keccak256(enc).hex()


def decode_bytes_param(data_hex: str) -> bytes:
    """The value of the single `bytes` parameter of an ABI-encoded log data field."""
    raw = bytes.fromhex(data_hex[2:])
    offset = int.from_bytes(raw[0:32], "big")
    length = int.from_bytes(raw[offset:offset + 32], "big")
    return raw[offset + 32:offset + 32 + length]


def load_ground_truth(path, chain_id, contract):
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            lg = json.loads(line)
            value = decode_bytes_param(lg["data"])
            ptype, pid = int(lg["topics"][1], 16), int(lg["topics"][2], 16)
            rows.append({
                "key": event_key(chain_id, contract, lg["transactionHash"], lg["logIndex"]),
                "digest": digest(lg["blockNumber"], lg["transactionHash"], lg["logIndex"], pid, ptype, value),
                "block": lg["blockNumber"], "log_index": lg["logIndex"], "tx": lg["transactionHash"],
                "proposal_type": ptype,
            })
    gt = pd.DataFrame(rows)
    first = gt.sort_values(["block", "log_index"]).iloc[0]["key"]
    if not (first.startswith(EXPECTED_FIRST_KEY_PREFIX) and first.endswith(EXPECTED_FIRST_KEY_SUFFIX)):
        raise SystemExit("key check failed: the key of the first ground-truth log is %s, FinCube reports "
                         "%s...%s" % (first, EXPECTED_FIRST_KEY_PREFIX, EXPECTED_FIRST_KEY_SUFFIX))
    if gt["key"].duplicated().any():
        raise SystemExit("duplicate EventKeys in the ground truth")
    return gt, first


# ------------------------------------------------------------------ reading a run
def read_csv(path, **kw):
    return pd.read_csv(path, keep_default_na=False, na_values=[""], **kw)


def ts(series):
    return pd.to_datetime(series, utc=True, format="mixed")


def epoch(series):
    return ts(series).astype("int64") / 1e9 if len(series) else pd.Series([], dtype=float)


def verify_checksums(run_dir):
    sums = os.path.join(run_dir, "SHA256SUMS")
    if not os.path.exists(sums):
        return False
    with open(sums, encoding="utf-8") as fh:
        lines = [l.rstrip("\n") for l in fh if l.strip()]
    for line in lines:
        want, _, name = line.partition("  ")
        p = os.path.join(run_dir, name)
        if not os.path.isfile(p):
            return False
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest() != want:
            return False
    return True


def find_runs(results_dir, matrix):
    """{(config, run): run_dir}, newest valid folder per pair; also a list of ignored folders."""
    runs, ignored = {}, []
    for cfg in matrix["configs"]:
        for d in sorted(glob.glob(os.path.join(results_dir, cfg, "run-*"))):
            mp = os.path.join(d, "manifest.json")
            if not os.path.exists(mp):
                ignored.append((d, "no manifest"))
                continue
            m = json.load(open(mp))
            params = m.get("params") or {}
            status = (params.get("outcome") or {}).get("status")
            if m.get("exit_code") != 0 or status not in ("settled", "timeout"):
                ignored.append((d, "exit %s, outcome %s" % (m.get("exit_code"), status)))
                continue
            runs[(cfg, int(m["run"]))] = d  # sorted by name = by timestamp: the newest wins
    return runs, ignored


def observer_cpu(run_dir, t0, t1):
    path = os.path.join(run_dir, "telemetry", "docker_stats.jsonl")
    cpu, mem = [], []
    if not os.path.exists(path):
        return None, None, None
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if '"dori_observer"' not in line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            t = dt.datetime.strptime(r["ts_utc"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=dt.timezone.utc).timestamp()
            if t0 is not None and t < t0:
                continue
            if t1 is not None and t > t1:
                continue
            cpu.append(float(r["CPUPerc"].rstrip("%")))
            used = r["MemUsage"].split("/")[0].strip()
            num, unit = float("".join(c for c in used if c in "0123456789.")), "".join(c for c in used if c.isalpha())
            mem.append(num * {"B": 1 / 2 ** 20, "KiB": 1 / 1024, "MiB": 1.0, "GiB": 1024.0}.get(unit, 1.0))
    if not cpu:
        return None, None, None
    return float(np.mean(cpu)), float(np.max(cpu)), float(np.max(mem))


def host_sample_gap(run_dir):
    """Longest gap (s) between consecutive timestamps in telemetry/host.csv, None when there is no such file."""
    path = os.path.join(run_dir, "telemetry", "host.csv")
    if not os.path.exists(path):
        return None
    ts_list = []
    with open(path, encoding="utf-8") as fh:
        next(fh, None)
        for line in fh:
            try:
                ts_list.append(dt.datetime.fromisoformat(line.split(",", 1)[0].replace("Z", "+00:00")).timestamp())
            except ValueError:
                continue
    return float(np.max(np.diff(ts_list))) if len(ts_list) > 1 else None


def stats(values, prefix):
    v = np.asarray([x for x in values if x is not None and not (isinstance(x, float) and math.isnan(x))], float)
    out = {prefix + "_n": int(len(v))}
    names = ("mean", "median", "p95", "max")
    if len(v) == 0:
        out.update({"%s_%s" % (prefix, k): float("nan") for k in names})
    else:
        out.update({prefix + "_mean": float(v.mean()), prefix + "_median": float(np.median(v)),
                    prefix + "_p95": float(np.percentile(v, 95)), prefix + "_max": float(v.max())})
    return out


def analyse_run(run_dir, gt, config, run):
    m = json.load(open(os.path.join(run_dir, "manifest.json")))
    p = m["params"]
    out = {"config": config, "test": p["test"], "run": run, "seed": p["seed"], "fault": p["fault"],
           "sources": ",".join(p["sources"]), "q": p["q"], "run_dir": os.path.relpath(run_dir, ROOT),
           "n_gt": len(gt)}
    db = os.path.join(run_dir, "db")
    events = read_csv(os.path.join(db, "audit__dori_events.csv"))
    obs = read_csv(os.path.join(db, "audit__dori_observations.csv"))
    adm = read_csv(os.path.join(db, "audit__dori_admissions.csv"))
    rep = read_csv(os.path.join(run_dir, "replay_events.csv"))
    for df, cols in ((events, ["first_seen_at", "conflict_at"]), (obs, ["observed_at"]),
                     (adm, ["first_observed_at", "conflict_at", "admitted_at"])):
        for c in cols:
            df[c] = ts(df[c]) if len(df) else df[c]

    g = gt.merge(rep[["transactionHash", "logIndex", "action", "field_changed", "head_passed_unix"]],
                 left_on=["tx", "log_index"], right_on=["transactionHash", "logIndex"], how="left")
    if g["head_passed_unix"].isna().any():
        raise SystemExit("%s: replay_events.csv does not cover every ground-truth log" % run_dir)
    g = g.drop(columns=["transactionHash", "logIndex"])

    adm = adm.rename(columns={"digest": "adm_digest", "conflict_after_admit": "cad"})
    adm["cad"] = adm["cad"].astype(str).str.lower().isin(["t", "true", "1"])
    out["phantom_admissions"] = int((~adm["event_key"].isin(gt["key"])).sum())
    g = g.merge(adm[["event_key", "adm_digest", "via", "cad", "admitted_at", "first_observed_at"]],
                left_on="key", right_on="event_key", how="left")
    g = g.merge(events[["event_key", "state", "reject_reason", "attempts", "conflict_at"]]
                .rename(columns={"conflict_at": "event_conflict_at"}),
                left_on="key", right_on="event_key", how="left", suffixes=("", "_ev"))
    g["admitted"] = g["adm_digest"].notna()
    g["digest_ok"] = g["admitted"] & (g["adm_digest"] == g["digest"])
    g["false_adm"] = g["admitted"] & ~g["digest_ok"]
    g["cad"] = g["cad"].where(g["admitted"], False).astype(bool)
    g["recovery_s"] = np.where(g["admitted"], g["admitted_at"].astype("int64") / 1e9 - g["head_passed_unix"], np.nan)
    gap_from, gap_to = p.get("gap_from"), p.get("gap_to")
    g["in_gap"] = (g["block"] >= gap_from) & (g["block"] <= gap_to) if gap_from else False
    g["corrupted"] = g["action"] == "corrupted"

    out["admitted"] = int(g["admitted"].sum())
    out["missed_events"] = int((~g["admitted"]).sum())
    out["missed_open"] = int((~g["admitted"] & g["state"].isin(["OBSERVED", "CONFLICT"])).sum())
    out["missed_rejected"] = int((~g["admitted"] & (g["state"] == "REJECTED")).sum())
    out["missed_unseen"] = int((~g["admitted"] & g["state"].isna()).sum())
    out["false_admissions"] = int(g["false_adm"].sum())
    out["conflict_after_admit"] = int(g["cad"].sum())
    out["false_flagged"] = int((g["false_adm"] & g["cad"]).sum())
    out["false_unflagged"] = int((g["false_adm"] & ~g["cad"]).sum())
    out["flag_on_correct"] = int((g["digest_ok"] & g["cad"]).sum())
    out["false_or_flagged"] = int((g["false_adm"] | g["cad"]).sum())
    out["conflicts_detected"] = int(g["event_conflict_at"].notna().sum())
    live = obs[~obs["removed"].astype(str).str.lower().isin(["t", "true", "1"])]
    n_digests = live.groupby("event_key")["digest"].nunique().rename("n_digests")
    g = g.merge(n_digests, left_on="key", right_index=True, how="left")
    entered = g["event_conflict_at"].notna()
    out["digest_conflicts"] = int((entered & (g["n_digests"] >= 2)).sum())
    out["quorum_shortfall_canonical"] = int((entered & (g["n_digests"] < 2)).sum())
    out["via_quorum"] = int((g["via"] == "quorum").sum())
    out["via_canonical"] = int((g["via"] == "canonical").sum())
    out["rejected_canonical"] = int(g["reject_reason"].isin(CANONICAL_REJECT_REASONS).sum())
    out["canonical_calls"] = int(g["attempts"].fillna(0).sum()) + out["via_canonical"]

    # the observer's own account (stdout JSON lines)
    n_conflict_log = n_hold = n_digest_log = 0
    stdout = os.path.join(run_dir, "observer_stdout.log")
    if os.path.exists(stdout):
        with open(stdout, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"state_change"' not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("event") == "state_change" and r.get("to") == "CONFLICT":
                    n_conflict_log += 1
                    if r.get("reason") == "hold_expired":
                        n_hold += 1
                    elif r.get("reason") == "digest_conflict":
                        n_digest_log += 1
    out["conflicts_logged"] = n_conflict_log
    out["digest_conflicts_logged"] = n_digest_log
    out["hold_expired"] = n_hold

    out.update(stats(g["recovery_s"], "rec_all"))
    out.update(stats(g.loc[g["in_gap"], "recovery_s"], "rec_gap"))
    out.update(stats(g.loc[g["corrupted"], "recovery_s"], "rec_faulty"))
    gg = g[g["in_gap"]]
    out["gap_logs"] = int(len(gg))
    out["gap_admitted"] = int(gg["admitted"].sum())
    out["gap_missed"] = int((~gg["admitted"]).sum())
    out["gap_via_canonical"] = int((gg["via"] == "canonical").sum())
    out["gap_via_quorum"] = int((gg["via"] == "quorum").sum())
    out["corrupted_logs"] = int(g["corrupted"].sum())

    # integrity checks against the observer's own digests
    o = obs.merge(gt[["key", "digest"]].rename(columns={"digest": "gt_digest"}), left_on="event_key",
                  right_on="key", how="left")
    gl = o[o["source"] == "getlogs"]
    out["integrity_getlogs_obs"] = int(len(gl))
    out["integrity_getlogs_digest_mismatch"] = int((gl["digest"] != gl["gt_digest"]).sum())
    sg = o[o["source"] == "subgraph"]
    out["integrity_subgraph_digest_mismatch"] = int((sg["digest"] != sg["gt_digest"]).sum())
    out["observations_unknown_key"] = int(o["key"].isna().sum())
    ws = o[o["source"] == "ws"]
    ws_wrong = ws[ws["digest"] != ws["gt_digest"]]
    out["ws_observations"] = int(len(ws))
    out["ws_wrong_digest"] = int(len(ws_wrong))
    if p["fault"] == "gap":
        ws_keys = set(ws["event_key"])
        outside = g[~g["in_gap"] & (g["action"] == "emitted")]
        out["unannounced_loss"] = int((~outside["key"].isin(ws_keys)).sum())
        out["gap_ws_observed"] = int(g.loc[g["in_gap"], "key"].isin(ws_keys).sum())
    else:
        out["unannounced_loss"] = out["gap_ws_observed"] = None
    first_gl = obs[obs["source"] == "getlogs"].groupby("event_key")["observed_at"].min().rename("first_gl")
    g = g.merge(first_gl, left_on="key", right_index=True, how="left")
    g["first_backfill_obs_s"] = np.where(g["first_gl"].notna(),
                                         g["first_gl"].astype("int64") / 1e9 - g["head_passed_unix"], np.nan)
    g["admission_s"] = g["recovery_s"]
    g["admission_minus_backfill_s"] = g["admission_s"] - g["first_backfill_obs_s"]
    g["time_to_correct_admission_s"] = np.where(g["corrupted"] & g["digest_ok"], g["recovery_s"], np.nan)
    if p["fault"] == "gap":
        gapev = g[g["in_gap"]]
        out.update(stats(gapev["first_backfill_obs_s"], "gap_first_backfill_obs_s"))
        out.update(stats(gapev["admission_s"], "gap_admission_s"))
        out.update(stats(gapev["admission_minus_backfill_s"], "gap_admission_minus_backfill_s"))
    else:
        for pre in ("gap_first_backfill_obs_s", "gap_admission_s", "gap_admission_minus_backfill_s"):
            out.update(stats([], pre))
    if p["fault"] == "corrupt":
        out.update(stats(g["time_to_correct_admission_s"], "time_to_correct_admission_s"))
    else:
        out.update(stats([], "time_to_correct_admission_s"))
    firsts = obs.groupby("event_key")["observed_at"].min().rename("first_obs")
    g = g.merge(firsts, left_on="key", right_index=True, how="left")
    d0 = g["first_obs"].astype("int64") / 1e9 - g["head_passed_unix"]
    d0 = d0[g["first_obs"].notna()]
    out["clock_offset_s"] = float(d0.min()) if len(d0) else float("nan")

    oc = p.get("outcome", {})
    t0 = ts(pd.Series([oc["replay_started_utc"]])).iloc[0].timestamp() if oc.get("replay_started_utc") else None
    t1 = ts(pd.Series([oc["settle_ended_utc"]])).iloc[0].timestamp() if oc.get("settle_ended_utc") else None
    out["observer_cpu_mean_pct"], out["observer_cpu_max_pct"], out["observer_mem_max_mib"] = observer_cpu(run_dir, t0, t1)
    out["host_sample_gap_max_s"] = host_sample_gap(run_dir)
    out["settled"] = bool(oc.get("settled"))
    out["settle_status"] = oc.get("status")
    out["checksums_ok"] = verify_checksums(run_dir)
    ut = p.get("untouched_tables") or {}
    out["untouched_tables_ok"] = bool(ut.get("unchanged")) and bool(ut.get("before"))

    proxy_metrics_path = os.path.join(run_dir, "proxy_metrics.json")
    if os.path.exists(proxy_metrics_path):
        pm = json.load(open(proxy_metrics_path))
        out["proxy_requests"] = pm.get("requests_total", 0)
        out["proxy_429s"] = pm.get("alchemy_429_total", 0)
        out["proxy_retries"] = pm.get("retries_total", 0)
        out["proxy_queue_wait_s"] = round(pm.get("queue_wait_ms_total", 0) / 1000, 3)
        out["proxy_rpc_s"] = round(pm.get("rpc_ms_total", 0) / 1000, 3)
    else:
        out["proxy_requests"] = out["proxy_429s"] = out["proxy_retries"] = None
        out["proxy_queue_wait_s"] = out["proxy_rpc_s"] = None

    ev = g[["key", "block", "log_index", "admitted", "via", "digest_ok", "false_adm", "cad", "recovery_s", "in_gap",
            "corrupted", "action", "first_backfill_obs_s", "admission_s", "admission_minus_backfill_s",
            "time_to_correct_admission_s"]].copy()
    ev.insert(0, "run", run)
    ev.insert(0, "config", config)
    return out, ev


# ------------------------------------------------------------------ statistics
def mean_sd_ci(values):
    v = np.asarray([x for x in values if x is not None and not pd.isna(x)], float)
    n = len(v)
    if n == 0:
        return n, float("nan"), float("nan"), float("nan"), float("nan")
    mean = float(v.mean())
    if n < 2:
        return n, mean, float("nan"), float("nan"), float("nan")
    from scipy import stats as st
    sd = float(v.std(ddof=1))
    half = float(st.t.ppf(0.975, n - 1)) * sd / math.sqrt(n)
    return n, mean, sd, mean - half, mean + half


def metric_columns(runs):
    skip = {"config", "test", "run", "seed", "fault", "sources", "q", "run_dir", "settle_status", "n_gt"}
    cols = []
    for c in runs.columns:
        if c in skip or runs[c].dtype == object and runs[c].map(lambda x: isinstance(x, str)).any():
            continue
        cols.append(c)
    return cols


def config_summary(runs):
    rows = []
    for cfg, grp in runs.groupby("config", sort=False):
        for c in metric_columns(runs):
            n, mean, sd, lo, hi = mean_sd_ci(grp[c].astype(float))
            rows.append({"config": cfg, "metric": c, "n": n, "mean": mean, "sd": sd, "ci95_low": lo, "ci95_high": hi})
    return pd.DataFrame(rows)


def paired_differences(runs, matrix):
    from scipy import stats as st
    by_test = {}
    for name, cfg in matrix["configs"].items():
        by_test.setdefault(cfg["test"], []).append(name)
    rows = []
    for test, (a, b) in by_test.items():
        ra, rb = runs[runs["config"] == a].set_index("run"), runs[runs["config"] == b].set_index("run")
        common = sorted(set(ra.index) & set(rb.index))
        if not common:
            continue
        for c in metric_columns(runs):
            x = rb.loc[common, c].astype(float) - ra.loc[common, c].astype(float)
            x = x.dropna()
            n, mean, sd, lo, hi = mean_sd_ci(x)
            tp = wp = float("nan")
            if n >= 2 and sd > 0:
                tp = float(st.ttest_1samp(x, 0.0).pvalue)
            if n >= 5 and (x != 0).any():
                try:
                    wp = float(st.wilcoxon(x[x != 0], method="exact").pvalue)
                except (ValueError, TypeError):
                    wp = float("nan")
            rows.append({"test": test, "metric": c, "second": b, "first": a, "n_pairs": n, "mean_diff": mean,
                         "sd_diff": sd, "ci95_low": lo, "ci95_high": hi, "t_test_p": tp, "wilcoxon_p": wp})
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ figures
INK, INK2, GRID, SURFACE = "#191919", "#666666", "#e6e6e6", "#ffffff"
# categorical slots 1 and 2 of the reference palette (validated: CVD dE 26.6, normal-vision dE 35.2); the pair is
# also told apart by marker shape and by direct labels, because orange is below 3:1 against white
SLOT = [("#257de0", "o"), ("#f47230", "D")]


def style():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({
        "figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "savefig.facecolor": SURFACE,
        "text.color": INK, "axes.labelcolor": INK, "xtick.color": INK2, "ytick.color": INK2, "axes.edgecolor": GRID,
        "axes.spines.top": False, "axes.spines.right": False, "font.size": 9, "axes.titlesize": 10,
        "axes.titleweight": "bold", "axes.titlelocation": "left", "grid.color": GRID, "grid.linewidth": 0.6,
        "legend.frameon": False, "pdf.fonttype": 42,
    })
    return plt


def tests_of(matrix):
    by_test = {}
    for name, cfg in matrix["configs"].items():
        by_test.setdefault(cfg["test"], []).append(name)
    return by_test


def fig_ecdf(events, matrix, out):
    plt = style()
    by_test = tests_of(matrix)
    panels = [("t1", "in_gap", "Test 1: events inside the gap window"),
              ("t1", None, "Test 1: all events"),
              ("t2", "corrupted", "Test 2: events with a corrupted notification"),
              ("t2", None, "Test 2: all events")]
    fig, axes = plt.subplots(2, 2, figsize=(9, 6.2))
    for ax, (test, flt, title) in zip(axes.ravel(), panels):
        for i, cfg in enumerate(by_test.get(test, [])):
            e = events[events["config"] == cfg]
            if flt:
                e = e[e[flt]]
            v = np.sort(e["recovery_s"].dropna().to_numpy())
            col, mk = SLOT[i]
            if len(v):
                y = np.arange(1, len(v) + 1) / max(len(e), 1)  # share of ALL events of the set: missed events cap the curve
                ax.step(v, y, where="post", color=col, lw=1.6, label=cfg)
                ax.plot(v[-1], y[-1], marker=mk, ms=6, color=col, mec=SURFACE, mew=1)
        ax.set_title(title)
        ax.set_xlabel("recovery time (s)")
        ax.set_ylabel("share of events admitted")
        ax.set_ylim(0, 1.02)
        ax.grid(True, axis="y")
        ax.set_xscale("symlog", linthresh=1.0)
        ax.set_xlim(left=0)
        if ax.get_legend_handles_labels()[0]:
            ax.legend(loc="lower right")
    fig.suptitle("Recovery time = admitted_at minus the time the replay head passed the block", x=0.01, ha="left",
                 fontsize=9, color=INK2)
    fig.tight_layout(rect=(0, 0, 1, 0.96))
    fig.savefig(out)
    plt.close(fig)


def fig_counts(runs, matrix, out):
    plt = style()
    by_test = tests_of(matrix)
    panels = [("t1", "missed_events", "Test 1: missed events"),
              ("t1", "canonical_calls", "Test 1: canonical lookups"),
              ("t1", "rec_gap_median", "Test 1: median gap recovery (s)"),
              ("t2", "false_admissions", "Test 2: false admissions"),
              ("t2", "digest_conflicts", "Test 2: digest conflicts"),
              ("t2", "canonical_calls", "Test 2: canonical lookups")]
    fig, axes = plt.subplots(2, 3, figsize=(10.5, 6))
    for ax, (test, col_name, title) in zip(axes.ravel(), panels):
        cfgs = by_test.get(test, [])
        wide = {c: runs[runs["config"] == c].set_index("run")[col_name].astype(float) for c in cfgs}
        common = sorted(set.intersection(*[set(w.index) for w in wide.values()])) if wide else []
        for r in common:  # pairs: the same seed and fault in both configurations
            ys = [wide[c].get(r, np.nan) for c in cfgs]
            ax.plot(range(len(cfgs)), ys, color="#b8b8b8", lw=0.7, zorder=1)
        for i, c in enumerate(cfgs):
            color, mk = SLOT[i]
            v = wide[c].dropna()
            ax.scatter([i] * len(v), v, s=26, color=color, marker=mk, edgecolor=SURFACE, linewidth=0.8, zorder=3)
            n, mean, sd, lo, hi = mean_sd_ci(v)
            if n:
                ax.plot([i + 0.18], [mean], marker="_", ms=14, color=INK, zorder=4)
                if n > 1:
                    ax.plot([i + 0.18, i + 0.18], [lo, hi], color=INK, lw=1.2, zorder=4)
        ax.set_xticks(range(len(cfgs)))
        ax.set_xticklabels(cfgs)
        ax.set_xlim(-0.5, max(len(cfgs) - 0.5, 0.5))
        ax.set_title(title)
        ax.grid(True, axis="y")
        ax.set_ylim(bottom=0)
    fig.suptitle("One dot per run; grey lines join the paired runs; black tick and bar: mean and 95% CI",
                 x=0.01, ha="left", fontsize=9, color=INK2)
    fig.tight_layout(rect=(0, 0, 1, 0.96))
    fig.savefig(out)
    plt.close(fig)


def fig_paired(pairs, out):
    plt = style()
    show = [("missed_events", "missed events"), ("false_admissions", "false admissions"),
            ("digest_conflicts", "digest conflicts"),
            ("quorum_shortfall_canonical", "quorum shortfall to canonical"), ("canonical_calls", "canonical lookups"),
            ("rec_all_median", "median recovery, all events (s)"),
            ("rec_gap_median", "median recovery, gap events (s)")]
    tests = sorted(pairs["test"].unique()) if len(pairs) else []
    fig, axes = plt.subplots(1, max(len(tests), 1), figsize=(5.6 * max(len(tests), 1), 4.2), squeeze=False)
    for ax, test in zip(axes[0], tests):
        sub = pairs[pairs["test"] == test].set_index("metric")
        rows = [(lab, sub.loc[m]) for m, lab in show if m in sub.index and sub.loc[m, "n_pairs"] > 0]
        y = np.arange(len(rows))[::-1]
        for yy, (lab, r) in zip(y, rows):
            ax.plot(r["mean_diff"], yy, marker="o", color=SLOT[0][0], ms=7, mec=SURFACE, zorder=3)
            if not pd.isna(r["ci95_low"]):
                ax.plot([r["ci95_low"], r["ci95_high"]], [yy, yy], color=SLOT[0][0], lw=1.6, zorder=2)
        ax.axvline(0, color=INK2, lw=0.8)
        ax.set_yticks(y)
        ax.set_yticklabels([lab for lab, _ in rows])
        if len(sub):
            a, b = sub["first"].iloc[0], sub["second"].iloc[0]
            ax.set_title("%s: %s minus %s" % (test.upper(), b, a))
        ax.set_xlabel("paired difference (mean and 95% CI, runs matched by seed)")
        ax.set_xscale("symlog", linthresh=1.0)
        ax.grid(True, axis="x")
    fig.tight_layout()
    fig.savefig(out)
    plt.close(fig)


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--results", default=os.path.join(ROOT, "results", "ed2"))
    ap.add_argument("--out", default=os.path.join(ROOT, "reports", "ed2"))
    ap.add_argument("--matrix", default=os.path.join(ROOT, "experiments", "ed2", "matrix.yaml"))
    args = ap.parse_args()

    matrix = yaml.safe_load(open(args.matrix, encoding="utf-8"))
    gt_path = os.path.join(ROOT, matrix["replay"]["ground_truth"])
    sha = hashlib.sha256(open(gt_path, "rb").read()).hexdigest()
    if sha != matrix["replay"]["ground_truth_sha256"]:
        raise SystemExit("the ground-truth file does not match matrix.yaml")
    gt, first_key = load_ground_truth(gt_path, 11155111, "0x5202ca1edcbb5a8869d27ae02b5ec41f7f37facf")
    print("ground truth: %d logs; key of the first log %s (matches FinCube's %s...%s)"
          % (len(gt), first_key, EXPECTED_FIRST_KEY_PREFIX, EXPECTED_FIRST_KEY_SUFFIX))

    found, ignored = find_runs(args.results, matrix)
    for d, why in ignored:
        print("ignored %s (%s)" % (os.path.relpath(d, ROOT), why), file=sys.stderr)
    if not found:
        raise SystemExit("no complete runs under %s" % args.results)
    order = {c: i for i, c in enumerate(matrix["configs"])}
    runs_rows, ev_frames = [], []
    for (cfg, run), d in sorted(found.items(), key=lambda kv: (order[kv[0][0]], kv[0][1])):
        row, ev = analyse_run(d, gt, cfg, run)
        runs_rows.append(row)
        ev_frames.append(ev)
        print("%-15s run %2d: admitted %d/%d, missed %d, false %d, digest_conflicts %d, shortfall %d" % (
            cfg, run, row["admitted"], row["n_gt"], row["missed_events"], row["false_admissions"],
            row["digest_conflicts"], row["quorum_shortfall_canonical"]))
        if (row["digest_conflicts"] != row["digest_conflicts_logged"]
                or row["quorum_shortfall_canonical"] != row["hold_expired"]):
            print("WARNING: %s run %d: database classification (%d/%d) differs from the log (%d/%d)" % (
                cfg, run, row["digest_conflicts"], row["quorum_shortfall_canonical"],
                row["digest_conflicts_logged"], row["hold_expired"]), file=sys.stderr)
    runs = pd.DataFrame(runs_rows)
    events = pd.concat(ev_frames, ignore_index=True)

    os.makedirs(args.out, exist_ok=True)
    runs.to_csv(os.path.join(args.out, "ed2_runs.csv"), index=False)
    summary = config_summary(runs)
    summary.to_csv(os.path.join(args.out, "ed2_config_summary.csv"), index=False)
    pairs = paired_differences(runs, matrix)
    pairs.to_csv(os.path.join(args.out, "ed2_paired_differences.csv"), index=False)
    with gzip.open(os.path.join(args.out, "ed2_events.csv.gz"), "wt", encoding="utf-8", newline="") as fh:
        events.to_csv(fh, index=False)
    fig_ecdf(events, matrix, os.path.join(args.out, "fig_ed2_recovery_ecdf.pdf"))
    fig_counts(runs, matrix, os.path.join(args.out, "fig_ed2_counts.pdf"))
    fig_paired(pairs, os.path.join(args.out, "fig_ed2_paired_differences.pdf"))

    slept = runs[runs["host_sample_gap_max_s"].fillna(0) > 5]
    for _, r in slept.iterrows():
        print("WARNING: %s run %d has a %.0f s gap in the host telemetry (the Mac was suspended or stalled): do not "
              "use it" % (r["config"], r["run"], r["host_sample_gap_max_s"]), file=sys.stderr)
    bad = runs[(runs["integrity_getlogs_digest_mismatch"] > 0) | (runs["integrity_subgraph_digest_mismatch"] > 0)
               | (runs["phantom_admissions"] > 0) | (runs["observations_unknown_key"] > 0)]
    if len(bad):
        print("WARNING: the Python keys or digests disagree with the observer's in %d run(s): see the integrity "
              "columns of ed2_runs.csv" % len(bad), file=sys.stderr)
    print("wrote %s" % os.path.relpath(args.out, ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
