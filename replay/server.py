#!/usr/bin/env python3
"""JSON-RPC replay server for the canonical Sepolia logs.

Serves the logs of ground-truth/sepolia_0x5202_8982308_9010600.jsonl (all 2,693 ProposalAdded logs of the DAO
contract) as if a node were producing them: a replay clock advances the simulated head from block 8982308 to
9010600 at a chosen rate, eth_getLogs answers from the true logs, and WebSocket subscribers are notified of each log
when the head passes its block. Faults (a gap and corrupted notifications) are injected on the WebSocket path only,
so eth_getLogs always serves the truth and a client can recover from it. Every decision is recorded.

Needs Python 3.9+, the standard library and `websockets` (pinned in requirements.txt). One port serves both
transports: a WebSocket upgrade starts a WebSocket session, a plain HTTP POST carries one JSON-RPC call (or a batch).

Methods
  eth_chainId       "0xaa36a7" (11155111)
  eth_blockNumber   the simulated head
  eth_getLogs       honours address (one or a list), topics (null, a hash, or a list of hashes per position),
                    fromBlock and toBlock (hex or latest/earliest/safe/finalized/pending) and blockHash. A range of
                    more than 10 blocks gets the error that the Alchemy free tier returns (HTTP 400, code -32600,
                    "Under the Free tier plan, you can make eth_getLogs requests with up to a 10 block range. ...").
                    Only logs at or below the simulated head are visible; from > to gives [].
  eth_subscribe     ["logs", {address, topics}], WebSocket only; notifications are eth_subscription messages
  eth_unsubscribe   [subscriptionId]
  web3_clientVersion, net_version

A log is returned with address, blockHash, blockNumber, data, logIndex, removed, topics and transactionHash. The
ground truth holds nothing else, so transactionIndex and blockTimestamp, which a real node adds, are absent.

Replay clock
  head(t) = start_block + floor(t * rate), capped at end_block, where t counts from the moment the clock starts.
  The clock starts when the server starts (default), after --start-delay seconds, or at the first logs subscription
  with --start-on-subscribe. A subscriber is notified of a log when the head passes the log's block; subscribers that
  connect later miss the earlier logs, as with a real node, and can fetch them with eth_getLogs.

Faults (seeded, so the same seed gives the same plan; the plan does not depend on timing or on who is connected)
  --gap FROM:TO     drop the WebSocket notifications of the logs in blocks FROM..TO (repeatable). With --gap-close
                    every open WebSocket is also dropped abruptly when the head reaches FROM.
  --corrupt P       choose round(P * N) of the N logs, with --seed, and in each WebSocket notification of a chosen
                    log change either proposalId (topic 2) or data (the bytes payload) to a different value. A log
                    inside a gap is dropped, not corrupted. A subscription filter is matched against the true log.

Records, written to --out-dir
  replay_events.csv  one row per log, when the head passed its block: seq, blockNumber, logIndex, transactionHash,
                     action (emitted | dropped | corrupted), field_changed, original_value, sent_value,
                     head_passed_unix / head_passed_utc (the instant the head reached the block: eth_blockNumber
                     reports it from then on; the reference for recovery time), emitted_unix (when the
                     notification was queued; later than head_passed by the scheduling delay), subscribers (how
                     many subscriptions it was queued for). original_value and sent_value are the proposalId in
                     decimal, or the bytes payload as hex.
  replay_run.json    settings, seed, fault plan summary, clock start and end, file fingerprints, versions.

Usage:
    python3 replay/server.py --port 8545 --rate 10 --out-dir replay-run
    python3 replay/server.py --rate 1000 --seed 7 --corrupt 0.05 --gap 8990000:8991000 --gap-close --out-dir run1
"""
from __future__ import annotations

