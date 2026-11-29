# ED-2: Observer source redundancy and quorum

Refs: ED-2, R1-5, R2-2, R2-5.

Two tests run against the DORI observer with replayed Sepolia logs at 100 blocks/s.
The analysis script is `analysis/ed2_analysis.py`; the runner is `run_series.sh`.

## Replay image

The replay server runs as a Docker container on the FinCube compose network (`fincube23_network`), not on the Mac.
Container-to-host connections stall intermittently under Docker Desktop; running on the same network avoids that.

Build command (run_series.sh builds it automatically when missing):

```
docker build -t ed2-replay:1 -f experiments/ed2/relay.Dockerfile experiments/ed2
```

The base image is pinned by digest in `relay.Dockerfile`. Record the built image ID before each series:

```
docker inspect --format='{{.Id}}' ed2-replay:1
```

Each run records `replay_image_id` in its `manifest.json`.

## Canonical proxy

A rate-limiting JSON-RPC proxy (`canonical_proxy.py`) sits between the observer and the Alchemy
canonical RPC endpoint. It enforces a token bucket of `DORI_CANONICAL_RPS` requests/second (default 5)
and queues excess requests instead of letting them fail with 429. Queue wait time and RPC latency
are recorded separately in `proxy_metrics.json` in every run folder.

The proxy runs as a container on the compose network; `run_one.sh` starts and stops it per run.

## Pre-registration

This section was committed before any pilot or series run. It records exactly what will be measured,
how results will be reported, and the only conditions under which a run is repeated.

### Primary metrics

**Test 1 — missed notification** (`t1-rpc-only` vs `t1-dual-source`)

| Metric | Definition |
|---|---|
| `missed_events` | Ground-truth keys with no admission at run end |
| `rec_gap_median` | Median recovery time (s) for events inside the gap window |
| `rec_gap_p95` | 95th-percentile recovery time for gap-window events |
| `gap_via_canonical` | Gap-window events admitted via the canonical lookup (hold expired) |
| `gap_via_quorum` | Gap-window events admitted by quorum before the hold expired |

Paired comparison: `t1-dual-source` minus `t1-rpc-only` (second minus first in matrix order).
Positive `rec_gap_median` difference means dual-source is slower; negative means faster.

**Test 2 — source disagreement** (`t2-q1` vs `t2-q2`)

| Metric | Definition |
|---|---|
| `false_admissions` | Admitted keys whose digest differs from the ground truth |
| `false_or_flagged` | Union of false admissions and `conflict_after_admit` flags |
| `conflicts_detected` | Keys that entered CONFLICT state |

Paired comparison: `t2-q2` minus `t2-q1`.

### Reported statistics

For every primary (and secondary) metric, per configuration:
- Number of runs (`n`), mean, sample SD, 95% CI: mean ± t(0.975, n−1) · SD / √n.

For paired differences:
- Mean difference, SD, 95% CI (t-based), two-sided paired t-test p-value, Wilcoxon
  signed-rank p-value (exact, zero differences dropped; omitted when fewer than 5 pairs or
  all differences are zero).

### Secondary metrics (reported alongside primary)

- `unannounced_loss`: logs outside the gap window that the WebSocket also missed because
  the socket was down during the reconnect backoff (Test 1 only). These are covered by the
  same getlogs backfill triggered by the gap callback (`getlogs.requestScan(lastSeenBlock)`
  in `dori.service.ts`); they are admitted, not missed, but on a different recovery path.
  Reported per run; not included in `missed_events`.
- `canonical_calls`, `proxy_requests`, `proxy_429s`, `proxy_retries`,
  `proxy_queue_wait_s`, `proxy_rpc_s`: throttling metrics from the canonical proxy.

### Metric definitions (exact rules used in the analysis)

**False admissions and `conflict_after_admit`** are reported separately and as a union:
- `false_admissions`: count of admitted ground-truth keys whose admitted digest differs from
  the ground-truth digest.
- `conflict_after_admit`: count of admitted keys carrying the `conflict_after_admit` flag
  (a dissenting digest arrived after admission).
- `false_or_flagged`: the union — keys that are a false admission OR carry the flag, with no
  double-counting. This is the number of admitted keys where something went wrong.
  The two sets overlap: a corrupted notification admitted first (false admission) will usually
  also be flagged when the correct digest arrives later.

**Settled vs timed-out runs**: a run that reaches `settle.timeout_s` without all keys leaving
OBSERVED/CONFLICT is recorded as `settle_status=timeout`. It counts as a completed run with its
outcome recorded; it is NOT treated as a failure and does NOT trigger repetition.

### Run-repetition rules

A run is repeated under exactly these two conditions:

(a) **Refused canonical call**: any HTTP 429 or similar rate-limit response that exhausted the
    proxy's retry budget and was not absorbed. A refused call means the observer could not
    resolve a key canonically; the run's recovery statistics are unreliable.
    With the proxy at 5 req/s the expectation is zero refused calls; this condition should not
    fire. If it does, the run is logged, its folder is kept under `results/`, and it is repeated
    with the same seed.

(b) **Infrastructure failure outside DORI**: a container crash, the replay server failing to
    start or complete, the run script exiting with a code other than 0 (settled or timeout),
    or the host being suspended during the run (detected by a gap > 5 s in `telemetry/host.csv`).

**No other run is excluded or repeated**, whatever its result. Runs that settled with zero admitted
events, runs that timed out, runs with high `false_admissions` — all are included as-is.

Failed attempts (exit code ≠ 0) are kept in `results/` with their exit code recorded in
`manifest.json`. They are listed in the analysis report and in this document's post-run addendum.
They are **never deleted**.
