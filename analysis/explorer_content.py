"""Narrative content of the evidence explorer.

Edit this file when the revision moves on (for example, when the ED-2 experiments finish),
then rebuild with: python3 analysis/build_explorer.py
Numbers do not belong here: the explorer reads them from results/ and reports/.
"""

STATUS_DATE = "2026-11-28"

PROJECT = {
    "title": "DORI evidence explorer",
    "subtitle": "How a blockchain-to-microservice synchronization system was tested, re-tested and documented "
                "for the Future Internet revision.",
    "paper": "DORI: A Distributed Observation and Reconciliation Interface for Multi-Source Blockchain Event "
             "Synchronization in Cloud-Native Systems (Future Internet, manuscript futureinternet-4702703).",
    "summary": [
        "FinCube is a set of cloud services (a DAO service, a user-management service and an audit-trail service) "
        "that must act on events that happen on a blockchain. DORI is the paper's specification for doing that "
        "safely: observe the chain from several sources, agree on what happened, and only then let services act.",
        "This explorer documents the performance and delivery experiments behind the revision. It starts with the "
        "story, then lets you open every run, chart, database snapshot and checksum. Every number here is read "
        "from the files in this repository when the page is built.",
    ],
    "repos": {
        "performance-testing": "https://github.com/FinCube-23/performance-testing",
        "fincube": "https://github.com/FinCube-23/DAO-Proposal-Governance",
    },
}

AUDIENCES = [
    {"who": "Reviewer or editor",
     "path": "Start with Reviewer comments, then open the evidence linked to each comment.",
     "link": "#/reviewers"},
    {"who": "Student or new team member",
     "path": "Read The story from top to bottom, and keep the Glossary open in another tab.",
     "link": "#/story"},
    {"who": "Someone citing or reproducing the work",
     "path": "Go to Reproduce for the tags, commits, commands and archive identifiers.",
     "link": "#/reproduce"},
]

# A real chronological sequence, so the timeline is numbered.
STORY = [
    {"date": "2025-08", "title": "The test data is created on Ethereum Sepolia",
     "text": "2,499 proposal transactions are sent to the FinCube DAO contract 0x5202ca1e…facf on the Sepolia "
             "test network (blocks 8,982,349 to 9,010,493). Every later stress test replays these real "
             "transactions instead of sending new ones.",
     "links": []},
    {"date": "2025-10-21", "title": "The original stress test",
     "text": "1,200 to 1,800 transactions are replayed against FinCube on a 4-core Xeon server with 8 GB RAM. "
             "These are the numbers in the submitted manuscript (Table 3). The code that produced them is now "
             "tagged sepolia-run-2025-10-21 (commit b6c6efa4). Each test was run once.",
     "links": [["Archived results", "#/archived"]]},
    {"date": "2025-11-03", "title": "FinCube's architecture changes",
     "text": "An event-driven overhaul (commit f9dce514) moves the path: a transaction now reaches the audit-trail "
             "service through a Kong gateway plugin and RabbitMQ, instead of a direct call from the DAO service. "
             "The old stress-test path no longer exists in the code.",
     "links": []},
    {"date": "2026-11-23", "title": "Major revision requested",
     "text": "The editor and two reviewers ask for stronger evidence: repeated runs with variance, proof that "
             "consumers actually received events, an explanation of what dominated latency, and fault-injection "
             "experiments for the reconciliation logic.",
     "links": [["Reviewer comments", "#/reviewers"]]},
    {"date": "2026-11-26", "title": "The archived data is re-analysed",
     "text": "A new script reproduces every published number from the archived files, then splits the reported "
             "latency into parts. About half of it was the delay of a trace-collection job, and the rest was the "
             "one-minute status job, not the messaging path.",
     "links": [["Re-analysis", "#/archived"]]},
    {"date": "2026-11-27", "title": "A forensic test harness is built",
     "text": "Every run now records the machine, CPU and memory every second, database snapshots before and after, "
             "redacted service logs, and a SHA-256 checksum of every file. The retired hosted subgraph is replaced "
             "by a self-hosted graph-node that indexes exactly the dataset's block range.",
     "links": [["Evidence guide", "#/evidence"], ["Smoke trial", "#/run/smoke/default/1"]]},
    {"date": "2026-11-27", "title": "Pilot 1 finds two hidden defects",
     "text": "Five transactions reach the DAO and audit-trail services, but the user-management service records "
             "none of them. The harness exposes why: the gateway plugin was never attached by the setup script, "
             "and the consumer called methods that a refactoring had renamed, while still acknowledging the "
             "messages, so failures were silent. Both are fixed in FinCube.",
     "links": [["Pilot 1", "#/run/pilot/sepolia-kong/1"]]},
    {"date": "2026-11-28", "title": "Pilot 2 confirms the full chain",
     "text": "All five transactions travel through the gateway, broker, three services and the subgraph, and both "
             "consumers record the on-chain identifier.",
     "links": [["Pilot 2", "#/run/pilot/sepolia-kong/2"]]},
    {"date": "2026-11-28", "title": "The final series",
     "text": "An idle baseline, then five runs of 1,800 transactions with 30 virtual users each, with a 10-minute "
             "cool-down between runs, on a fanless MacBook Air M5. All 9,000 transactions are confirmed and "
             "delivered to both consumers.",
     "links": [["Series results", "#/series"], ["Hardware", "#/hardware"]]},
    {"date": "Next", "title": "Fault-injection experiments (pending)",
     "text": "Missed notifications and disagreeing observation sources, which exercise DORI's reconciliation "
             "logic (editor comment ED-2, reviewer comment R1-5). These are not part of this evidence yet.",
     "links": []},
]

