#!/usr/bin/env python3
"""Revision analysis of the archived Sepolia stress-test data (DORI paper, R1).

Reads data/tx_<N>.csv (Audit-Trail exports) and sync-<N>.csv (k6 raw output)
and writes CSV tables and PDF figures to --outdir.

What it adds over analysis/compare_success_rates.py
  1. Reproduces the published rates and the published mean "sync duration".
  2. Reports per-transaction rates with Wilson 95% intervals and per-service
     trace presence (which consumer leg is missing).
  3. Splits the published sync duration (updated_at - created_at) into
       pickup   = first downstream span end - created_at
       fanout   = last downstream span end  - first downstream span end
       tracelag = updated_at - last downstream span end
     updated_at is rewritten by the trace-collection job, so `tracelag` is an
     artifact of that job rather than part of the synchronization path.
  4. Shows that pickup times align with the status-check cron tick.

Limits (state these in the paper):
  * One run per workload: intervals are within-run sampling intervals,
    not run-to-run variance.
  * Downstream times come from span end times in Tempo; spans that were never
    collected have no time, so latency covers trace-complete transactions only.
  * All services ran on one host, so they share one clock.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

SERVICES = ["proposal-update", "dao-service", "user-management"]
WORKLOADS = [1200, 1400, 1600, 1800]
# Published values (manuscript Table 3), used as a reproduction check.
PUBLISHED = {
    1200: {"any": 100.0, "complete": 100.0, "mean_sync_s": 631},
    1400: {"any": 99.9, "complete": 99.9, "mean_sync_s": 826},
    1600: {"any": 100.0, "complete": 100.0, "mean_sync_s": 821},
    1800: {"any": 97.1, "complete": 94.1, "mean_sync_s": 909},
}


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (math.nan, math.nan)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (100 * (c - h), 100 * (c + h))


def parse_trace(cell) -> dict[str, pd.Timestamp]:
    if not isinstance(cell, str) or cell.strip() in ("", "NULL", "null"):
        return {}
    out = {}
    for e in json.loads(cell):
        if e.get("status") == "completed" and e.get("service") in SERVICES:
            out[e["service"]] = pd.Timestamp(e["timestamp"]).tz_convert(None)
    return out


def load(datadir: Path, n: int) -> pd.DataFrame:
    df = pd.read_csv(datadir / f"tx_{n}.csv")
    df["created_at"] = pd.to_datetime(df["created_at"])
    df["updated_at"] = pd.to_datetime(df["updated_at"])
    traces = df["transaction_confirmation_trace"].map(parse_trace)
    for s in SERVICES:
        df[f"t_{s}"] = traces.map(lambda d, s=s: d.get(s, pd.NaT))
    tcols = [f"t_{s}" for s in SERVICES]
    df["n_services"] = df[tcols].notna().sum(axis=1)
    df["t_first"] = df[tcols].min(axis=1)
    df["t_last"] = df[tcols].max(axis=1)
    df["confirmed"] = df["confirmation_source"].ne("pending_source") & df["trx_status"].eq(1)
    df["sync_s"] = (df["updated_at"] - df["created_at"]).dt.total_seconds()
    df["pickup_s"] = (df["t_first"] - df["created_at"]).dt.total_seconds()
    df["fanout_s"] = (df["t_last"] - df["t_first"]).dt.total_seconds()
    df["tracelag_s"] = (df["updated_at"] - df["t_last"]).dt.total_seconds()
    df["workload"] = n
    return df


def describe(x: pd.Series) -> dict:
    x = x.dropna()
    return {
        "n": len(x),
        "mean": x.mean(),
        "sd": x.std(),
        "median": x.median(),
        "p95": x.quantile(0.95),
        "max": x.max(),
    }


def k6_summary(root: Path, n: int) -> list[dict]:
    f = root / f"sync-{n}.csv"
    if not f.exists():
        return []
    cols = ["metric_name", "metric_value", "url", "status"]
    k = pd.read_csv(f, usecols=lambda c: c in cols, low_memory=False)
    rows = []
    d = k[k["metric_name"] == "http_req_duration"]
    for url, g in d.groupby("url"):
        endpoint = "dao-service" if "dao-service" in url else "user-management" if "user-management" in url else url
        v = g["metric_value"].astype(float)
        rows.append({"workload": n, "endpoint": endpoint, "requests": len(v),
                     "mean_ms": v.mean(), "median_ms": v.median(), "p95_ms": v.quantile(0.95), "max_ms": v.max()})
    failed = k[k["metric_name"] == "http_req_failed"]
    if len(failed):
        rows.append({"workload": n, "endpoint": "ALL (http_req_failed rate %)", "requests": len(failed),
                     "mean_ms": 100 * failed["metric_value"].astype(float).mean()})
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".", help="performance-testing repo root")
    ap.add_argument("--outdir", default="reports/revision")
    a = ap.parse_args()
    root = Path(a.root)
    out = Path(a.outdir)
    out.mkdir(parents=True, exist_ok=True)

    frames = {n: load(root / "data", n) for n in WORKLOADS}
    alldf = pd.concat(frames.values(), ignore_index=True)

    # 1. Per-transaction rates and reproduction check
    rates, presence, latency = [], [], []
    for n, df in frames.items():
        N = len(df)
        for name, mask in [("confirmed_on_chain", df["confirmed"]),
                           ("any_trace", df["n_services"] >= 1),
                           ("complete_three_service_trace", df["n_services"] == 3)]:
            k = int(mask.sum())
            lo, hi = wilson(k, N)
            pub = {"any_trace": PUBLISHED[n]["any"], "complete_three_service_trace": PUBLISHED[n]["complete"]}.get(name)
            rates.append({"workload": n, "metric": name, "count": k, "n": N, "rate_pct": 100 * k / N,
                          "wilson95_lo": lo, "wilson95_hi": hi, "published_pct": pub,
                          "matches_published": None if pub is None else round(100 * k / N, 1) == pub})
        for s in SERVICES:
            k = int(df[f"t_{s}"].notna().sum())
            presence.append({"workload": n, "service": s, "spans_present": k, "n": N, "rate_pct": 100 * k / N})

        # 2. Latency decomposition (trace-complete transactions only)
        full = df[df["n_services"] == 3]
        for comp in ["sync_s", "pickup_s", "fanout_s", "tracelag_s"]:
            row = {"workload": n, "component": comp, **describe(full[comp])}
            if comp == "sync_s":
                row["published_mean"] = PUBLISHED[n]["mean_sync_s"]
                # The published figure averages rows that have any trace.
                row["any_trace_rows_mean"] = df.loc[df["n_services"] >= 1, "sync_s"].mean()
            latency.append(row)
        share = full["tracelag_s"].sum() / full["sync_s"].sum()
        latency.append({"workload": n, "component": "tracelag_share_of_sync", "mean": 100 * share})

    pd.DataFrame(rates).to_csv(out / "rates_per_transaction.csv", index=False)
    pd.DataFrame(presence).to_csv(out / "trace_presence_by_service.csv", index=False)
    pd.DataFrame(latency).to_csv(out / "latency_decomposition.csv", index=False)

    # 3. Cron alignment: second-of-minute of first downstream span
    sec = alldf["t_first"].dropna().dt.second
    hist = sec.value_counts().sort_index().reindex(range(60), fill_value=0)
    hist.rename("count").rename_axis("second_of_minute").to_csv(out / "pickup_second_of_minute.csv")

    # 4. Missing traces in the 1800 run, by position in the run
    d18 = frames[1800].sort_values("created_at").reset_index(drop=True)
    d18["decile"] = pd.qcut(d18.index, 10, labels=False) + 1
    miss = d18.groupby("decile").agg(n=("n_services", "size"),
                                     no_trace=("n_services", lambda s: int((s == 0).sum())),
                                     partial_trace=("n_services", lambda s: int(((s > 0) & (s < 3)).sum())))
    miss.to_csv(out / "missing_trace_by_run_decile_1800.csv")
    t0 = d18["created_at"].min()
    timing = []
    for label, m in [("no_trace", d18["n_services"] == 0),
                     ("partial_trace", d18["n_services"].between(1, 2)),
                     ("complete_trace", d18["n_services"] == 3)]:
        g = d18[m]
        timing.append({"group": label, "n": len(g),
                       "accepted_from_min": (g["created_at"].min() - t0).total_seconds() / 60,
                       "accepted_to_min": (g["created_at"].max() - t0).total_seconds() / 60,
                       "status_updated_from_min": (g["updated_at"].min() - t0).total_seconds() / 60,
                       "status_updated_to_min": (g["updated_at"].max() - t0).total_seconds() / 60})
    pd.DataFrame(timing).to_csv(out / "trace_gap_timing_1800.csv", index=False)

    # 5. k6 client-side timings
    k6rows = [r for n in WORKLOADS for r in k6_summary(root, n)]
    if k6rows:
        pd.DataFrame(k6rows).to_csv(out / "k6_http_summary.csv", index=False)

    # ---- Figures (PDF, vector) ----
    plt.rcParams.update({"font.size": 9, "figure.dpi": 150})

    fig, ax = plt.subplots(figsize=(6, 3.2))
    comps = ["pickup_s", "fanout_s", "tracelag_s"]
    labels = ["Reference to first consumer span", "Consumer fan-out", "Trace-collection lag (artifact)"]
    bottom = np.zeros(len(WORKLOADS))
    for c, lab in zip(comps, labels):
        vals = np.array([frames[n][frames[n]["n_services"] == 3][c].mean() for n in WORKLOADS])
        ax.bar([str(n) for n in WORKLOADS], vals / 60, bottom=bottom / 60, label=lab)
        bottom += vals
    ax.set_xlabel("Workload (transactions)")
    ax.set_ylabel("Mean time (min)")
    ax.legend(frameon=False, fontsize=8)
    ax.set_title("Decomposition of the published sync duration")
    fig.tight_layout()
    fig.savefig(out / "fig_latency_decomposition.pdf")
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(6, 2.6))
    ax.bar(hist.index, hist.values, width=0.9)
    ax.set_xlabel("Second of minute of first consumer span (UTC)")
    ax.set_ylabel("Transactions")
    ax.set_title("Pickup aligns with the per-minute status job (cron at :30)")
    fig.tight_layout()
    fig.savefig(out / "fig_pickup_second_of_minute.pdf")
    plt.close(fig)

    fig, axes = plt.subplots(1, 4, figsize=(9, 2.6), sharey=True)
    for ax, n in zip(axes, WORKLOADS):
        df = frames[n].sort_values("created_at")
        t0 = df["created_at"].min()
        ax.plot((df["created_at"] - t0).dt.total_seconds() / 60, np.arange(1, len(df) + 1), label="Reference accepted")
        t = df["t_last"].dropna().sort_values()
        ax.plot((t - t0).dt.total_seconds() / 60, np.arange(1, len(t) + 1), label="Last consumer span")
        ax.set_title(f"{n} tx")
        ax.set_xlabel("Minutes from start")
    axes[0].set_ylabel("Cumulative transactions")
    axes[0].legend(frameon=False, fontsize=7)
    fig.tight_layout()
    fig.savefig(out / "fig_cumulative_progress.pdf")
    plt.close(fig)

    print((out / "rates_per_transaction.csv").read_text())
    print(pd.read_csv(out / "latency_decomposition.csv").round(1).to_string(index=False))


if __name__ == "__main__":
    main()
