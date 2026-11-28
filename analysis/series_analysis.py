#!/usr/bin/env python3
"""Analysis of the final stress-test series (DORI paper, R2): idle baseline plus repeated 1800-transaction load runs.

  python3 analysis/series_analysis.py [--root .] [--outdir reports/final-series]

INPUT  Run folders under <root>/results/<experiment>/<config>/run-NN_<UTC>/, found by experiment and config
       (defaults: baseline/idle and stress-1800/sepolia-kong); the newest folder per run number is used and a run
       whose manifest.json has a non-zero exit_code is skipped with a warning. Files read, all inside the run folder:
       manifest.json, events.csv, k6_summary.json, db/audit__transactions.csv, db/dao__Proposal.csv,
       db/ums__onchain_verifications.csv, telemetry/host.csv, telemetry/docker_stats.jsonl, telemetry/thermal.log,
       logs/*.log. Nothing outside results/ is read, and db/forensic/ (the database dumps) is never opened.
       Integrity is not checked here: verify each run with `cd <run> && shasum -a 256 -c SHA256SUMS`.

OUTPUT <outdir>/ (CSV and PDF only)
  run_inventory.csv         one row per run: folder, experiment, config, run, seed, start/end, exit code, commits
  per_run_summary.csv       one row per load run, all metrics below
  cross_run_statistics.csv  mean, standard deviation and 95% confidence interval across the load runs
  baseline.csv              host-level metrics of the idle run
  container_cpu_memory.csv  per container and scenario (baseline, run-1 ...): CPU mean/max, memory mean/max
  per_run_logs.csv          lines and error lines per service log, thermal and power facts, per run
  fig_confirmation_progress.pdf   cumulative accepted and confirmed transactions over time, per run
  fig_container_cpu_over_time.pdf CPU of the busiest containers over time with the run phases from events.csv
  fig_cross_run_means_ci.pdf      per-run values, cross-run mean and 95% CI for the headline metrics

METRIC DEFINITIONS (every timestamp is UTC: the services and the databases run in UTC)
  iterations_sent           the ITERATIONS value in the manifest command (falls back to k6 iterations).
  k6_requests               k6 metric http_reqs.count.      k6_failed_checks   k6 metric checks.fails.
  k6_p95_ms                 k6 http_req_duration p(95) in ms, rounded to 0.1 ms.
  audit_rows                rows in the Audit-Trail table `transactions` after the wait.
  audit_confirmed           audit rows with trx_status = 1 (confirmed).
  confirmation_rate         audit_confirmed / iterations_sent.
  first_reference           earliest created_at in the audit table: the moment the Audit-Trail service accepted the
                            first transaction reference published by Kong.
  confirmation_time (per tx) updated_at of the DAO `Proposal` row with the same transaction hash as the confirmed
                            audit row. The DAO consumer sets it when it handles the confirmation event, and it is
                            available for every confirmed row, so it is the single source used for all latency
                            figures and for the time to the last confirmation. Rows without a DAO row are left out
                            (count in confirmed_without_dao_row; 0 in the final series).
  time_to_last_confirmation_s  (latest confirmation_time) - first_reference, in seconds, rounded to 0.1 s.
  latency_median_s, latency_p95_s, latency_max_s   confirmation_time - audit created_at per transaction, in
                            seconds (rounded to 0.1 s); p95 = sorted(values)[int(0.95 * (n - 1))].
  trace-derived reference    the audit row's trace entry with service "exchange.web3_event_hub.fanout" and status
                            "completed" (earliest timestamp) is the time the confirmation event was published. The
                            trace job (audit-trail-service cron sync-pending-transaction-traces) takes 100 rows every
                            2 minutes in no defined order, so a row only has it once the job has reached the row
                            (rows_with_trace / rows_without_trace, among confirmed rows).
                            It is NOT used for the figures above; it is kept for reference as
                            trace_last_confirmation_utc, trace_time_to_last_confirmation_s and trace_latency_median_s /
                            _p95_s / _max_s (same formulas as above, rows with a trace only).
  gap_trace_vs_dao_median_s, gap_trace_vs_dao_max_s   median and maximum of |trace time - DAO updated_at| in seconds
                            (rounded to 0.01 s) over the confirmed rows that have both, i.e. how far the two
                            sources differ.
  dao_with_onchain_id       DAO `Proposal` rows with proposal_onchain_id not empty and not 0.
  ums_with_onchain_id       UMS `onchain_verifications` rows with onchain_id not empty and not 0.
  ratio3_dao, ratio3_ums    dao_with_onchain_id (ums_with_onchain_id) / audit_confirmed, rounded to 6 decimals.
  unconfirmed               max(iterations_sent - audit_confirmed, 0); unconfirmed_in_audit = audit rows with
                            trx_status != 1. Hashes sent but never accepted cannot be listed from results/ alone.
  host_cpu_peak, host_cpu_mean   max and mean of cpu_pct in telemetry/host.csv over the whole run (percent of the
                            whole machine); *_load_phase restrict the samples to run_start..load_end of events.csv.
  host_mem_used_peak_gb     max mem_used / 2**30.   host_swap_used_max  max swap_used in bytes.
  host_on_ac_power          count of samples per on_ac_power value (all 1 = on AC power throughout).
  peak CPU per container    max CPUPerc in telemetry/docker_stats.jsonl (percent of one core, so it can exceed
                            100); memory = MemUsage (used part) in MiB.
  thermal_samples           lines starting with "##" in thermal.log; thermal_warning_lines = non-empty lines that
                            are neither a "##" header nor a "Note: No ..." line (0 = no thermal or CPU limit seen).
  log_error_lines           lines of a service log matching error|exception|fail|warn|the mark U+2718, ignoring case,
                            after removing terminal colour codes.
  baseline                  the same host and container metrics over the idle run; memory in MiB or GB as named.
  cross-run statistics      over the per-run values as written in per_run_summary.csv: mean, sample standard
                            deviation (n - 1), and the 95% confidence interval mean +/- t(0.975, n - 1) * sd / sqrt(n).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import glob
import json
import math
import os
import re
import statistics as st
import sys
from collections import Counter, defaultdict

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from scipy import stats as sps  # noqa: E402

csv.field_size_limit(10**9)
ANSI = re.compile(r"\x1b\[[0-9;]*m")
ERR = re.compile("error|exception|fail|warn|✘", re.I)
FANOUT = "exchange.web3_event_hub.fanout"
PDF_META = {"CreationDate": None, "Creator": "series_analysis.py", "Producer": "matplotlib"}


def ts(s: str) -> dt.datetime:
    """Parse an ISO timestamp (any number of fractional digits, optional Z or offset) to naive UTC."""
    s = s.strip().replace(" ", "T")
    tz = None
    if s.endswith("Z"):
        s, tz = s[:-1], dt.timezone.utc
    m = re.search(r"[+-]\d\d:?\d\d$", s[10:])
    if m:
        off = m.group(0)
        s = s[: len(s) - len(off)]
        sign = -1 if off[0] == "-" else 1
        hh, mm = int(off[1:3]), int(off[-2:])
        tz = dt.timezone(sign * dt.timedelta(hours=hh, minutes=mm))
    if "." in s:
        a, b = s.split(".")
        s = a + "." + (b + "000000")[:6]
    d = dt.datetime.fromisoformat(s)
    return d.replace(tzinfo=tz).astimezone(dt.timezone.utc).replace(tzinfo=None) if tz else d


def size_bytes(s: str) -> float:
    m = re.match(r"([\d.]+)\s*([A-Za-z]+)", s)
    return float(m.group(1)) * {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "MiB": 2**20, "GB": 1e9, "GiB": 2**30}[m.group(2)]


def read_csv(path: str) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def find_runs(results: str, exp: str, config: str) -> dict[int, str]:
    """run number -> newest run folder for results/<exp>/<config>/run-NN_*."""
    found: dict[int, str] = {}
    for d in sorted(glob.glob(os.path.join(results, exp, config, "run-*_*"))):
        m = re.match(r"run-(\d+)_", os.path.basename(d))
        if m and os.path.isfile(os.path.join(d, "manifest.json")):
            found[int(m.group(1))] = d  # sorted by name, so the newest stamp wins
    return found


def docker_series(folder: str) -> dict[str, list[tuple[dt.datetime, float, float]]]:
    out = defaultdict(list)
    with open(os.path.join(folder, "telemetry", "docker_stats.jsonl"), encoding="utf-8") as fh:
        for line in fh:
            try:
                j = json.loads(line)
                out[j["Name"]].append((ts(j["ts_utc"]), float(j["CPUPerc"].rstrip("%")), size_bytes(j["MemUsage"].split("/")[0]) / 2**20))
            except (ValueError, KeyError):
                continue
    return out


def host_rows(folder: str) -> list[dict]:
    rows = read_csv(os.path.join(folder, "telemetry", "host.csv"))
    for r in rows:
        r["_t"] = ts(r["ts_utc"])
    return rows


def events(folder: str) -> dict[str, dt.datetime]:
    return {r["event"]: ts(r["ts_utc"]) for r in read_csv(os.path.join(folder, "events.csv"))}


def conf_time(row: dict) -> dt.datetime | None:
    try:
        entries = json.loads(row.get("transaction_confirmation_trace") or "[]")
    except ValueError:
        return None
    c = [e["timestamp"] for e in entries if e.get("service") == FANOUT and e.get("status") == "completed" and e.get("timestamp")]
    return ts(min(c)) if c else None


def iterations_sent(manifest: dict, k6_iterations: int) -> int:
    for a in manifest.get("command", []):
        m = re.fullmatch(r"ITERATIONS=(\d+)", a)
        if m:
            return int(m.group(1))
    return k6_iterations


def log_stats(folder: str) -> dict:
    out = {}
    for f in sorted(glob.glob(os.path.join(folder, "logs", "*.log"))):
        lines = [ANSI.sub("", ln) for ln in open(f, encoding="utf-8", errors="replace")]
        out[os.path.basename(f)[:-4]] = (len(lines), sum(1 for ln in lines if ERR.search(ln)))
    return out


def thermal_stats(folder: str) -> tuple[int, int]:
    lines = [ln.strip() for ln in open(os.path.join(folder, "telemetry", "thermal.log"), encoding="utf-8", errors="replace")]
    return (sum(1 for ln in lines if ln.startswith("##")),
            sum(1 for ln in lines if ln and not ln.startswith("##") and not ln.startswith("Note: No ")))


def analyse_load_run(num: int, folder: str) -> dict:
    manifest = json.load(open(os.path.join(folder, "manifest.json")))
    k6 = json.load(open(os.path.join(folder, "k6_summary.json")))["metrics"]
    sent = iterations_sent(manifest, int(k6["iterations"]["count"]))
    audit = read_csv(os.path.join(folder, "db", "audit__transactions.csv"))
    dao = read_csv(os.path.join(folder, "db", "dao__Proposal.csv"))
    ums = read_csv(os.path.join(folder, "db", "ums__onchain_verifications.csv"))
    conf = [r for r in audit if r["trx_status"] == "1"]
    dao_ts = {r["transaction_hash"].lower(): ts(r["updated_at"]) for r in dao}
    pairs, trace_pairs, gaps = [], [], []  # (audit row, DAO confirmation time) / (audit row, trace time) / |gap| in s
    for r in conf:
        d = dao_ts.get(r["trx_hash"].lower())
        t = conf_time(r)
        if d:
            pairs.append((r, d))
        if t:
            trace_pairs.append((r, t))
        if d and t:
            gaps.append(abs((t - d).total_seconds()))
    created = [ts(r["created_at"]) for r in audit]
    first = min(created) if created else None
    last = max(c for _, c in pairs) if pairs else None
    lat = sorted((c - ts(r["created_at"])).total_seconds() for r, c in pairs)
    t_last = max(c for _, c in trace_pairs) if trace_pairs else None
    t_lat = sorted((c - ts(r["created_at"])).total_seconds() for r, c in trace_pairs)
    hosts = host_rows(folder)
    ev = events(folder)
    cpu = [float(r["cpu_pct"]) for r in hosts]
    load = [float(r["cpu_pct"]) for r in hosts if ev["run_start"] <= r["_t"] <= ev["load_end"]]
    dock = docker_series(folder)
    dao_id = sum(1 for r in dao if r["proposal_onchain_id"] not in ("", "0"))
    ums_id = sum(1 for r in ums if r["onchain_id"] not in ("", "0"))
    nconf = len(conf) or 1
    th_samples, th_bad = thermal_stats(folder)
    peaks = {n: max(v[1] for v in s) for n, s in dock.items() if s}
    top = sorted(peaks.items(), key=lambda kv: -kv[1])[:2]
    row = {
        "run": num, "iterations_sent": sent, "k6_requests": int(k6["http_reqs"]["count"]),
        "k6_failed_checks": int(k6["checks"]["fails"]), "k6_p95_ms": round(k6["http_req_duration"]["p(95)"], 1),
        "k6_avg_ms": round(k6["http_req_duration"]["avg"], 1), "audit_rows": len(audit), "audit_confirmed": len(conf),
        "confirmation_rate": round(len(conf) / sent, 6), "first_reference_utc": str(first), "last_confirmation_utc": str(last),
        "time_to_last_confirmation_s": round((last - first).total_seconds(), 1) if pairs else math.nan,
        "confirmed_without_dao_row": len(conf) - len(pairs),
        "latency_median_s": round(st.median(lat), 1) if lat else math.nan,
        "latency_p95_s": round(lat[int(0.95 * (len(lat) - 1))], 1) if lat else math.nan,
        "latency_max_s": round(lat[-1], 1) if lat else math.nan,
        "rows_with_trace": len(trace_pairs), "rows_without_trace": len(conf) - len(trace_pairs),
        "gap_trace_vs_dao_median_s": round(st.median(gaps), 2) if gaps else math.nan,
        "gap_trace_vs_dao_max_s": round(max(gaps), 2) if gaps else math.nan,
        "trace_last_confirmation_utc": str(t_last),
        "trace_time_to_last_confirmation_s": round((t_last - first).total_seconds(), 1) if trace_pairs else math.nan,
        "trace_latency_median_s": round(st.median(t_lat), 1) if t_lat else math.nan,
        "trace_latency_p95_s": round(t_lat[int(0.95 * (len(t_lat) - 1))], 1) if t_lat else math.nan,
        "trace_latency_max_s": round(t_lat[-1], 1) if t_lat else math.nan,
        "dao_rows": len(dao), "dao_with_onchain_id": dao_id, "ratio3_dao": round(dao_id / nconf, 6),
        "ums_rows": len(ums), "ums_with_onchain_id": ums_id, "ratio3_ums": round(ums_id / nconf, 6),
        "unconfirmed": max(sent - len(conf), 0), "unconfirmed_in_audit": len(audit) - len(conf),
        "host_samples": len(hosts), "host_cpu_mean": round(st.mean(cpu), 2), "host_cpu_peak": max(cpu),
        "host_cpu_mean_load_phase": round(st.mean(load), 2) if load else math.nan,
        "host_cpu_peak_load_phase": max(load) if load else math.nan,
        "host_mem_used_peak_gb": round(max(float(r["mem_used"]) for r in hosts) / 2**30, 2),
        "host_swap_used_max": max(float(r["swap_used"]) for r in hosts),
        "host_on_ac_power": ";".join(f"{k}:{v}" for k, v in sorted(Counter(r["on_ac_power"] for r in hosts).items())),
        "thermal_samples": th_samples, "thermal_warning_lines": th_bad,
        "busiest_container": top[0][0] if top else "", "busiest_container_peak_cpu_pct": round(top[0][1], 1) if top else math.nan,
        "second_container": top[1][0] if len(top) > 1 else "", "second_container_peak_cpu_pct": round(top[1][1], 1) if len(top) > 1 else math.nan,
    }
    plot = {"created": sorted(created), "confirmed": sorted(c for _, c in pairs), "first": first, "events": ev,
            "docker": dock, "peaks": peaks}
    return {"row": row, "plot": plot, "manifest": manifest, "logs": log_stats(folder), "dock": dock}


def analyse_baseline(folder: str) -> tuple[list[dict], dict]:
    hosts = host_rows(folder)
    dock = docker_series(folder)
    rows = [
        ("duration_s", len(hosts)), ("host_cpu_mean_pct", round(st.mean(float(r["cpu_pct"]) for r in hosts), 2)),
        ("host_cpu_peak_pct", max(float(r["cpu_pct"]) for r in hosts)),
        ("host_mem_used_mean_gb", round(st.mean(float(r["mem_used"]) for r in hosts) / 2**30, 2)),
        ("host_mem_used_mean_pct", round(st.mean(float(r["mem_pct"]) for r in hosts), 1)),
        ("host_swap_used_max_bytes", max(float(r["swap_used"]) for r in hosts)),
    ]
    return [{"metric": k, "value": v} for k, v in rows], dock


def container_rows(scenario: str, dock: dict) -> list[dict]:
    out = []
    for name, s in sorted(dock.items(), key=lambda kv: -st.mean(x[1] for x in kv[1])):
        cpu, mem = [x[1] for x in s], [x[2] for x in s]
        out.append({"scenario": scenario, "container": name, "samples": len(s), "cpu_mean_pct": round(st.mean(cpu), 2),
                    "cpu_max_pct": max(cpu), "mem_mean_mib": round(st.mean(mem), 1), "mem_max_mib": round(max(mem), 1)})
    return out


STAT_METRICS = [
    ("confirmation_rate", "confirmation rate"), ("ratio3_dao", "Ratio3 DAO"), ("ratio3_ums", "Ratio3 UMS"),
    ("time_to_last_confirmation_s", "time to last confirmation (s)"), ("k6_p95_ms", "k6 http_req_duration p95 (ms)"),
    ("host_cpu_peak", "peak host CPU, whole run (%)"), ("host_cpu_peak_load_phase", "peak host CPU, load phase (%)"),
    ("host_cpu_mean_load_phase", "mean host CPU, load phase (%)"), ("latency_median_s", "per-transaction latency, median (s), DAO time"),
    ("latency_p95_s", "per-transaction latency, p95 (s), DAO time"),
]


def mean_ci(xs: list[float]) -> tuple[float, float, float, float]:
    n = len(xs)
    m = st.mean(xs)
    sd = st.stdev(xs) if n > 1 else math.nan
    h = sps.t.ppf(0.975, n - 1) * sd / math.sqrt(n) if n > 1 else math.nan
    return m, sd, m - h, m + h


def write_csv(path: str, rows: list[dict], cols: list[str] | None = None) -> None:
    cols = cols or list(rows[0].keys())
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def figures(out: str, runs: list[dict], stats_rows: list[dict]) -> None:
    plt.rcParams.update({"font.size": 9, "figure.dpi": 150})
    colors = plt.rcParams["axes.prop_cycle"].by_key()["color"]
    # 1. confirmation progress
    fig, ax = plt.subplots(figsize=(6.4, 3.4))
    for i, r in enumerate(runs):
        p, n = r["plot"], r["row"]["run"]
        t0 = p["first"]
        for key, ls in (("created", ":"), ("confirmed", "-")):
            xs = [(t - t0).total_seconds() / 60 for t in p[key]]
            ax.step(xs, range(1, len(xs) + 1), where="post", color=colors[i % 10], ls=ls, lw=1.2,
                    label=f"run {n}" if key == "confirmed" else None)
    ax.plot([], [], color="grey", ls=":", label="accepted (dotted)")
    ax.plot([], [], color="grey", ls="-", label="confirmed (solid)")
    ax.set_xlabel("minutes since the first reference was accepted")
    ax.set_ylabel("transactions (cumulative)")
    ax.legend(ncol=2, fontsize=7, frameon=False)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "fig_confirmation_progress.pdf"), metadata=PDF_META)
    plt.close(fig)
    # 2. CPU per container over time, with run phases
    totals = Counter()
    for r in runs:
        for k, v in r["plot"]["peaks"].items():
            totals[k] = max(totals[k], v)
    top = [k for k, _ in totals.most_common(6)]
    fig, axes = plt.subplots(len(runs), 1, figsize=(7, 1.9 * len(runs)), sharex=False)
    axes = [axes] if len(runs) == 1 else list(axes)
    for ax, r in zip(axes, runs):
        p = r["plot"]
        ev = p["events"]
        t0 = ev["run_start"]
        x = lambda t: (t - t0).total_seconds() / 60  # noqa: E731
        ax.axvspan(x(ev["run_start"]), x(ev["load_end"]), color="#f3c969", alpha=0.45, lw=0)
        ax.axvspan(x(ev["load_end"]), x(ev["post_wait_end"]), color="#dddddd", alpha=0.35, lw=0)
        for j, name in enumerate(top):
            s = p["docker"].get(name, [])
            ax.plot([x(a[0]) for a in s], [a[1] for a in s], lw=0.6, color=colors[j % 10], label=name)
        ax.set_ylabel(f"run {r['row']['run']}\nCPU %")
        ax.set_xlim(-0.5, x(ev["post_wait_end"]) + 1)
    leg = axes[0].legend(ncol=3, fontsize=6, frameon=False, loc="upper right")
    for line in leg.get_lines():
        line.set_linewidth(1.6)
    axes[-1].set_xlabel("minutes since run_start (yellow: load, grey: wait for batch jobs)")
    fig.tight_layout()
    fig.savefig(os.path.join(out, "fig_container_cpu_over_time.pdf"), metadata=PDF_META)
    plt.close(fig)
    # 3. cross-run means with 95% CI
    keys = [m for m, _ in STAT_METRICS if m in ("time_to_last_confirmation_s", "k6_p95_ms", "host_cpu_peak", "host_cpu_peak_load_phase",
                                              "host_cpu_mean_load_phase", "latency_median_s")]
    labels = dict(STAT_METRICS)
    fig, axes = plt.subplots(2, 3, figsize=(7.5, 4.6))
    for ax, k in zip(axes.flat, keys):
        vals = [r["row"][k] for r in runs]
        m, sd, lo, hi = mean_ci(vals)
        ax.scatter(range(1, len(vals) + 1), vals, s=14, color="#555555", zorder=3)
        ax.axhline(m, color="#c0392b", lw=1)
        ax.axhspan(lo, hi, color="#c0392b", alpha=0.15, lw=0)
        ax.set_title(labels[k], fontsize=7.5)
        ax.set_xlabel("run")
        ax.set_xticks(range(1, len(vals) + 1))
    fig.suptitle("per-run values, mean and 95% CI (confirmation rate and Ratio3 were 1.000 in every run)", fontsize=8)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "fig_cross_run_means_ci.pdf"), metadata=PDF_META)
    plt.close(fig)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=".", help="performance-testing repo root")
    ap.add_argument("--outdir", default="reports/final-series")
    ap.add_argument("--stress-exp", default="stress-1800")
    ap.add_argument("--stress-config", default="sepolia-kong")
    ap.add_argument("--baseline-exp", default="baseline")
    ap.add_argument("--baseline-config", default="idle")
    a = ap.parse_args()
    results = os.path.join(a.root, "results")
    out = os.path.join(a.root, a.outdir) if not os.path.isabs(a.outdir) else a.outdir
    os.makedirs(out, exist_ok=True)

    runs, inventory = [], []
    for num, folder in sorted(find_runs(results, a.stress_exp, a.stress_config).items()):
        m = json.load(open(os.path.join(folder, "manifest.json")))
        if m.get("exit_code") != 0:
            print(f"warning: skipping {folder}: exit_code {m.get('exit_code')}", file=sys.stderr)
            continue
        r = analyse_load_run(num, folder)
        runs.append(r)
        inventory.append((a.stress_exp, a.stress_config, num, folder, m))
    base = find_runs(results, a.baseline_exp, a.baseline_config)
    if len(runs) < 2 or not base:
        print("error: need at least two load runs and one baseline run under results/", file=sys.stderr)
        return 2
    bnum, bfolder = sorted(base.items())[-1]
    bm = json.load(open(os.path.join(bfolder, "manifest.json")))
    inventory.insert(0, (a.baseline_exp, a.baseline_config, bnum, bfolder, bm))

    write_csv(os.path.join(out, "run_inventory.csv"), [
        {"experiment": e, "config": c, "run": n, "folder": os.path.relpath(f, a.root), "seed": m.get("seed"),
         "start_utc": m.get("start_utc"), "end_utc": m.get("end_utc"), "post_run_wait_s": m.get("post_run_wait_s"),
         "exit_code": m.get("exit_code"), "allow_dirty": m.get("allow_dirty"), "token_file_used": m.get("token_file_used"),
         "commit_performance_testing": m["commits"]["performance-testing"], "commit_fincube": m["commits"]["fincube"]}
        for e, c, n, f, m in inventory])
    rows = [r["row"] for r in runs]
    write_csv(os.path.join(out, "per_run_summary.csv"), rows)
    stats_rows = []
    for key, label in STAT_METRICS:
        m, sd, lo, hi = mean_ci([r[key] for r in rows])
        stats_rows.append({"metric": key, "description": label, "n_runs": len(rows), "mean": round(m, 6), "sd": round(sd, 6),
                           "ci95_low": round(lo, 6), "ci95_high": round(hi, 6)})
    write_csv(os.path.join(out, "cross_run_statistics.csv"), stats_rows)
    base_rows, base_dock = analyse_baseline(bfolder)
    write_csv(os.path.join(out, "baseline.csv"), base_rows)
    cont = container_rows("baseline", base_dock)
    for r in runs:
        cont += container_rows(f"run-{r['row']['run']}", r["dock"])
    write_csv(os.path.join(out, "container_cpu_memory.csv"), cont)
    log_rows = []
    for r in runs:
        for name, (lines, errs) in r["logs"].items():
            log_rows.append({"run": r["row"]["run"], "log": name, "lines": lines, "error_lines": errs})
    write_csv(os.path.join(out, "per_run_logs.csv"), log_rows)
    figures(out, runs, stats_rows)
    print(f"{len(runs)} load runs + baseline -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