EXPERIMENTS = {
    "smoke": {"name": "Smoke trial", "why": "Check that the recording harness works on this Mac before using it.",
              "what": "A 10-second command with full recording: machine snapshot, telemetry, database health.",
              "outcome": "Harness worked; the audit-trail and DAO tables did not exist yet, which led to running "
                         "the database migrations."},
    "pilot": {"name": "Pilot", "why": "Test the whole chain with 5 transactions before spending hours on 1,800.",
              "what": "5 transactions, 1 virtual user, through the Kong publisher path.",
              "outcome": {"1": "Failed at the last link: 0 of 5 user-management records. Two defects found.",
                          "2": "Passed: 5 of 5 records in every service, after the fixes."}},
    "baseline": {"name": "Idle baseline", "why": "Measure what the system costs when nothing is happening, "
                                                "so load results have a reference point.",
                 "what": "5 minutes of recording with all containers running and no requests.",
                 "outcome": "Reference CPU and memory for every container and the host."},
    "stress-1800": {"name": "Stress test, 1,800 transactions",
                    "why": "Answer the editor's request for repeated runs with variance (ED-3), and prove delivery "
                           "to consumers (ED-1, R2-3) while recording CPU and temperature (R2-4).",
                    "what": "30 virtual users send 1,800 replayed Sepolia transactions through the gateway; "
                            "recording continues for 30 minutes so the batch jobs can finish. Repeated 5 times.",
                    "outcome": "All 1,800 confirmed and delivered in every run."},
}