import argparse
import asyncio
import bisect
import csv
import datetime as dt
import functools
import hashlib
import http
import json
import os
import platform
import random
import re
import signal
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import websockets
from websockets.legacy.http import read_headers, read_line
from websockets.legacy.server import WebSocketServerProtocol

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_JSONL = os.path.join(ROOT, "ground-truth", "sepolia_0x5202_8982308_9010600.jsonl")
CONTRACT = "0x5202ca1edcbb5a8869d27ae02b5ec41f7f37facf"
CHAIN_ID = 11155111
START_BLOCK = 8982308
END_BLOCK = 9010600
FREE_TIER_RANGE = 10
VERSION = "1"
MAX_BODY = 1 << 20

ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{40}")
HASH_RE = re.compile(r"0x[0-9a-fA-F]{64}")
QUANTITY_RE = re.compile(r"0x[0-9a-fA-F]+")
TAGS = {"latest": None, "pending": None, "safe": None, "finalized": None, "earliest": 0}

EVENT_COLUMNS = ["seq", "blockNumber", "logIndex", "transactionHash", "action", "field_changed", "original_value",
                 "sent_value", "head_passed_unix", "head_passed_utc", "emitted_unix", "subscribers"]


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None, http_status: int = 200):
        super().__init__(message)
        self.code, self.message, self.data, self.http_status = code, message, data, http_status

    def as_dict(self) -> Dict[str, Any]:
        err = {"code": self.code, "message": self.message}
        if self.data is not None:
            err["data"] = self.data
        return err


