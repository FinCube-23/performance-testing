#!/usr/bin/env python3
"""Gap windows for ED-2 Test 1, computed from the ground truth. Standard library only (Python 3.9).

Test 1 drops the WebSocket notifications for a block window and closes the socket once. There is one window per
run, ten runs, and both configurations of the test use the same ten windows. A window must

  * contain 100 to 200 ground-truth logs (every log whose block lies in FROM..TO, bounds included),
  * lie entirely inside the dense part of the range, and
  * not overlap another window (at least MIN_SEPARATION blocks apart).

Dense part. The logs are not spread evenly: they come in bursts. The range is cut into 100-block bins
(8982300..8982399, 8982400..., ...); a bin is dense when it holds at least DENSE_MIN_LOGS logs, and the dense part is
the union of the dense bins. A window must lie inside one run of adjacent dense bins, so it never spans a stretch
of empty blocks.

Selection (deterministic). Window i (i = 1..10) is drawn with random.Random(seed_i), seed_i = SEEDS[i-1]:
  1. pick a target count n uniformly from 100..200 and a start log uniformly among the logs that are the first log
     of their block and lie in the dense part;
  2. FROM = the block of the start log, TO = the block of the log n-1 positions later (all logs of both blocks are
     inside the window, so the real count can differ from n);
  3. accept when the real count is 100..200, the window is inside one dense run, and it keeps MIN_SEPARATION blocks
     from the windows accepted before; otherwise draw again from the same generator.
The result depends only on the ground-truth file and the seeds.

Usage
  make_windows.py print            print the windows as the matrix.yaml `windows:` block
  make_windows.py check [MATRIX]   recompute the windows and compare them with the ones in matrix.yaml;
                                   exit 1 on any difference (default MATRIX: experiments/ed2/matrix.yaml)
  make_windows.py summary          the dense runs and the window statistics, for the record
"""
import argparse
import bisect
import hashlib
import json
import os
import random
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GROUND_TRUTH = os.path.join(ROOT, "ground-truth", "sepolia_0x5202_8982308_9010600.jsonl")
DEFAULT_MATRIX = os.path.join(ROOT, "experiments", "ed2", "matrix.yaml")

SEEDS = list(range(1001, 1011))
BIN = 100
DENSE_MIN_LOGS = 100
MIN_LOGS, MAX_LOGS = 100, 200
MIN_SEPARATION = 5
MAX_DRAWS = 100000


def load_blocks(path=GROUND_TRUTH):
    """Block numbers of all logs, sorted (one entry per log)."""
    with open(path, "rb") as fh:
        raw = fh.read()
    blocks = [json.loads(line)["blockNumber"] for line in raw.decode("utf-8").splitlines() if line.strip()]
    blocks.sort()
    return blocks, hashlib.sha256(raw).hexdigest()


def dense_runs(blocks):
    """Runs (first_block, last_block) of adjacent dense 100-block bins."""
    counts = {}
    for b in blocks:
        counts[b // BIN] = counts.get(b // BIN, 0) + 1
    dense = sorted(k for k, n in counts.items() if n >= DENSE_MIN_LOGS)
    runs = []
    for k in dense:
        if runs and runs[-1][1] == k - 1:
            runs[-1][1] = k
        else:
            runs.append([k, k])
    return [(a * BIN, (z + 1) * BIN - 1) for a, z in runs]


def count_logs(blocks, lo, hi):
    return bisect.bisect_right(blocks, hi) - bisect.bisect_left(blocks, lo)


def compute_windows(blocks, seeds=SEEDS):
    runs = dense_runs(blocks)

    def in_dense(lo, hi):
        return any(a <= lo and hi <= z for a, z in runs)

    # indexes of logs that are the first of their block and lie in the dense part
    starts = [i for i, b in enumerate(blocks)
              if (i == 0 or blocks[i - 1] != b) and in_dense(b, b)]
    if not starts:
        raise SystemExit("no dense part in the ground truth")
    windows = []
    for run, seed in enumerate(seeds, 1):
        rng = random.Random(seed)
        for _ in range(MAX_DRAWS):
            n = rng.randint(MIN_LOGS, MAX_LOGS)
            i = rng.choice(starts)
            if i + n - 1 >= len(blocks):
                continue
            lo, hi = blocks[i], blocks[i + n - 1]
            cnt = count_logs(blocks, lo, hi)
            if not (MIN_LOGS <= cnt <= MAX_LOGS) or not in_dense(lo, hi):
                continue
            if any(lo <= w["to"] + MIN_SEPARATION and w["from"] - MIN_SEPARATION <= hi for w in windows):
                continue
            windows.append({"run": run, "seed": seed, "from": lo, "to": hi, "logs": cnt})
            break
        else:
            raise SystemExit("no window found for seed %d after %d draws" % (seed, MAX_DRAWS))
    return windows


def render(windows):
    lines = ["windows:"]
    for w in windows:
        lines.append("  - {run: %d, seed: %d, from: %d, to: %d, logs: %d}"
                     % (w["run"], w["seed"], w["from"], w["to"], w["logs"]))
    return "\n".join(lines) + "\n"


WINDOW_RE = re.compile(
    r"^\s*-\s*\{run:\s*(\d+),\s*seed:\s*(\d+),\s*from:\s*(\d+),\s*to:\s*(\d+),\s*logs:\s*(\d+)\}\s*$")


def read_matrix_windows(path):
    """The windows of a matrix.yaml, read with a regular expression (no YAML library needed)."""
    out, inside = [], False
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if re.match(r"^windows:\s*$", line):
                inside = True
                continue
            if inside:
                m = WINDOW_RE.match(line)
                if m:
                    r, s, a, z, n = map(int, m.groups())
                    out.append({"run": r, "seed": s, "from": a, "to": z, "logs": n})
                elif line.strip() and not line.lstrip().startswith("#"):
                    inside = False
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["print", "check", "summary"])
    ap.add_argument("matrix", nargs="?", default=DEFAULT_MATRIX)
    ap.add_argument("--ground-truth", default=GROUND_TRUTH)
    args = ap.parse_args()

    blocks, sha = load_blocks(args.ground_truth)
    windows = compute_windows(blocks)

    if args.command == "print":
        sys.stdout.write(render(windows))
        return 0
    if args.command == "summary":
        print("ground truth: %d logs, sha256 %s" % (len(blocks), sha))
        runs = dense_runs(blocks)
        print("dense runs (bins of %d blocks with >= %d logs):" % (BIN, DENSE_MIN_LOGS))
        for a, z in runs:
            print("  %d..%d  %d logs" % (a, z, count_logs(blocks, a, z)))
        print("dense logs: %d of %d" % (sum(count_logs(blocks, a, z) for a, z in runs), len(blocks)))
        for w in windows:
            print("  run %2d seed %d  %d..%d  %3d blocks  %3d logs"
                  % (w["run"], w["seed"], w["from"], w["to"], w["to"] - w["from"] + 1, w["logs"]))
        return 0

    have = read_matrix_windows(args.matrix)
    if have != windows:
        print("FAIL: the windows in %s differ from the ones computed from the ground truth" % args.matrix,
              file=sys.stderr)
        sys.stderr.write("computed:\n" + render(windows))
        sys.stderr.write("matrix:\n" + render(have))
        return 1
    print("OK: %d windows in %s match the ground truth (%s)" % (len(windows), args.matrix, sha[:12]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