REVIEWERS = [
    {"id": "ED-1", "who": "Editor", "topic": "Claims versus evidence",
     "ask": "The outbox, deduplication store and consumer idempotency are specified, not implemented, and delivery "
            "was not verified. Implement and measure, or reword the claims.",
     "status": "partial", "answer": "Delivery is now verified from consumer database records in every run. "
                                    "Rewording of unimplemented parts is pending in the manuscript.",
     "evidence": [["Series results", "#/series"], ["Final run 3", "#/run/stress-1800/sepolia-kong/3"]]},
    {"id": "ED-2", "who": "Editor", "topic": "Reconciliation never exercised",
     "ask": "Run fault-injection or devnet experiments with source disagreement, a missed notification and ideally "
            "a synthetic reorganization.",
     "status": "pending", "answer": "Planned next: replay of canonical Sepolia logs with injected gaps and "
                                    "corrupted sources.", "evidence": []},
    {"id": "ED-3", "who": "Editor", "topic": "Single runs and latency confound",
     "ask": "Single runs, no variance; latency is dominated by the 1-minute and 2-minute batch jobs.",
     "status": "done", "answer": "The archived data is re-analysed to separate the batch delays, and the stress "
                                 "test is repeated five times with mean, standard deviation and 95% intervals.",
     "evidence": [["Re-analysis", "#/archived"], ["Series results", "#/series"]]},
    {"id": "ED-4", "who": "Editor", "topic": "Fit with the special issue",
     "ask": "State how the work fits the special issue's observability focus.",
     "status": "pending", "answer": "Text pending. Supporting evidence: the tracing backend was the largest CPU "
                                    "consumer, and trace collection lagged synchronization under load.",
     "evidence": [["Hardware", "#/hardware"]]},
    {"id": "R1-1", "who": "Reviewer 1", "topic": "Correction arriving before the original",
     "ask": "If COMP(v=2) arrives before FINAL(v=1), what stops the late FINAL from applying?",
     "status": "pending", "answer": "Design answer in Section 4 (per-key highest applied version).", "evidence": []},
    {"id": "R1-2", "who": "Reviewer 1", "topic": "Reorganization below the watermark",
     "ask": "How does the coordinator find the fork point and recover logs it has never seen?",
     "status": "pending", "answer": "Design answer in Section 4 (block-hash checkpoints).", "evidence": []},
    {"id": "R1-3", "who": "Reviewer 1", "topic": "Trace identity and per-transaction rates",
     "ask": "Traces are keyed by transaction hash, not EventKey. Report rates per transaction and test multi-log "
            "transactions.", "status": "partial",
     "answer": "Per-transaction rates with 95% intervals are reported from the archived data. The multi-log test "
               "is pending.", "evidence": [["Re-analysis", "#/archived"]]},
    {"id": "R1-4", "who": "Reviewer 1", "topic": "Application context (B-CONFIDENT)",
     "ask": "Discuss B-CONFIDENT (doi:10.1016/j.jii.2024.100730) in the Introduction.",
     "status": "pending", "answer": "Text pending.", "evidence": []},
    {"id": "R1-5", "who": "Reviewer 1", "topic": "Dual-source versus RPC-only recovery",
     "ask": "After the same WebSocket gap, compare dual-source recovery with RPC-only backfill against canonical logs.",
     "status": "pending", "answer": "Planned with the ED-2 experiments.", "evidence": []},
    {"id": "R2-1", "who": "Reviewer 2", "topic": "Prototype covers part of the specification",
     "ask": "The prototype implements only a subset of the specification.", "status": "pending",
     "answer": "Manuscript to separate specified, implemented and evaluated parts.", "evidence": []},
    {"id": "R2-2", "who": "Reviewer 2", "topic": "RQ1 and RQ2 unmeasured",
     "ask": "Deduplication and reconciliation research questions were not measured.", "status": "pending",
     "answer": "Addressed by the ED-2 experiments.", "evidence": []},
    {"id": "R2-3", "who": "Reviewer 2", "topic": "Consumer delivery proof",
     "ask": "No proof that consumers received the events.", "status": "done",
     "answer": "Every confirmed transaction has a record with its on-chain identifier in both consumers, in all "
               "five runs (Ratio3 = 1.000).", "evidence": [["Series results", "#/series"]]},
    {"id": "R2-4", "who": "Reviewer 2", "topic": "CPU throttling under load",
     "ask": "CPU throttling under load may have affected the results.", "status": "done",
     "answer": "Host and per-container telemetry plus macOS thermal logs: no thermal warnings, host CPU well below "
               "saturation; the tracing backend was the main consumer.", "evidence": [["Hardware", "#/hardware"]]},
    {"id": "R2-5", "who": "Reviewer 2", "topic": "No fault injection",
     "ask": "Fault tests were not executed.", "status": "pending", "answer": "Addressed by the ED-2 experiments.",
     "evidence": []},
]

