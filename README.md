# Fincube Performance Testing and Visualization: k6 + InfluxDB + Grafana

This guide walks you through installing [k6](https://k6.io/), running performance tests, sending results to [InfluxDB](https://www.influxdata.com/), and visualizing your metrics in [Grafana](https://grafana.com/).

---

## 1. Install k6

**On Linux/macOS:**

```sh
sudo gpg -k

sudo gpg --no-default-keyring --keyring /usr/share/keyrings/k6-archive-keyring.gpg --keyserver hkp://keyserver.ubuntu.com:80 --recv-keys C5AD17C747E3415A3642D57D77C6C491D6AC1D69

echo "deb [signed-by=/usr/share/keyrings/k6-archive-keyring.gpg] https://dl.k6.io/deb stable main" | sudo tee /etc/apt/sources.list.d/k6.list

sudo apt-get update

sudo apt-get install k6
```

---

## 2. Install InfluxDB

Setup InfluxDB via Docker:

```sh
docker run -d \
  -p 8086:8086 \
  -e INFLUXDB_DB=k6 \
  --name influxdb \
  influxdb:1.8
```

- **Port 8086** is InfluxDB’s default API port.
- **INFLUXDB_DB=k6** creates a database named `k6`.

---

## 3. Install Grafana

Setup Grafana via Docker:

```sh
docker run -d -p 5000:3000 --name=grafana grafana/grafana
```

- Grafana will be available at [http://localhost:5000](http://localhost:5000).

---

## 5. Run k6 and Output to InfluxDB

Run your test using any of the scripts from the repository and send results to InfluxDB:

```sh
k6 run --out influxdb=http://localhost:8086/k6 <script_file>
```

---

## 6. Set Up Grafana Data Source

1. Open Grafana at [http://localhost:5000](http://localhost:5000).
2. Log in (`admin` / `admin` by default).
3. Go to **Settings** → **Data Sources** → **Add data source**.
4. Select **InfluxDB**.
5. Set:
   - **URL:** `http://host.docker.internal:8086`
   - **Database:** `k6`
   - **User/Password:** leave blank

Click **Save & Test**.

---

## 7. Import k6 Grafana Dashboard

1. In Grafana, go to **Dashboards → Import**.
2. Paste the JSON object from the `primary-dashboard.json` file of the repository
3. Click **Load**.
4. Select your InfluxDB data source and import.

---

## 8. Visualize and Analyze

- Run more k6 tests; Grafana will auto-update.
- You can customize panels, add new queries, or create your own dashboards.

---

## 9. Onchain Sync Success Rate Analysis

### Overview

This repository includes comprehensive Python-based analysis tools to evaluate the success rates of onchain synchronization for the audit trail service.

### Success Criteria

- **Confirmation Source Success**: `confirmation_source != "pending_source"`
- **Transaction Confirmation Trace Success**: `transaction_confirmation_trace IS NOT NULL`

### Running the Analysis

```sh
python3 analysis/compare_success_rates.py --input transactions.csv --outdir reports
```

### Generated Reports

The analysis generates:

- **4 High-Quality Visualizations** (PNG, 300 DPI)
  - Success Rate Comparison
  - Sync Duration Analysis
  - Transaction Trace Analysis
  - Advanced Performance Metrics
- **4 CSV Reports** with detailed metrics
- **1 JSON Report** with complete results
- **Comprehensive Analysis Report** (Markdown)

### Key Metrics Tracked

- Overall success rates (confirmation source vs transaction trace)
- Sync duration statistics and distributions
- Service-level trace analysis
- Time-based performance patterns
- Source-specific success rates

### Documentation

- 📊 [Full Analysis Report](reports/ANALYSIS_REPORT.md)
- 📈 [Visualization Guide](reports/VISUALIZATION_GUIDE.md)

---

## Useful Links

- [k6 Documentation](https://k6.io/docs/)
- [InfluxDB Documentation](https://docs.influxdata.com/influxdb/v1.8/)
- [Grafana Documentation](https://grafana.com/docs/)
- [k6 Official Grafana Dashboard](https://grafana.com/grafana/dashboards/2587-k6-load-testing-results/)

---

## 10. Revision experiments (v2.0.0)

### Setup (once)

```sh
brew install k6 gitleaks          # macOS; macmon is optional: brew install macmon
pip install -r requirements.txt
cp experiments.env.example experiments.env   # fill database names/users from each service's .env
```

Set Docker's CPU and memory limits once (Docker Desktop → Settings → Resources) and keep them fixed for all runs.
Run on AC power with Low Power Mode off and other apps closed.

### Run prerequisites

Check these before every run (`results/` is git-ignored, so nothing here is committed):

- Start FinCube and its graph-node stack. FinCube is the `DAO-Proposal-Governance` checkout; the graph-node
  stack (`fincube-graph-node`, `fincube-graph-postgres`, `fincube-graph-ipfs`) is started from `web3/subgraph`
  in that checkout. `docker ps` must list all of them.
- Keep the FinCube branch and working tree fixed for the whole series of runs. The audit-trail container runs
  the mounted working tree, so switching branches or editing files changes the system under test. The harness
  records the FinCube commit in every manifest and refuses a dirty tree unless `ALLOW_DIRTY=1` is set.
- Use AC power with Low Power Mode off, and have k6 installed (`k6 version`).
- Close pgAdmin, Grafana and browsers during final runs, so they do not add CPU load.
- The monitoring page lives in FinCube. Open it before the run:
  `scripts/ops_dashboard.sh --results <this repo>/results` (run from the FinCube checkout).
- Fixtures: organization 1 must exist and its admin's `wallet_address` must equal `FIXTURE_WALLET`, because the UMS
  consumer silently drops a transaction event unless `onChainData.signedBy` equals that wallet. Run
  `scripts/setup_fixtures.sh` once (it changes nothing when everything already matches). Each run then executes
  `scripts/setup_fixtures.sh --check` first and refuses to start (exit 5) on a mismatch; `FIXTURE_CHECK=0` skips it.
- Values given on the command line win over `experiments.env`, for example `POST_RUN_WAIT=240 scripts/run_experiment.sh ...`.

### One run

```sh
scripts/run_experiment.sh --exp test3-delivery --config legacy --run 1 --seed 1 --reset -- \
  k6 run -e BASE_URL=http://localhost:3000 -e ITERATIONS=1800 \
     --summary-export '$RUN_DIR/k6_summary.json' test-methods/onchain-sync.js
```

Each run gets `results/<exp>/<config>/run-NN_<UTC>/` with `manifest.json`, `machine/`, `telemetry/`
(`host.csv`, `docker_stats.jsonl`, `thermal.log`, optional `macmon.jsonl`), `events.csv`, `db/` (health snapshots,
table exports and `db/forensic/`), `logs/`, `stdout.log` and `SHA256SUMS`. Mark fault injections from any script
with `scripts/mark.sh fault_start "gap 50 blocks"` (uses `$RUN_DIR`).

### What each run records

**Database snapshots** (`FORENSIC_DUMP=1`, the default). `db/forensic/` holds, for each of the three databases
(`audit`, `dao`, `ums`), a `pg_dump` in custom format and the row count of every table in the `public` schema:

| Tag | Taken |
|---|---|
| `pre_reset` | before the reset, only with `--reset` |
| `pre_run` | after the reset, just before the load |
| `post_run` | after `POST_RUN_WAIT`, before telemetry stops |

Files are named `<label>_<tag>.dump` and `<label>_<tag>.rowcounts.csv`. `versions.txt` records the `pg_dump` and
server versions. Comparing the `pre_run` and `post_run` row counts shows which tables the load changed.

To restore a snapshot into a scratch database (never into the live one), run it in the database's own container
so `pg_restore` matches the server version. Container, database and user come from `DB_TARGETS`:

```sh
D=results/<exp>/<config>/run-NN_<UTC>/db/forensic
docker exec <container> createdb -U <user> scratch_audit
docker exec -i <container> pg_restore -U <user> -d scratch_audit --no-owner --no-privileges < $D/audit_pre_run.dump
docker exec <container> psql -U <user> -d scratch_audit -c 'SELECT count(*) FROM transactions'
docker exec <container> dropdb -U <user> scratch_audit
```

**Redacted service logs** (`SERVICE_LOGS=1`, the default). `logs/<container>.log` holds `docker logs --timestamps`
output (stdout and stderr) for every container in `LOG_CONTAINERS`, from the start to the end of the run.
Redaction happens in the pipe, so raw logs never touch the disk. Known secret values read from `SECRET_ENV_FILES`
(variables named like `KEY`, `SECRET`, `PASSWORD`, `TOKEN`, `PASS`, `MNEMONIC`, plus the exact names in
`SECRET_EXTRA_NAMES`, for example `ALCHEMY_ENDPOINT`) and common secret patterns (Alchemy/Infura keys, Bearer tokens, JWTs, credentials in URLs, `key=`/`token=`/
`password=`/`secret=` assignments) become `<redacted>`. A known value is matched only as a whole token (not
next to a letter, digit or underscore), so a short password does not blank out names such as `kong_gateway`.
`logs/redaction_report.txt` gives the number of replacements per rule and container, never the values. After
writing, the harness scans `logs/*.log` (only those files) for every known secret value; any hit deletes
`logs/` and fails the run. `scripts/bundle_results.sh` repeats that check before packing.

### Authenticated runs

The endpoints the on-chain sync test calls through Kong need an access token: the user-management service answers
`401` without one (Django REST framework with `simplejwt`; Kong has no authentication plugin). The test reads it from
`BEARER_TOKEN`. Keep the token out of the repositories, the shell history and the logs:

```bash
scripts/get_token.sh          # asks for the email and password (nothing is echoed), run it in your own terminal
```

It logs in through `http://localhost:3000/user-management-service/api/users/login` and writes one line,
`export BEARER_TOKEN='<token>'`, to `$TOKEN_FILE` (default `~/.fincube_token`, mode 600, refused inside a git
repository). It prints only the path and the expiry time. Set `TOKEN_FILE` in `experiments.env`; then
`scripts/run_experiment.sh` runs the command with `BEARER_TOKEN` from that file, refuses to start if the token
expires in less than 60 minutes, and records only `"token_file_used": true` or `false` in `manifest.json`. k6 reads
exported environment variables by default (checked with k6 v2.4.0), so the command needs no `-e BEARER_TOKEN=...`
and no `--include-system-env-vars`. The access token lives for one day.

### Privacy

- The database dumps contain account data and stay private. `scripts/bundle_results.sh` leaves `*.dump` files out
  of the archive and writes `dist/forensic-dumps-<tag>.sha256` (SHA-256 and path of every dump), which is published
  instead. Whoever holds a dump can check it with `shasum -a 256 -c forensic-dumps-<tag>.sha256` from the repository
  root. The `SHA256SUMS` inside each archived run still lists its dumps, so verify an unpacked run with
  `grep -v '\.dump$' SHA256SUMS | shasum -a 256 -c`.
- Service logs are published only after redaction, that is, only in the redacted form the harness writes.

### Re-analysis of the version 1 data

```sh
python3 analysis/revision_analysis.py --root . --outdir reports/revision
```

### Evidence explorer

`explorer/index.html` is one self-contained page that guides a reader through the revision evidence: the story, every
run (settings, charts, database snapshot row counts, checksums), the final series, the archived version 1 results, the
hardware, an evidence guide, a map of the reviewer comments, a glossary and the reproduction steps. It needs no network,
fonts or libraries, so it opens offline by double-clicking the file in any modern browser.

It holds aggregated numbers and file fingerprints only, never log lines or database dump contents. Its links to raw
files are relative paths (`../results/...`), so they work when the page sits next to `results/`, for example in the
unpacked results archive. `results/` is not on GitHub, so on GitHub those links do not resolve.

To rebuild it after the data or `analysis/explorer_content.py` changes (Python 3 standard library only):

```sh
python3 analysis/build_explorer.py        # prints "files N/N verified" for every run and writes explorer/index.html
```

### Releasing

See `RELEASING.md`. Raw run data goes to Zenodo (`scripts/bundle_results.sh`), not into git.
