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

This section records exactly what will be measured, how results will be reported, and the only
conditions under which a run is repeated. It was written before the four-configuration pilot with the
canonical proxy (`results/ed2-pilot/`) but committed together with that pilot's outputs, so the git
history does not show it as earlier than the pilot; earlier pilot runs of the replay setup without the
proxy also exist. No series run (`results/ed2/`) has been made. Changes after the pilot are listed in
Addendum 1 at the end of this section.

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
| `conflicts_detected` | Keys that entered CONFLICT state (split into two metrics in Addendum 1) |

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

### Addendum 1: split of `conflicts_detected` and gap timing (added after the pilot, before the full series)

Added on 2026-11-29, after the four-configuration pilot (`results/ed2-pilot/`, seed 1001, run 1 of each
configuration) and before any series run. The pilot showed that `conflicts_detected` mixes two different
causes, so it is split. The analysis script reports `conflicts_detected` as the sum of the two parts;
nothing else in the pre-registration changes.

**Two definitions**

- `digest_conflicts`: keys that entered CONFLICT because two sources reported different digests for the
  same EventKey (a corrupted or inconsistent notification).
- `quorum_shortfall_canonical`: keys that entered CONFLICT because the hold timeout (`DORI_HOLD_MS`)
  expired with fewer than q agreeing sources, and went to the canonical lookup (the missed-notification
  path). All observations of such a key agree on one digest.

**How the observer distinguishes them.** The state does not: both causes move a key from OBSERVED to
CONFLICT and set `conflict_at`; `dori_events` has no reason column. The two code paths are
`reconciler.service.ts:239-262` (digest differs; `reason: 'digest_conflict'`, metric `conflict`) and
`reconciler.service.ts:357-374` (hold expired below q; `reason: 'hold_expired'`, metric `hold_expired`),
in FinCube's `backend/audit-trail-service/src/dori/`. The reason exists only in the in-memory state-change
event, the `state_change` line of the observer's stdout (whose `eventKey` is redacted in the saved log)
and the two metric counters. The analysis therefore classifies each key from the database: a key with
`conflict_at` set is a `digest_conflict` if its non-removed `dori_observations` hold at least two distinct
digests, and a `quorum_shortfall_canonical` if they hold one. It cross-checks the totals against the log
(`digest_conflicts_logged`, `hold_expired`) and prints a warning when they differ. The two can differ only
if a dissenting digest arrives after the hold expired, while the key is still in CONFLICT.

**Primary metrics changed.** Test 2: `conflicts_detected` is replaced by `digest_conflicts`. Test 1:
`quorum_shortfall_canonical` is reported next to `canonical_calls`. Pilot check, all as expected:
`t1-rpc-only` 0 digest conflicts and 237 shortfalls (108 gap events plus 129 `unannounced_loss` events);
`t2-q2` 135 digest conflicts and 0 shortfalls.

**New secondary metrics (time per event, seconds, reported as n, mean, median, p95, max per run).** The
origin is the instant the replay head passed the event's block, as for recovery time.

- Test 1, per gap event: `gap_first_backfill_obs_s` (first `getlogs` observation), `gap_admission_s`
  (admission, equal to the recovery time) and `gap_admission_minus_backfill_s` (their difference).
- Test 2, per corrupted event: `time_to_correct_admission_s`, only for events admitted with the
  ground-truth digest (a corrupted event admitted with the wrong digest, or not admitted, has no value; `n`
  counts the correct ones).

These metrics are secondary and exploratory: they were chosen after seeing the pilot, so they are not
confirmatory.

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

## Series deviations

Recorded after the 40-run series (`results/ed2/`, 4 configurations x 10 seeds, performed with the
commits `b1b3344` and `fc30b78e`, `allow_dirty` false). All 40 runs exited 0 and settled. No run was
repeated or excluded under the run-repetition rules above; every run below is included in the analysis as-is.

**1. `t1-rpc-only` run 2 (`run-02_20261129T125738Z`): `telemetry/docker_stats.jsonl` appended to after hashing.**
`shasum -a 256 -c SHA256SUMS` fails for this one file today. The file's last write (19:04:52 local) is one second
after `SHA256SUMS` and `manifest.json` (19:04:51), which is consistent with the Docker stats sampler appending a
final line after the checksums were computed (the file ends with a line stamped 13:04:50Z). The series log recorded
"SHA256SUMS ok" for this run at the time, so the mismatch was seen only on re-verification. All other files in the
folder, including the result files (`db/`, `events.csv`, `replay_events.csv`, `proxy_metrics.json`, the logs and
`manifest.json`), verify. The file was not edited. The analysis reports the run with `checksums_ok=False`.
Telemetry is not an input to any registered metric.

**2. `t1-rpc-only` run 3: large `quorum_shortfall_canonical` count and slow tail.** 497 keys went to the canonical lookup
after the hold expired, against 161-285 in the other nine runs (237 in the pilot): 165 gap events and 332
`unannounced_loss` events. Proxy queue wait was 591 s (others 170-341 s) and the slowest gap recovery was 129.4 s
(others 52-87 s). No 429s, no retries, all 2,693 keys admitted. Consistent with a larger number of events lost during
the WebSocket reconnect backoff in that seed; this was not investigated further.

**3. `t1-dual-source` run 5: gap recovery of 16.0 s.** `rec_gap_median`, `rec_gap_p95` and the maximum are all 16.0 s
(161 gap events admitted by quorum), against medians of 1.7-6.5 s in the other nine runs. `unannounced_loss` is 0 in
this run (as in `t1-rpc-only` run 5, same seed). The cause was not investigated.

**Also visible in the series, not deviations.** The gap holds 108-180 logs depending on the seed (108 in the
pilot), so `gap_via_*` counts vary by seed and are identical across the two Test 1 configurations for the same seed.
In `t2-q1`, 126-131 of the 135 corrupted events are falsely admitted per run; in the others the correct digest
arrived first (`flag_on_correct`), as in the pilot.