ARTIFACTS = [
    {"file": "manifest.json", "what": "The run's identity card: experiment, seed, start and end time, exit code, "
     "the exact command, and the commits of both repositories.", "when": "Which code and settings produced this run?"},
    {"file": "events.csv", "what": "Time stamps of the run's phases: start, end of load, end of the waiting period, "
     "and any injected fault.", "when": "When exactly did the load stop? Did anything happen in between?"},
    {"file": "machine/machine_info.txt", "what": "The machine at the start of the run: chip, cores, memory, power "
     "source, Docker limits, every container image and its digest. Serial numbers are removed.",
     "when": "Was this the same machine and setup as the other runs?"},
    {"file": "telemetry/host.csv", "what": "Mac CPU (total and each of 10 cores), memory, swap, disk and network, "
     "every second.", "when": "Was the machine overloaded? Did memory run out?"},
    {"file": "telemetry/docker_stats.jsonl", "what": "CPU and memory of every container, every two seconds.",
     "when": "Which service used the most resources, and when?"},
    {"file": "telemetry/thermal.log", "what": "macOS thermal and CPU-speed-limit status every 15 seconds.",
     "when": "Did a fanless laptop slow itself down from heat?"},
    {"file": "k6_summary.json, k6_dashboard.html", "what": "The load generator's own results: requests, failures, "
     "response times and percentiles.", "when": "How many requests were sent, and did any fail?"},
    {"file": "db/<database>__<table>.csv", "what": "The experiment tables exported after the run: every audit-trail, "
     "DAO and user-management record created.", "when": "Did every transaction reach every consumer?"},
    {"file": "db/forensic/*_pre_reset, *_pre_run, *_post_run",
     "what": "Full database snapshots (pg_dump) before the reset, just before the load, and after the run, with "
     "row counts per table. The dumps stay private; their fingerprints are published.",
     "when": "What was in the database before the test? What did the reset delete? What did the test add?"},
    {"file": "logs/*.log, redaction_report.txt", "what": "Service logs for the exact run window, with secrets "
     "removed before they touch the disk, and a report of how many values were removed.",
     "when": "What did a service do with a given transaction? Were any secrets published?"},
    {"file": "SHA256SUMS", "what": "A SHA-256 fingerprint of every other file in the run folder.",
     "when": "Has anything in this run been changed since it was recorded?"},
]

SCENARIOS = [
    {"q": "A reviewer suspects the numbers were adjusted after the fact.",
     "a": "Recompute the SHA-256 of each file and compare with SHA256SUMS (this page does it at build time). Then "
          "run analysis/series_analysis.py on the unchanged files: it regenerates every reported number."},
    {"q": "Someone asks whether the database was really empty when a run started.",
     "a": "Open the pre_run row counts, or restore the pre_run dump into a scratch database and inspect it."},
    {"q": "A reader wonders what the reset step deleted.",
     "a": "Compare the pre_reset and pre_run snapshots: the difference is exactly what was removed."},
    {"q": "An auditor wants to know whether every transaction reached every service.",
     "a": "Match the transaction hashes in the exported audit-trail, DAO and user-management tables; the per-run "
          "delivery ratio (Ratio3) is that comparison."},
    {"q": "A critic argues that the laptop overheated and distorted the results.",
     "a": "Read thermal.log (CPU speed limits, every 15 seconds) together with host.csv (CPU per core, every second)."},
    {"q": "A future maintainer needs the exact code of a run.",
     "a": "Take the two commit hashes from manifest.json and check them out in each repository; the release tags "
          "point to the same commits."},
    {"q": "Someone worries that published logs leak credentials.",
     "a": "redaction_report.txt lists how many values were removed and a pass or fail result for every known secret."},
]

CUSTODY = [
    "The run wrapper refuses to start if either repository has uncommitted changes, so the code is identifiable.",
    "It records the machine, then takes the pre_reset and pre_run database snapshots.",
    "Telemetry runs throughout; the load runs; recording continues while the batch jobs finish.",
    "It takes the post_run snapshot, exports the experiment tables and the redacted logs.",
    "It writes SHA256SUMS over every file. Any later change to any file breaks a fingerprint.",
    "The run folders are bundled for the archive without the dumps; the dumps' fingerprints are published.",
]

