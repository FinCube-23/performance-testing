#!/usr/bin/env python3
"""Sample host CPU, memory, swap, disk and network to CSV until stopped.

Usage: host_sampler.py <out.csv> [interval_seconds]
Works on macOS (Apple Silicon: per-core columns cover P- and E-cores) and Linux.
On macOS this is the host, not the Docker VM: pair it with docker_stats.jsonl.
"""
import csv
import datetime as dt
import signal
import sys
import time

import psutil

out = sys.argv[1]
interval = float(sys.argv[2]) if len(sys.argv) > 2 else 1.0
running = True


def stop(*_):
    global running
    running = False


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)

ncpu = psutil.cpu_count(logical=True)
fields = (["ts_utc", "cpu_pct"] + [f"cpu{i}_pct" for i in range(ncpu)] +
          ["load1", "load5", "load15", "mem_total", "mem_used", "mem_available", "mem_pct",
           "swap_used", "swap_pct", "disk_read_bps", "disk_write_bps",
           "net_sent_bps", "net_recv_bps", "procs", "on_ac_power"])

psutil.cpu_percent(percpu=True)  # prime the counters
d0, n0, t0 = psutil.disk_io_counters(), psutil.net_io_counters(), time.monotonic()
with open(out, "w", newline="") as f:
    w = csv.writer(f, lineterminator="\n")
    w.writerow(fields)
    while running:
        time.sleep(interval)
        per = psutil.cpu_percent(percpu=True)
        d1, n1, t1 = psutil.disk_io_counters(), psutil.net_io_counters(), time.monotonic()
        el = max(t1 - t0, 1e-6)
        vm, sw = psutil.virtual_memory(), psutil.swap_memory()
        try:
            bat = psutil.sensors_battery()
            ac = "" if bat is None else int(bool(bat.power_plugged))
        except Exception:
            ac = ""
        la = psutil.getloadavg()
        w.writerow([dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"),
                    round(sum(per) / len(per), 2), *per,
                    *[round(x, 2) for x in la],
                    vm.total, vm.used, vm.available, vm.percent, sw.used, sw.percent,
                    round((d1.read_bytes - d0.read_bytes) / el) if d1 and d0 else "",
                    round((d1.write_bytes - d0.write_bytes) / el) if d1 and d0 else "",
                    round((n1.bytes_sent - n0.bytes_sent) / el),
                    round((n1.bytes_recv - n0.bytes_recv) / el),
                    len(psutil.pids()), ac])
        f.flush()
        d0, n0, t0 = d1, n1, t1
