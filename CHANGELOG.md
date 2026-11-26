# Changelog

## [2.0.0] - YYYY-MM-DD
### Added
- `scripts/run_experiment.sh`: one folder per run with manifest (seed, command, commits), machine snapshot, host and per-container telemetry, event markers, database health snapshots and exports, SHA256 checksums.
- `scripts/db_tools.sh`, `scripts/telemetry.sh`, `scripts/host_sampler.py`, `scripts/machine_info.sh`, `scripts/mark.sh`.
- `scripts/check_release.sh`, `scripts/bundle_results.sh`.
- `analysis/revision_analysis.py` and `reports/revision/`: re-analysis of the version 1 Sepolia data.
- Fault-injection and replay experiments (see `results/` in the Zenodo archive).

### Changed
- k6 scripts read URLs, keys and load size from environment variables (`-e NAME=value`) instead of hard-coded values.

### Security
- Removed a hard-coded RPC key; the old key was revoked.

## [1.0.0]
- Sepolia stress-test scripts and data used in the original submission.