GLOSSARY = [
    ("Virtual user (VU)", "A simulated client in the load generator that sends requests in a loop.",
     "30 virtual users share the 1,800 transactions in each final run."),
    ("Iteration", "One pass of a virtual user through the test script.", "One iteration sends one transaction."),
    ("k6", "An open-source load-testing tool that runs JavaScript test scripts.",
     "test-methods/onchain-sync-kong.js drives every final run."),
    ("Percentile (p95)", "The value below which 95% of the measurements fall; it shows the slow tail better than "
     "an average.", "k6 request p95 and per-transaction latency p95."),
    ("Median", "The middle value when measurements are sorted.", "Per-transaction latency median."),
    ("Standard deviation (SD)", "How much the runs differ from their mean.", "Reported across the five runs."),
    ("95% confidence interval", "A range that, under standard assumptions, would contain the true mean in 95% of "
     "repeated experiments.", "Computed from the five runs with Student's t."),
    ("Idle baseline", "A recording with everything running but no load, used as a reference.", "5 minutes before the series."),
    ("Load phase, wait phase", "The minute or so in which requests are sent, followed by the period in which the "
     "system finishes processing.", "Shaded in the CPU charts."),
    ("Cron job", "A task that runs on a fixed schedule.", "The status job runs every minute, the trace job every two minutes."),
    ("Batch size", "How many items a scheduled job handles per run.", "Both jobs take at most 100 transactions per run."),
    ("Confirmation", "The point at which the audit-trail service accepts that a transaction's event is on chain.",
     "Read from the subgraph by the status job."),
    ("Finality", "The point after which a block can no longer be reverted.", "Discussed in the paper's model."),
    ("Reorganization (reorg)", "When the chain replaces recent blocks with a different branch.", "Planned only as a design answer."),
    ("Subgraph", "An index of a smart contract's events, queried with GraphQL.", "fincube-dori-sepolia, self-hosted."),
    ("graph-node", "The software that builds and serves subgraphs.", "Version 0.45.0, deployment QmTLZbipa4…H3jJ9."),
    ("Kong gateway", "The API gateway in front of the services.", "Its rabbitmq-publisher plugin starts the event path."),
    ("RabbitMQ", "A message broker that delivers messages from publishers to consumers through exchanges and queues.",
     "The fanout exchange copies each receipt to every service's queue."),
    ("Consumer", "A service that reads messages from a queue and acts on them.", "The DAO and user-management services."),
    ("Acknowledgement (ack)", "A consumer's signal that a message is done and can be removed from the queue.",
     "The user-management consumer acknowledged even failed messages, which hid the defects found in pilot 1."),
    ("Ratio3", "Consumer records with an on-chain identifier divided by confirmed audit-trail records.",
     "1.000 for both consumers in every final run."),
    ("EventKey", "DORI's identifier for one on-chain event: a hash of chain, contract, transaction and log index.",
     "Specified in the paper; part of the pending experiments."),
    ("Quorum (q)", "How many independent sources must agree before an event is accepted.", "Pending experiments compare q=1 and q=2."),
    ("Replay", "Re-sending recorded real transactions instead of creating new ones.", "All stress tests replay the Sepolia dataset."),
    ("Ground truth", "The authoritative record that results are compared against.", "The canonical chain logs of the DAO contract."),
    ("Fault injection", "Deliberately causing failures to see how a system responds.", "Pending experiments."),
    ("Telemetry", "Measurements recorded automatically while a system runs.", "host.csv and docker_stats.jsonl."),
    ("Thermal throttling", "A processor slowing itself down to avoid overheating.", "Checked every 15 seconds; none was recorded."),
    ("SHA-256", "A function that turns any file into a 64-character fingerprint; any change to the file changes it.",
     "Every file of every run, and the coloured strips in this explorer."),
    ("Forensic snapshot", "A complete copy of a database at a moment in time, kept as evidence.", "pg_dump before and after each run."),
    ("Chain of custody", "The documented sequence of who handled evidence and how, so its integrity can be trusted.",
     "See the Evidence guide."),
    ("Redaction", "Removing sensitive values from a document before sharing it.", "Applied to service logs as they are captured."),
    ("Release candidate tag", "A git label on the exact commit used for an evaluation.", "v2.0.0-rc.1 in both repositories."),
    ("Zenodo DOI", "A permanent identifier for an archived software version; a concept DOI covers all versions.",
     "Version 1 archived different code from the original results; the new version corrects this."),
    ("Sepolia", "An Ethereum test network, used so experiments cost no real money.", "Chain id 11155111."),
]

