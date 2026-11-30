#!/usr/bin/env python3
"""Build the evidence explorer: one self-contained HTML file for the DORI / FinCube revision.

Usage (from the repository root):
    python3 analysis/build_explorer.py            # writes explorer/index.html

The explorer reads only files in this repository: the run folders under results/, the
reports under reports/, and the narrative content in analysis/explorer_content.py.
It embeds aggregated numbers, never raw logs or database dumps (dumps appear only as
SHA-256 fingerprints and sizes). It needs no network, fonts or libraries, so it opens
offline in any modern browser and can be rebuilt from the raw data at any time.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "analysis"))
import explorer_content as content  # noqa: E402

csv.field_size_limit(sys.maxsize)
OUT = ROOT / "explorer" / "index.html"
TEMPLATE = ROOT / "analysis" / "explorer_template.html"
HOST_BIN = 5      # seconds per point in host CPU series
DOCKER_BIN = 10   # seconds per point in container CPU series
PROGRESS_BIN = 10 # seconds per point in confirmation progress


def ts(s: str) -> dt.datetime:
    s = s.strip().replace("Z", "+00:00")
    if re.search(r"[+-]\d\d$", s):
        s += ":00"
    if " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    # Python 3.9 accepts only 3 or 6 fractional digits; Postgres drops trailing zeros (e.g. 5 digits).
    s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s, count=1)
    d = dt.datetime.fromisoformat(s)
    # Database columns without a zone are stored in UTC (checked against service log times).
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def read_csv(p: Path) -> list[dict]:
    if not p.exists():
        return []
    with p.open(newline="") as f:
        return list(csv.DictReader(f))


def num(x, nd=2):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return x
    return round(v, nd)


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def rel_command(cmd: list[str]) -> list[str]:
    """Strip machine-specific absolute paths from the recorded command."""
    out = []
    for a in cmd:
        a = re.sub(r"/[^\s=']*/performance-testing/", "", a)
        out.append(a)
    return out


# ---------------------------------------------------------------- run folders

def checksums(run: Path) -> dict:
    listed, ok, bad, missing, files = 0, 0, 0, 0, []
    sums = run / "SHA256SUMS"
    if not sums.exists():
        return {"present": False}
    for line in sums.read_text().splitlines():
        if not line.strip():
            continue
        digest, path = line.split(None, 1)
        path = path.strip().lstrip("./")
        listed += 1
        f = run / path
        if not f.exists():
            missing += 1
            files.append({"path": path, "sha": digest, "size": None, "status": "missing"})
            continue
        actual = sha256(f)
        status = "ok" if actual == digest else "mismatch"
        ok += status == "ok"
        bad += status == "mismatch"
        files.append({"path": path, "sha": digest, "size": f.stat().st_size, "status": status})
    sums_sha = sha256(sums)
    return {"present": True, "listed": listed, "ok": ok, "mismatch": bad, "missing": missing,
            "files": files, "sums_sha": sums_sha}


def host_series(run: Path, t0: dt.datetime) -> dict:
    rows = read_csv(run / "telemetry" / "host.csv")
    if not rows:
        return {}
    bins = defaultdict(list)
    ac = []
    for r in rows:
        try:
            t = (ts(r["ts_utc"]) - t0).total_seconds()
        except Exception:
            continue
        cores = [float(r[k]) for k in r if re.fullmatch(r"cpu\d+_pct", k)]
        bins[int(t // HOST_BIN)].append((float(r["cpu_pct"]), max(cores) if cores else 0.0,
                                          float(r["mem_pct"]), float(r.get("swap_used") or 0)))
        ac.append(r.get("on_ac_power", ""))
    pts = []
    for b in sorted(bins):
        v = bins[b]
        pts.append([b * HOST_BIN, round(statistics.mean(x[0] for x in v), 1),
                    round(max(x[1] for x in v), 1), round(statistics.mean(x[2] for x in v), 1)])
    return {"bin_s": HOST_BIN, "points": pts, "samples": len(rows),
            "on_ac_power": sum(1 for a in ac if a == "1"),
            "swap_max": max((float(r.get("swap_used") or 0) for r in rows), default=0),
            "cpu_peak": round(max(float(r["cpu_pct"]) for r in rows), 1),
            "cpu_mean": round(statistics.mean(float(r["cpu_pct"]) for r in rows), 1),
            "mem_peak_pct": round(max(float(r["mem_pct"]) for r in rows), 1)}


def docker_series(run: Path, t0: dt.datetime) -> dict:
    p = run / "telemetry" / "docker_stats.jsonl"
    if not p.exists():
        return {}
    per = defaultdict(lambda: defaultdict(list))
    allv = defaultdict(list)
    mem = defaultdict(list)
    for line in p.open():
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        name = d.get("Name")
        cpu = float(str(d.get("CPUPerc", "0")).rstrip("%") or 0)
        t = (ts(d["ts_utc"]) - t0).total_seconds()
        per[name][int(t // DOCKER_BIN)].append(cpu)
        allv[name].append(cpu)
        m = re.match(r"([\d.]+)\s*([KMG]i?B)", str(d.get("MemUsage", "")))
        if m:
            f = {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024, "KB": 1 / 1000, "MB": 1, "GB": 1000}.get(m.group(2), 1)
            mem[name].append(float(m.group(1)) * f)
    summary = sorted(({"name": n, "cpu_mean": round(statistics.mean(v), 2), "cpu_max": round(max(v), 1),
                       "mem_max_mib": round(max(mem[n]), 0) if mem[n] else None, "samples": len(v)}
                      for n, v in allv.items()), key=lambda r: -r["cpu_mean"])
    top = [r["name"] for r in summary[:6]]
    series = {n: [[b * DOCKER_BIN, round(statistics.mean(v), 1)] for b, v in sorted(per[n].items())] for n in top}
    return {"bin_s": DOCKER_BIN, "summary": summary, "top": top, "series": series}


def thermal(run: Path) -> dict:
    p = run / "telemetry" / "thermal.log"
    if not p.exists():
        return {}
    samples, warnings = 0, []
    for line in p.read_text().splitlines():
        if line.startswith("##"):
            samples += 1
        elif line.strip() and "has been recorded" not in line:
            warnings.append(line.strip())
    return {"samples": samples, "warning_lines": len(warnings), "examples": warnings[:5]}


def redaction(run: Path) -> dict:
    p = run / "logs" / "redaction_report.txt"
    if not p.exists():
        return {}
    text = p.read_text()
    lines = {}
    for m in re.finditer(r"^(\S+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s*$", text, re.M):
        lines[m.group(1)] = {"lines": int(m.group(2)), "replacements": sum(int(m.group(i)) for i in range(3, 9))}
    checks = re.findall(r"^(PASS|FAIL) (\S+)$", text, re.M)
    overall = re.search(r"secret check.*?:\s*(PASS|FAIL)", text)
    return {"containers": lines, "checks_pass": sum(1 for c in checks if c[0] == "PASS"),
            "checks_fail": sum(1 for c in checks if c[0] == "FAIL"),
            "overall": overall.group(1) if overall else None}


def forensic(run: Path, sums: dict) -> dict:
    fdir = run / "db" / "forensic"
    if not fdir.exists():
        return {}
    counts = defaultdict(dict)
    for f in sorted(fdir.glob("*.rowcounts.csv")):
        label, tag = f.name.replace(".rowcounts.csv", "").split("_", 1)
        for r in read_csv(f):
            counts[label].setdefault(r["table_name"], {})[tag] = int(r["row_count"])
    changed = []
    for label, tables in counts.items():
        for t, v in tables.items():
            if len(set(v.values())) > 1:
                changed.append({"db": label, "table": t, **v})
    dumps = [f for f in sums.get("files", []) if f["path"].endswith(".dump")]
    versions = (fdir / "versions.txt").read_text().splitlines() if (fdir / "versions.txt").exists() else []
    server = sorted({re.sub(r".*label=(\S+).*server_version=(.*)", r"\1: PostgreSQL \2", v) for v in versions})
    return {"changed": changed, "dumps": dumps, "servers": server}


def progress(run: Path, t0: dt.datetime, t1: dt.datetime) -> dict:
    audit = read_csv(run / "db" / "audit__transactions.csv")
    dao = read_csv(run / "db" / "dao__Proposal.csv")
    ums = read_csv(run / "db" / "ums__onchain_verifications.csv")
    if not audit:
        return {}
    # Count only rows created during this run; runs without a reset (the idle baseline) still hold
    # rows from earlier runs, which must not be reported as this run's activity.
    window = (t0 - dt.timedelta(seconds=5), t1)
    accepted = {r["trx_hash"].lower(): ts(r["created_at"]) for r in audit
                if r.get("created_at") and window[0] <= ts(r["created_at"]) <= window[1]}
    if not accepted:
        return {"preexisting_rows": len(audit)}
    confirmed = {}
    for r in dao:
        h = (r.get("transaction_hash") or "").lower()
        if h in accepted and r.get("proposal_onchain_id") not in (None, "") and r.get("updated_at"):
            confirmed[h] = ts(r["updated_at"])
    ums_ok = sum(1 for r in ums if (r.get("trx_hash") or "").lower() in accepted and r.get("onchain_id") not in (None, ""))
    lat = sorted((confirmed[h] - accepted[h]).total_seconds() for h in confirmed if h in accepted)

    def cum(times):
        rel = sorted((t - t0).total_seconds() for t in times)
        if not rel:
            return []
        end = int(rel[-1] // PROGRESS_BIN) + 1
        out, i = [], 0
        for b in range(end + 1):
            while i < len(rel) and rel[i] < b * PROGRESS_BIN:
                i += 1
            out.append([b * PROGRESS_BIN, i])
        return out

    def q(p):
        if not lat:
            return None
        k = (len(lat) - 1) * p
        lo, hi = int(k), min(int(k) + 1, len(lat) - 1)
        return round(lat[lo] + (lat[hi] - lat[lo]) * (k - lo), 1)

    return {"accepted_n": len(accepted), "confirmed_n": len(confirmed),
            "audit_confirmed": sum(1 for r in audit if r.get("trx_status") == "1"),
            "dao_rows": len(dao), "ums_rows": len(ums), "ums_with_onchain_id": ums_ok,
            "preexisting_rows": len(audit) - len(accepted),
            "accepted": cum(accepted.values()), "confirmed": cum(confirmed.values()),
            "latency_median_s": q(0.5), "latency_p95_s": q(0.95),
            "first_accept_s": round(min((t - t0).total_seconds() for t in accepted.values()), 1),
            "last_confirm_s": round(max((t - t0).total_seconds() for t in confirmed.values()), 1) if confirmed else None}


def k6(run: Path) -> dict:
    p = run / "k6_summary.json"
    if not p.exists():
        return {}
    m = json.loads(p.read_text())["metrics"]
    d = m.get("http_req_duration", {})
    return {"requests": m.get("http_reqs", {}).get("count"),
            "rate": num(m.get("http_reqs", {}).get("rate"), 1),
            "failed": m.get("http_req_failed", {}).get("passes"),
            "checks_pass": m.get("checks", {}).get("passes"), "checks_fail": m.get("checks", {}).get("fails"),
            "vus_max": m.get("vus_max", {}).get("value"), "iterations": m.get("iterations", {}).get("count"),
            "dur_med": num(d.get("med"), 1), "dur_avg": num(d.get("avg"), 1), "dur_p90": num(d.get("p(90)"), 1),
            "dur_p95": num(d.get("p(95)"), 1), "dur_max": num(d.get("max"), 1),
            "dashboard": (run / "k6_dashboard.html").exists()}


def machine(run: Path) -> dict:
    p = run / "machine" / "machine_info.txt"
    if not p.exists():
        return {}
    t = p.read_text()

    def g(pat):
        m = re.search(pat, t, re.M)
        return m.group(1).strip() if m else None

    containers = []
    sec = re.search(r"===== running containers.*?=====\n(.*?)\n=====", t, re.S)
    if sec:
        for line in sec.group(1).splitlines():
            parts = [x.strip() for x in line.split("|")]
            if len(parts) >= 4:
                containers.append({"name": parts[0], "image": parts[1], "platform": parts[3]})
    mem = g(r"^hw\.memsize: (\d+)")
    return {"model": g(r"Model Name: (.*)"), "chip": g(r"Chip: (.*)"), "cores": g(r"Total Number of Cores: (.*)"),
            "memory": g(r"^\s*Memory: (.*)"), "macos": g(r"ProductVersion:\s*(.*)"),
            "memsize_gb": round(int(mem) / 2**30) if mem else None,
            "docker": g(r"client=(\S+)"), "docker_vm": g(r"(NCPU=\S+ MemTotal=\S+)"),
            "power": g(r"Now drawing from '(.*?)'"), "low_power": g(r"lowpowermode\s+(\d)"),
            "containers": containers}


def collect_runs() -> list[dict]:
    runs = []
    for mf in sorted((ROOT / "results").glob("*/*/run-*/manifest.json")):
        run = mf.parent
        if mf.parent.parent.parent.name.startswith("ed2"):
            continue  # ED-2 runs have their own section (collect_ed2): no per-run telemetry is embedded
        man = json.loads(mf.read_text())
        t0 = ts(man["start_utc"])
        events = read_csv(run / "events.csv")
        ev = [{"t": round((ts(e["ts_utc"]) - t0).total_seconds(), 1), "event": e["event"], "detail": e.get("detail", "")}
              for e in events]
        sums = checksums(run)
        rec = {
            "id": f'{man["experiment"]}/{man["config"]}/{man["run"]}',
            "experiment": man["experiment"], "config": man["config"], "run": man["run"], "seed": man.get("seed"),
            "folder": str(run.relative_to(ROOT)), "start_utc": man["start_utc"], "end_utc": man["end_utc"],
            "duration_s": round((ts(man["end_utc"]) - t0).total_seconds()),
            "post_run_wait_s": man.get("post_run_wait_s"), "exit_code": man.get("exit_code"),
            "allow_dirty": man.get("allow_dirty"), "token_file_used": man.get("token_file_used"),
            "commits": man.get("commits", {}), "command": rel_command(man.get("command", [])),
            "env": man.get("env", {}), "events": ev,
            "k6": k6(run), "host": host_series(run, t0), "docker": docker_series(run, t0),
            "thermal": thermal(run), "redaction": redaction(run), "progress": progress(run, t0, ts(man["end_utc"])),
            "checksums": {k: v for k, v in sums.items() if k != "files"},
            "files": sums.get("files", []), "forensic": forensic(run, sums), "machine": machine(run),
        }
        runs.append(rec)
        print(f"  {rec['id']:<32} files {sums.get('ok', 0)}/{sums.get('listed', 0)} verified", file=sys.stderr)
    return runs


def collect_reports() -> dict:
    out = {}
    for sub in ("final-series", "revision"):
        d = ROOT / "reports" / sub
        out[sub] = {p.stem: read_csv(p) for p in sorted(d.glob("*.csv"))}
        out[sub + "_figures"] = [str(p.relative_to(ROOT)) for p in sorted(d.glob("*.pdf"))]
    return out


# ---------------------------------------------------------------- ED-2

ED2_RESULTS = ROOT / "results" / "ed2"
ED2_REPORTS = ROOT / "reports" / "ed2"
ED2_RUN_FIELDS = ("config", "test", "run", "seed", "settle_status", "rec_gap_median", "rec_gap_n", "gap_logs",
                  "gap_first_backfill_obs_s_median", "gap_admission_s_median", "false_admissions",
                  "digest_conflicts", "corrupted_logs", "quorum_shortfall_canonical", "unannounced_loss")


def _median(v):
    return statistics.median(v) if v else None


def ed2_recompute(run: Path, man: dict) -> dict:
    """Recompute two headline numbers from the run folder with code that does not import ed2_analysis.

    Test 1: median recovery time of the gap events = admitted_at minus the instant the replay head passed the
    event's block, for every replayed log whose block lies in the gap window (replay_events.csv joined to the
    admissions through dori_events on block and log index).
    Test 2: false admissions = admissions whose digest differs from the digest the getlogs source reported for
    the same EventKey (getlogs serves the true log; ed2_analysis checks this independently with Keccak)."""
    out = {}
    events = {r["event_key"]: (int(r["block_number"]), int(r["log_index"])) for r in read_csv(run / "db" / "audit__dori_events.csv")}
    adm = {r["event_key"]: r for r in read_csv(run / "db" / "audit__dori_admissions.csv")}
    p = man["params"]
    if p.get("fault") == "gap":
        lo, hi = int(p["gap_from"]), int(p["gap_to"])
        by_pos = {pos: k for k, pos in events.items()}
        rec = []
        for r in read_csv(run / "replay_events.csv"):
            b, i = int(r["blockNumber"]), int(r["logIndex"])
            if lo <= b <= hi:
                a = adm.get(by_pos.get((b, i)))
                if a:
                    rec.append(ts(a["admitted_at"]).timestamp() - float(r["head_passed_unix"]))
        out.update(kind="rec_gap_median", value=_median(rec), n=len(rec))
    else:
        truth = {}
        for r in read_csv(run / "db" / "audit__dori_observations.csv"):
            if r["source"] == "getlogs" and r["removed"] != "t":
                truth[r["event_key"]] = r["digest"]
        out.update(kind="false_admissions", value=sum(1 for k, a in adm.items() if truth.get(k) not in (None, a["digest"])),
                   n=len(adm))
    return out


def collect_ed2() -> dict:
    runs_csv = {(r["config"], int(r["run"])): r for r in read_csv(ED2_REPORTS / "ed2_runs.csv")}
    rows, checks = [], []
    for mf in sorted(ED2_RESULTS.glob("*/run-*/manifest.json")):
        run = mf.parent
        man = json.loads(mf.read_text())
        sums = checksums(run)
        bad = [f for f in sums.get("files", []) if f["status"] != "ok"]
        rep = runs_csv[(man["config"], int(man["run"]))]
        rc = ed2_recompute(run, man)
        reported = float(rep["rec_gap_median" if rc["kind"] == "rec_gap_median" else "false_admissions"])
        rc.update(config=man["config"], run=man["run"], reported=reported,
                  diff=abs(rc["value"] - reported) if rc["value"] is not None else None)
        checks.append(rc)
        if rc["diff"] is None or rc["diff"] > 1e-3:
            print(f"  WARNING recompute differs: {man['config']} run {man['run']}: {rc}", file=sys.stderr)
        rows.append({"config": man["config"], "run": man["run"], "seed": man.get("seed"), "exit_code": man.get("exit_code"),
                     "settle": rep["settle_status"], "folder": str(run.relative_to(ROOT)),
                     "allow_dirty": man.get("allow_dirty"), "commits": {k: v[:8] for k, v in man.get("commits", {}).items()},
                     "listed": sums.get("listed"), "ok": sums.get("ok"),
                     "bad": [{"path": f["path"], "status": f["status"]} for f in bad]})
    return {"runs": rows, "recompute": checks,
            "runs_csv": [{k: r.get(k) for k in ED2_RUN_FIELDS} for r in read_csv(ED2_REPORTS / "ed2_runs.csv")],
            "summary": read_csv(ED2_REPORTS / "ed2_config_summary.csv"),
            "paired": read_csv(ED2_REPORTS / "ed2_paired_differences.csv"),
            "figures": [str(p.relative_to(ROOT)) for p in sorted(ED2_REPORTS.glob("*.pdf"))]}


def git_info() -> dict:
    import subprocess
    try:
        head = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
        tags = subprocess.check_output(["git", "-C", str(ROOT), "tag", "--points-at", "HEAD"], text=True).split()
        log = subprocess.check_output(["git", "-C", str(ROOT), "log", "--format=%h|%ad|%s", "--date=short", "-40"],
                                      text=True).splitlines()
    except Exception:
        return {}
    return {"head": head, "tags": tags, "log": [dict(zip(("hash", "date", "subject"), l.split("|", 2))) for l in log]}


def main() -> None:
    print("collecting run folders", file=sys.stderr)
    data = {
        "built_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "repo": git_info(),
        "runs": collect_runs(),
        "reports": collect_reports(),
        "ed2": collect_ed2(),
        "content": content.CONTENT,
    }
    blob = json.dumps(data, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
    html = TEMPLATE.read_text().replace("/*__DATA__*/null", blob)
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(html)
    print(f"wrote {OUT.relative_to(ROOT)} ({OUT.stat().st_size / 1024:.0f} KB)", file=sys.stderr)


if __name__ == "__main__":
    main()