def utc(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def dumps(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"))


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_logs(path: str) -> List[Dict[str, Any]]:
    with open(path, encoding="utf-8") as fh:
        logs = [json.loads(line) for line in fh if line.strip()]
    keys = [(r["blockNumber"], r["logIndex"]) for r in logs]
    if keys != sorted(keys) or len(set(keys)) != len(keys):
        raise ValueError("%s must be sorted by (blockNumber, logIndex) without duplicates" % path)
    return logs


def rpc_log(rec: Dict[str, Any], address: str) -> Dict[str, Any]:
    """A ground-truth record in the shape eth_getLogs returns it."""
    return {"address": address, "blockHash": rec["blockHash"], "blockNumber": hex(rec["blockNumber"]),
            "data": rec["data"], "logIndex": hex(rec["logIndex"]), "removed": False,
            "topics": list(rec["topics"]), "transactionHash": rec["transactionHash"]}


# --- filters -----------------------------------------------------------------------------------------------------

class LogFilter:
    """address and topics of eth_getLogs / eth_subscribe("logs"), compared in lower case."""

    def __init__(self, addresses: Optional[frozenset], topics: List[Optional[frozenset]]):
        self.addresses, self.topics = addresses, topics

    def matches(self, address: str, topics: List[str]) -> bool:
        if self.addresses is not None and address.lower() not in self.addresses:
            return False
        for i, wanted in enumerate(self.topics):
            if wanted is None:
                continue
            if i >= len(topics) or topics[i].lower() not in wanted:
                return False
        return True


def parse_filter(obj: Dict[str, Any]) -> LogFilter:
    def bad(detail: str) -> RpcError:
        return RpcError(-32602, "Invalid params", detail)

    addr = obj.get("address")
    addresses = None
    if addr is not None:
        items = addr if isinstance(addr, list) else [addr]
        if not all(isinstance(a, str) and ADDRESS_RE.fullmatch(a) for a in items):
            raise bad("Invalid variadic value or array type: address must be a 20-byte hex string or a list of them")
        addresses = frozenset(a.lower() for a in items)
    topics: List[Optional[frozenset]] = []
    raw = obj.get("topics")
    if raw is not None:
        if not isinstance(raw, list):
            raise bad("topics must be an array")
        for t in raw:
            if t is None or t == []:
                topics.append(None)
                continue
            items = t if isinstance(t, list) else [t]
            if not all(isinstance(x, str) and HASH_RE.fullmatch(x) for x in items):
                raise bad("each topic must be null, a 32-byte hex string or a list of them")
            topics.append(frozenset(x.lower() for x in items))
    return LogFilter(addresses, topics)


# --- fault plan --------------------------------------------------------------------------------------------------

def parse_gap(text: str) -> Tuple[int, int]:
    m = re.fullmatch(r"(\d+):(\d+)", text)
    if not m or int(m.group(1)) > int(m.group(2)):
        raise ValueError("--gap must be FROM:TO with FROM <= TO, got %r" % text)
    return int(m.group(1)), int(m.group(2))


def in_gaps(block: int, gaps: List[Tuple[int, int]]) -> bool:
    return any(lo <= block <= hi for lo, hi in gaps)


def payload_span(data_hex: str) -> Tuple[int, int]:
    """Character range of the bytes payload inside the ABI-encoded data of ProposalAdded(..., bytes)."""
    d = data_hex[2:]
    length = int(d[64:128], 16)
    return 2 + 128, 2 + 128 + 2 * length


def plan_faults(logs: List[Dict[str, Any]], address: str, seed: int, corrupt: float,
                gaps: List[Tuple[int, int]]) -> List[Dict[str, Any]]:
    """One entry per log: action, field, original, sent, and the log as it is sent over WebSocket (JSON text).

    The corrupted set and its changes come from random.Random(seed) alone: round(corrupt * N) indexes are drawn first,
    then the field and the new value for each in ascending order. Gaps are applied afterwards, so the draws, and
    therefore the plan, do not depend on them."""
    n = len(logs)
    rng = random.Random(seed)
    chosen = sorted(rng.sample(range(n), int(round(corrupt * n)))) if corrupt > 0 else []
    changes: Dict[int, Dict[str, Any]] = {}
    for i in chosen:
        rec = logs[i]
        lo, hi = payload_span(rec["data"])
        field = rng.choice(("proposalId", "data"))
        if field == "data" and hi == lo:
            field = "proposalId"                      # nothing to change in an empty payload
        if field == "proposalId":
            original = int(rec["topics"][2], 16)
            sent = (original + 1 + rng.randrange(1_000_000)) % (1 << 256)
            topics = list(rec["topics"])
            topics[2] = "0x%064x" % sent
            changes[i] = {"field": field, "original": str(original), "sent": str(sent), "topics": topics}
        else:
            old = rec["data"][lo:hi]
            new = old
            while new == old:
                new = bytes(rng.getrandbits(8) for _ in range((hi - lo) // 2)).hex()
            changes[i] = {"field": field, "original": "0x" + old, "sent": "0x" + new,
                          "data": rec["data"][:lo] + new + rec["data"][hi:]}
    plan = []
    for i, rec in enumerate(logs):
        true_log = rpc_log(rec, address)
        entry = {"action": "emitted", "field": "", "original": "", "sent": "", "true_json": dumps(true_log),
                 "chosen": i in changes}
        entry["json"] = entry["true_json"]
        if in_gaps(rec["blockNumber"], gaps):
            entry["action"] = "dropped"
        elif i in changes:
            ch = changes[i]
            sent_log = dict(true_log)
            if ch["field"] == "proposalId":
                sent_log["topics"] = ch["topics"]
            else:
                sent_log["data"] = ch["data"]
            entry.update(action="corrupted", field=ch["field"], original=ch["original"], sent=ch["sent"],
                         json=dumps(sent_log))
        plan.append(entry)
    return plan


# --- clock -------------------------------------------------------------------------------------------------------

class Clock:
    def __init__(self, start_block: int, end_block: int, rate: float, mono=time.monotonic, wall=time.time):
        if rate <= 0:
            raise ValueError("rate must be positive")
        self.start_block, self.end_block, self.rate, self.mono, self.wall = start_block, end_block, rate, mono, wall
        self.t0: Optional[float] = None
        self.w0: Optional[float] = None

    @property
    def started(self) -> bool:
        return self.t0 is not None

    def start(self) -> bool:
        if self.t0 is not None:
            return False
        self.t0, self.w0 = self.mono(), self.wall()
        return True

    def head(self) -> int:
        if self.t0 is None:
            return self.start_block
        return min(self.end_block, self.start_block + int((self.mono() - self.t0) * self.rate))

    def due_mono(self, block: int) -> float:
        return self.t0 + (block - self.start_block) / self.rate

    def due_wall(self, block: int) -> float:
        return self.w0 + (block - self.start_block) / self.rate


# --- server ------------------------------------------------------------------------------------------------------

ABORT = object()        # queue marker: drop the socket after the messages queued before it


class Conn:
    def __init__(self, ws):
        self.ws = ws
        self.queue: "asyncio.Queue[Any]" = asyncio.Queue()
        self.subs: List[str] = []


class ReplayProtocol(WebSocketServerProtocol):
    """WebSocket protocol that also answers plain HTTP POST requests (JSON-RPC over HTTP) on the same port."""

    def __init__(self, *args, app: "ReplayServer", **kwargs):
        super().__init__(*args, **kwargs)
        self.app = app
        self.http_method = "GET"

    async def read_http_request(self):
        # The stock reader accepts GET only; JSON-RPC over HTTP needs POST. The body stays in self.reader.
        request_line = await read_line(self.reader)
        try:
            method, raw_path, _version = request_line.split(b" ", 2)
        except ValueError:
            raise websockets.exceptions.InvalidMessage("did not receive a valid HTTP request")
        headers = await read_headers(self.reader)
        self.http_method = method.decode("ascii", "replace").upper()
        self.path = raw_path.decode("ascii", "surrogateescape")
        self.request_headers = headers
        return self.path, headers

    async def process_request(self, path, request_headers):
        if self.http_method == "GET" and request_headers.get("Upgrade", "").lower() == "websocket":
            return None
        json_headers = [("Content-Type", "application/json")]
        if self.http_method == "POST":
            if "Transfer-Encoding" in request_headers or "Content-Length" not in request_headers:
                return http.HTTPStatus.LENGTH_REQUIRED, [], b"Content-Length is required\n"
            try:
                length = int(request_headers["Content-Length"])
            except ValueError:
                return http.HTTPStatus.BAD_REQUEST, [], b"bad Content-Length\n"
            if length < 0 or length > MAX_BODY:
                return http.HTTPStatus.REQUEST_ENTITY_TOO_LARGE, [], b"request body too large\n"
            if request_headers.get("Expect", "").lower() == "100-continue":
                self.transport.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            body = await self.reader.readexactly(length)
            status, payload = self.app.handle_http(body)
            return http.HTTPStatus(status), json_headers, payload
        if self.http_method == "OPTIONS":
            return http.HTTPStatus.NO_CONTENT, [], b""
        return (http.HTTPStatus.OK, [("Content-Type", "text/plain")],
                b"JSON-RPC replay server: POST a JSON-RPC request, or connect with a WebSocket\n")


class ReplayServer:
    def __init__(self, logs: List[Dict[str, Any]], *, address: str = CONTRACT, rate: float = 10.0,
                 start_block: int = START_BLOCK, end_block: int = END_BLOCK, seed: int = 0,
                 gaps: Optional[List[Tuple[int, int]]] = None, gap_close: bool = False, corrupt: float = 0.0,
                 out_dir: Optional[str] = None, start_delay: float = 0.0, start_on_subscribe: bool = False,
                 jsonl_path: Optional[str] = None, mono=time.monotonic, wall=time.time):
        if not 0.0 <= corrupt <= 1.0:
            raise ValueError("--corrupt must be between 0 and 1")
        gaps = list(gaps or [])
        for lo, hi in gaps:
            if lo < start_block or hi > end_block:
                raise ValueError("gap %d:%d lies outside %d..%d" % (lo, hi, start_block, end_block))
        if any(not start_block <= r["blockNumber"] <= end_block for r in logs):
            raise ValueError("a log lies outside %d..%d" % (start_block, end_block))
        self.logs, self.address = logs, address.lower()
        self.start_block, self.end_block, self.rate = start_block, end_block, rate
        self.seed, self.gaps, self.gap_close, self.corrupt = seed, gaps, gap_close, corrupt
        self.out_dir, self.start_delay, self.start_on_subscribe = out_dir, start_delay, start_on_subscribe
        self.jsonl_path = jsonl_path
        self.clock = Clock(start_block, end_block, rate, mono, wall)
        self.blocks = [r["blockNumber"] for r in logs]
        self.rpc_logs = [rpc_log(r, self.address) for r in logs]
        self.plan = plan_faults(logs, self.address, seed, corrupt, gaps)
        # (block, order, kind, index): gap starts come before the logs of their block, the end after all logs.
        timeline = [(r["blockNumber"], 1, "log", i) for i, r in enumerate(logs)]
        if gap_close:
            timeline += [(lo, 0, "gap", k) for k, (lo, _hi) in enumerate(gaps)]
        timeline.append((end_block, 2, "end", 0))
        self.timeline = sorted(timeline)
        self.conns: set = set()
        self.subs: Dict[str, Tuple[Conn, LogFilter]] = {}
        self.sub_counter = 0
        self.stats = {"emitted": 0, "dropped": 0, "corrupted": 0, "notifications_queued": 0}
        self.gap_events: List[Dict[str, Any]] = []
        self.status = "created"
        self.finished_wall: Optional[float] = None
        self._csv_file = None
        self._csv = None
        self._server = None
        self._task: Optional[asyncio.Task] = None
        self._started: Optional[asyncio.Event] = None
        self.done: Optional[asyncio.Event] = None
        self.port: Optional[int] = None

    # lifecycle
    async def start(self, host: str = "127.0.0.1", port: int = 0) -> int:
        self._started, self.done = asyncio.Event(), asyncio.Event()
        if self.out_dir:
            os.makedirs(self.out_dir, exist_ok=True)
            self._csv_file = open(os.path.join(self.out_dir, "replay_events.csv"), "w", newline="", encoding="utf-8")
            self._csv = csv.writer(self._csv_file)
            self._csv.writerow(EVENT_COLUMNS)
            self._csv_file.flush()
        self._server = await websockets.legacy.server.serve(
            self._ws_handler, host, port, create_protocol=functools.partial(ReplayProtocol, app=self),
            max_size=1 << 20, ping_interval=None)
        self.port = self._server.sockets[0].getsockname()[1]
        self.status = "waiting"
        self._write_run_json()
        self._task = asyncio.ensure_future(self._run())
        if not self.start_on_subscribe:
            if self.start_delay > 0:
                asyncio.get_event_loop().call_later(self.start_delay, self._start_clock)
            else:
                self._start_clock()
        return self.port

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        if self.status not in ("finished",):
            self._finish("interrupted")

    def _start_clock(self) -> None:
        if self.clock.start():
            self.status = "running"
            self._started.set()
            self._write_run_json()

    # replay
    async def _run(self) -> None:
        await self._started.wait()
        i, tl = 0, self.timeline
        while i < len(tl):
            head = self.clock.head()
            while i < len(tl) and tl[i][0] <= head:
                self._dispatch(tl[i])
                i += 1
            if i < len(tl):
                delay = self.clock.due_mono(tl[i][0]) - self.clock.mono()
                await asyncio.sleep(delay if delay > 0 else 0)
        self._finish("finished")

    def _dispatch(self, item: Tuple[int, int, str, int]) -> None:
        block, _order, kind, idx = item
        if kind == "gap":
            if self.gap_close:
                closed = 0
                for conn in list(self.conns):
                    # Notifications queued before the gap are still sent; the socket is then dropped abruptly.
                    for sub_id in conn.subs:
                        self.subs.pop(sub_id, None)
                    conn.subs = []
                    conn.queue.put_nowait(ABORT)
                    closed += 1
                self.gap_events.append({"gap": "%d:%d" % self.gaps[idx], "closed_sockets": closed,
                                        "head_passed_unix": self.clock.due_wall(block), "closed_unix": self.clock.wall()})
            return
        if kind == "end":
            return
        entry, rec = self.plan[idx], self.logs[idx]
        queued = 0
        if entry["action"] != "dropped":
            msg_tail = entry["json"]
            for sub_id, (conn, flt) in list(self.subs.items()):
                if flt.matches(self.address, rec["topics"]):
                    conn.queue.put_nowait('{"jsonrpc":"2.0","method":"eth_subscription","params":{"subscription":"%s",'
                                          '"result":%s}}' % (sub_id, msg_tail))
                    queued += 1
        self.stats[entry["action"]] += 1
        self.stats["notifications_queued"] += queued
        passed = self.clock.due_wall(block)
        if self._csv:
            self._csv.writerow([idx, rec["blockNumber"], rec["logIndex"], rec["transactionHash"], entry["action"],
                                entry["field"], entry["original"], entry["sent"], "%.6f" % passed, utc(passed),
                                "%.6f" % self.clock.wall(), queued])
            self._csv_file.flush()

    def _finish(self, status: str) -> None:
        self.status = status
        self.finished_wall = self.clock.wall()
        if self._csv_file:
            self._csv_file.close()
            self._csv_file = None
        self._write_run_json()
        if self.done is not None:
            self.done.set()

    def _write_run_json(self) -> None:
        if not self.out_dir:
            return
        planned = self.plan
        info = {
            "server": "replay/server.py v" + VERSION,
            "status": self.status,
            "contract": self.address,
            "chain_id": CHAIN_ID,
            "ground_truth_file": os.path.basename(self.jsonl_path) if self.jsonl_path else None,
            "ground_truth_sha256": sha256_file(self.jsonl_path) if self.jsonl_path else None,
            "logs": len(self.logs),
            "start_block": self.start_block,
            "end_block": self.end_block,
            "rate_blocks_per_second": self.rate,
            "start_delay_s": self.start_delay,
            "start_on_subscribe": self.start_on_subscribe,
            "seed": self.seed,
            "gaps": ["%d:%d" % g for g in self.gaps],
            "gap_close": self.gap_close,
            "corrupt_fraction": self.corrupt,
            "corrupt_chosen": sum(1 for p in planned if p["chosen"]),
            "planned_dropped": sum(1 for p in planned if p["action"] == "dropped"),
            "planned_corrupted": sum(1 for p in planned if p["action"] == "corrupted"),
            "planned_corrupted_by_field": {f: sum(1 for p in planned if p["action"] == "corrupted" and p["field"] == f)
                                           for f in ("proposalId", "data")},
            "dispatched": dict(self.stats),
            "gap_close_events": self.gap_events,
            "clock_started_unix": self.clock.w0,
            "clock_started_utc": utc(self.clock.w0) if self.clock.w0 else None,
            "replay_end_head_passed_unix": self.clock.due_wall(self.end_block) if self.clock.w0 else None,
            "finished_unix": self.finished_wall,
            "finished_utc": utc(self.finished_wall) if self.finished_wall else None,
            "python": platform.python_version(),
            "websockets": websockets.__version__,
            "script_sha256": sha256_file(os.path.abspath(__file__)),
        }
        events = os.path.join(self.out_dir, "replay_events.csv")
        if self.status in ("finished", "interrupted") and os.path.exists(events):
            info["replay_events_csv_sha256"] = sha256_file(events)
        with open(os.path.join(self.out_dir, "replay_run.json"), "w", encoding="utf-8", newline="\n") as fh:
            json.dump(info, fh, indent=2, sort_keys=True)
            fh.write("\n")

    # JSON-RPC
    def handle_http(self, body: bytes) -> Tuple[int, bytes]:
        text, status = self.handle_text(body.decode("utf-8", "replace"), None)
        return status, (text or "").encode("utf-8")

    def handle_text(self, text: str, conn: Optional[Conn]) -> Tuple[Optional[str], int]:
        """Process one JSON-RPC message or batch; returns (response text or None, HTTP status)."""
        try:
            req = json.loads(text)
        except ValueError:
            return dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}), 400
        if isinstance(req, list):
            if not req:
                return dumps({"jsonrpc": "2.0", "id": None,
                              "error": {"code": -32600, "message": "Invalid request"}}), 400
            out = [r for r in (self._one(item, conn)[0] for item in req) if r is not None]
            return (dumps(out) if out else None), 200
        resp, status = self._one(req, conn)
        return (dumps(resp) if resp is not None else None), status

    def _one(self, req: Any, conn: Optional[Conn]) -> Tuple[Optional[Dict[str, Any]], int]:
        if not isinstance(req, dict) or not isinstance(req.get("method"), str):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}, 400
        has_id = "id" in req
        rid = req.get("id")
        try:
            params = req.get("params", [])
            if params is None:
                params = []
            if not isinstance(params, list):
                raise RpcError(-32602, "Invalid params", "params must be an array")
            result = self._call(req["method"], params, conn)
        except RpcError as e:
            return ({"jsonrpc": "2.0", "id": rid, "error": e.as_dict()} if has_id else None), e.http_status
        return ({"jsonrpc": "2.0", "id": rid, "result": result} if has_id else None), 200

    def _call(self, method: str, params: List[Any], conn: Optional[Conn]) -> Any:
        if method == "eth_chainId":
            return hex(CHAIN_ID)
        if method == "net_version":
            return str(CHAIN_ID)
        if method == "web3_clientVersion":
            return "replay-server/%s python/%s" % (VERSION, platform.python_version())
        if method == "eth_blockNumber":
            return hex(self.clock.head())
        if method == "eth_getLogs":
            return self._get_logs(params)
        if method == "eth_subscribe":
            return self._subscribe(params, conn)
        if method == "eth_unsubscribe":
            if len(params) != 1 or not isinstance(params[0], str):
                raise RpcError(-32602, "Invalid params", "expected [subscriptionId]")
            sub = self.subs.get(params[0])
            if conn is None or sub is None or sub[0] is not conn:
                return False
            del self.subs[params[0]]
            conn.subs.remove(params[0])
            return True
        raise RpcError(-32600, "Unsupported method: %s on ETH_SEPOLIA" % method, http_status=400)

    def _block_arg(self, value: Any, name: str, head: int) -> int:
        if isinstance(value, str):
            if value in TAGS:
                return head if TAGS[value] is None else TAGS[value]
            if QUANTITY_RE.fullmatch(value):
                return int(value, 16)
        raise RpcError(-32602, "Invalid %s: %s" % (name, json.dumps(value)), http_status=400)

    def _get_logs(self, params: List[Any]) -> List[Dict[str, Any]]:
        if len(params) != 1 or not isinstance(params[0], dict):
            raise RpcError(-32602, "Invalid params", "expected one filter object")
        obj = params[0]
        flt = parse_filter(obj)
        head = self.clock.head()
        if obj.get("blockHash") is not None:
            if "fromBlock" in obj or "toBlock" in obj:
                raise RpcError(-32602, "cannot specify both BlockHash and FromBlock/ToBlock, choose one or the other")
            bh = obj["blockHash"]
            if not isinstance(bh, str) or not HASH_RE.fullmatch(bh):
                raise RpcError(-32602, "Invalid blockHash: %s" % json.dumps(bh), http_status=400)
            return [self.rpc_logs[i] for i, r in enumerate(self.logs)
                    if r["blockHash"] == bh.lower() and r["blockNumber"] <= head
                    and flt.matches(self.address, r["topics"])]
        lo = self._block_arg(obj.get("fromBlock", "latest"), "fromBlock", head)
        hi = self._block_arg(obj.get("toBlock", "latest"), "toBlock", head)
        if hi - lo + 1 > FREE_TIER_RANGE:
            raise RpcError(-32600, "Under the Free tier plan, you can make eth_getLogs requests with up to a %d block "
                           "range. Based on your parameters, this block range should work: [%s, %s]. Upgrade to PAYG "
                           "for expanded block range." % (FREE_TIER_RANGE, hex(lo), hex(lo + FREE_TIER_RANGE - 1)),
                           http_status=400)
        hi = min(hi, head)
        if lo > hi:
            return []
        a, b = bisect.bisect_left(self.blocks, lo), bisect.bisect_right(self.blocks, hi)
        return [self.rpc_logs[i] for i in range(a, b) if flt.matches(self.address, self.logs[i]["topics"])]

    def _subscribe(self, params: List[Any], conn: Optional[Conn]) -> str:
        if conn is None:
            raise RpcError(-32601, "Subscriptions require a WebSocket connection")
        if not params or params[0] != "logs":
            raise RpcError(-32602, "Invalid params", "only the \"logs\" subscription is supported")
        if len(params) > 2 or (len(params) == 2 and not isinstance(params[1], dict)):
            raise RpcError(-32602, "Invalid params", "expected [\"logs\", {address, topics}]")
        flt = parse_filter(params[1] if len(params) == 2 else {})
        self.sub_counter += 1
        sub_id = "0x%032x" % self.sub_counter
        self.subs[sub_id] = (conn, flt)
        conn.subs.append(sub_id)
        if self.start_on_subscribe:
            self._start_clock()
        return sub_id

    # WebSocket session
    async def _ws_handler(self, ws) -> None:
        conn = Conn(ws)
        self.conns.add(conn)
        writer = asyncio.ensure_future(self._writer(conn))
        try:
            async for message in ws:
                if isinstance(message, bytes):
                    message = message.decode("utf-8", "replace")
                reply, _status = self.handle_text(message, conn)
                if reply is not None:
                    conn.queue.put_nowait(reply)
        except websockets.ConnectionClosed:
            pass
        finally:
            for sub_id in conn.subs:
                self.subs.pop(sub_id, None)
            conn.subs = []
            self.conns.discard(conn)
            writer.cancel()

    @staticmethod
    async def _writer(conn: Conn) -> None:
        try:
            while True:
                msg = await conn.queue.get()
                if msg is ABORT:
                    for _ in range(100):               # let what was already written leave before the drop
                        if conn.ws.transport.get_write_buffer_size() == 0:
                            break
                        await asyncio.sleep(0.01)
                    conn.ws.transport.abort()
                    return
                await conn.ws.send(msg)
        except (websockets.ConnectionClosed, asyncio.CancelledError):
            pass


async def amain(args) -> int:
    logs = load_logs(args.jsonl)
    server = ReplayServer(logs, rate=args.rate, start_block=args.start_block, end_block=args.end_block,
                          seed=args.seed, gaps=[parse_gap(g) for g in args.gap], gap_close=args.gap_close,
                          corrupt=args.corrupt, out_dir=args.out_dir, start_delay=args.start_delay,
                          start_on_subscribe=args.start_on_subscribe, jsonl_path=args.jsonl)
    port = await server.start(args.host, args.port)
    stop = asyncio.Event()
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    print("replay server on %s:%d (HTTP and WebSocket): %d logs, blocks %d..%d at %g blocks/s, seed %d, "
          "%d planned dropped, %d planned corrupted%s" % (
              args.host, port, len(logs), args.start_block, args.end_block, args.rate, args.seed,
              sum(1 for p in server.plan if p["action"] == "dropped"),
              sum(1 for p in server.plan if p["action"] == "corrupted"),
              ", records in " + args.out_dir if args.out_dir else ", no --out-dir: nothing is recorded"),
          file=sys.stderr, flush=True)
    waiters = [asyncio.ensure_future(stop.wait()), asyncio.ensure_future(server.done.wait())]
    await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    if server.done.is_set() and not stop.is_set():
        print("replay finished: %s" % server.stats, file=sys.stderr, flush=True)
        if args.exit_after_end is not None:
            try:
                await asyncio.wait_for(stop.wait(), args.exit_after_end)
            except asyncio.TimeoutError:
                pass
        else:
            await stop.wait()
    for w in waiters:
        w.cancel()
    await server.stop()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--jsonl", default=DEFAULT_JSONL)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8545)
    ap.add_argument("--rate", type=float, default=10.0, help="blocks per second of the replay clock (default 10)")
    ap.add_argument("--start-block", type=int, default=START_BLOCK)
    ap.add_argument("--end-block", type=int, default=END_BLOCK)
    ap.add_argument("--start-delay", type=float, default=0.0, help="seconds to wait before the clock starts")
    ap.add_argument("--start-on-subscribe", action="store_true",
                    help="start the clock at the first logs subscription instead of at server start")
    ap.add_argument("--seed", type=int, default=0, help="seed of the fault plan (default 0)")
    ap.add_argument("--gap", action="append", default=[], metavar="FROM:TO",
                    help="drop WebSocket notifications for blocks FROM..TO (repeatable)")
    ap.add_argument("--gap-close", action="store_true", help="also drop every WebSocket when the head reaches FROM")
    ap.add_argument("--corrupt", type=float, default=0.0, metavar="P",
                    help="change proposalId or data in the WebSocket notification of a seeded fraction P of the logs")
    ap.add_argument("--out-dir", default=None, help="folder for replay_events.csv and replay_run.json")
    ap.add_argument("--exit-after-end", type=float, default=None, metavar="SECONDS",
                    help="exit this many seconds after the replay ends (default: keep serving until stopped)")
    args = ap.parse_args()
    try:
        [parse_gap(g) for g in args.gap]
        return asyncio.run(amain(args))
    except ValueError as e:
        ap.error(str(e))


if __name__ == "__main__":
    sys.exit(main())