REPRODUCE = {
    "tags": [
        ["sepolia-run-2025-10-21", "FinCube", "b6c6efa4", "Code that produced the archived Table 3 results."],
        ["v2.0.0-rc.1", "FinCube", "e7efc345", "Code used for every final run."],
        ["v2.0.0-rc.1", "performance-testing", "b080d800", "Harness and k6 scripts used for every final run."],
    ],
    "facts": [
        ["DAO contract (Ethereum Sepolia)", "0x5202ca1edcbb5a8869d27ae02b5ec41f7f37facf"],
        ["Subgraph block range", "8,982,308 to 9,010,600"],
        ["Subgraph deployment", "QmTLZbipa4XPTAYxX4pgHPjEaGwXshPjnUKPe6NbqH3jJ9 (graph-node 0.45.0, specVersion 1.3.0)"],
        ["Archived code on Zenodo, version 1", "10.5281/zenodo.18376279 (contains 8c72b525, not the code of the archived results)"],
        ["Archived data on Zenodo, version 1", "10.5281/zenodo.18339180"],
    ],
    "steps": [
        "Check out both repositories at v2.0.0-rc.1 and start FinCube and its graph-node stack (web3/subgraph).",
        "In performance-testing: python3 -m venv .venv, then pip install -r requirements.txt; copy "
        "experiments.env.example to experiments.env and fill it in.",
        "Create the API token with scripts/get_token.sh, then run scripts/setup_fixtures.sh.",
        "Run a series with scripts/run_experiment.sh (the exact command of each run is on its page).",
        "Rebuild the numbers with python3 analysis/series_analysis.py, and this explorer with "
        "python3 analysis/build_explorer.py.",
    ],
}

ED2 = {
    "intro": "Two fault tests of the DORI observer, run on replayed Sepolia logs at 100 blocks per second: a missed "
             "notification (a WebSocket gap, RPC-only against dual-source) and source disagreement (corrupted "
             "notifications, quorum 1 against quorum 2). Four configurations, ten seeds each, 40 runs.",
    "checksum_note": "t1-rpc-only run 2 fails the SHA-256 check on telemetry/docker_stats.jsonl alone. That file was "
                     "written one second after SHA256SUMS (the Docker stats sampler appended a last line after "
                     "hashing); the series log recorded the check as passing at the time. All result files in the "
                     "folder, including db/, events.csv, replay_events.csv and proxy_metrics.json, verify. Nothing "
                     "was edited and the run is kept in every statistic.",
    "outliers": [
        "t1-rpc-only run 3: 497 keys went to the canonical lookup after the hold expired (161 to 285 in the other "
        "nine runs; 237 in the pilot), 332 of them outside the gap window. At the proxy's 5 requests per second, "
        "497 lookups need about 99 s to drain, consistent with the slowest gap recovery of 129 s and a queue wait "
        "of 591 s. No 429s and no retries.",
        "t1-dual-source run 5: all 161 gap events were admitted by quorum at 16.0 s (median, p95 and maximum "
        "alike), against medians of 1.7 to 6.5 s in the other nine runs. The cause was not investigated.",
    ],
    "context": "The observer holds a key for 30 s (DORI_HOLD_MS=30000) waiting for a second source. Without one "
               "(RPC-only), a gap event waits for the hold to expire and then goes to the canonical lookup, which the "
               "proxy limits to 5 requests per second and queues rather than refuses. That is why the RPC-only gap "
               "recovery is about 46 s and depends on how many keys are queued. With a second source the quorum "
               "forms in a few seconds and the canonical endpoint is not called. No request was refused in any run.",
    "readme": "../experiments/ed2/README.md#series-deviations",
}

CONTENT = {"status_date": STATUS_DATE, "project": PROJECT, "audiences": AUDIENCES, "story": STORY,
           "experiments": EXPERIMENTS, "reviewers": REVIEWERS, "artifacts": ARTIFACTS, "scenarios": SCENARIOS,
           "custody": CUSTODY, "glossary": [dict(zip(("term", "meaning", "here"), g)) for g in GLOSSARY],
           "reproduce": REPRODUCE, "ed2": ED2}
