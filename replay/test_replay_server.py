#!/usr/bin/env python3
"""Tests for replay/server.py against the committed ground truth (real data, in-process server, real sockets).

    .venv/bin/python -I replay/test_replay_server.py        # needs websockets 13.1 (requirements.txt)

What is verified
  fidelity    eth_getLogs equals the ground truth for random ranges, filters, tags and blockHash, over HTTP and
              over WebSocket; only logs at or below the simulated head are visible
  limit       a range of 10 blocks passes, 11 blocks fail with Alchemy's free-tier error (code, HTTP status, text)
  clock       the head follows start + floor(t * rate), capped; the clock can start at the first subscription
  delivery    without faults a subscriber receives every log exactly once, in order, equal to the true log;
              filters and eth_unsubscribe work; replay_events.csv and replay_run.json agree with it
  gap         exactly the logs in the gap are dropped; --gap-close drops the socket; the dropped logs can be
              recovered with eth_getLogs and the union is the whole ground truth
  corruption  the corrupted set is the seeded one (round(P*N) logs), each notification differs from the true log in
              exactly the recorded field, all others are untouched, and eth_getLogs never changes; a gap wins
"""
import asyncio
import collections
import csv
import json
import os
import random
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import websockets  # noqa: E402

import server as rs  # noqa: E402

GT = rs.load_logs(rs.DEFAULT_JSONL)
N = len(GT)
CONTRACT = rs.CONTRACT
START, END = rs.START_BLOCK, rs.END_BLOCK
FAST = 1e9           # the whole replay takes a few milliseconds
REPLAY = 20000.0     # about 1.5 s for the whole range

FREE_TIER_MESSAGE = ("Under the Free tier plan, you can make eth_getLogs requests with up to a 10 block range. "
                     "Based on your parameters, this block range should work: [%s, %s]. "
                     "Upgrade to PAYG for expanded block range.")


def as_truth(log):
    """An eth_getLogs / notification log in the ground-truth shape; also checks the fields only the RPC adds."""
    assert log["address"] == CONTRACT and log["removed"] is False, log
    assert sorted(log) == ["address", "blockHash", "blockNumber", "data", "logIndex", "removed", "topics",
                           "transactionHash"], sorted(log)
    return {"blockNumber": int(log["blockNumber"], 16), "blockHash": log["blockHash"], "data": log["data"],
            "logIndex": int(log["logIndex"], 16), "topics": log["topics"], "transactionHash": log["transactionHash"]}


def key(rec):
    return rec["blockNumber"], rec["logIndex"]


def expected(lo, hi):
    return [r for r in GT if lo <= r["blockNumber"] <= hi]


def http_post(port, payload, raw=False):
    body = payload if raw else json.dumps(payload).encode()
    req = urllib.request.Request("http://127.0.0.1:%d/v2/anything" % port, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def getlogs_req(lo, hi, **extra):
    f = {"fromBlock": hex(lo) if isinstance(lo, int) else lo, "toBlock": hex(hi) if isinstance(hi, int) else hi}
    f.update(extra)
    return {"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs", "params": [f]}


class WsClient:
    """Minimal JSON-RPC over WebSocket client that keeps notifications apart from replies."""

    def __init__(self, ws):
        self.ws, self.notes, self._id = ws, [], 0

    @classmethod
    async def connect(cls, port):
        return cls(await websockets.connect("ws://127.0.0.1:%d" % port, ping_interval=None, max_size=None))

    async def call(self, method, params=None):
        self._id += 1
        rid = self._id
        await self.ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or []}))
        while True:
            msg = json.loads(await asyncio.wait_for(self.ws.recv(), 20))
            if msg.get("method") == "eth_subscription":
                self.notes.append(msg)
            elif msg.get("id") == rid:
                return msg

    async def drain(self, idle=0.3):
        """Collect notifications until none arrives for `idle` seconds or the socket closes."""
        try:
            while True:
                msg = json.loads(await asyncio.wait_for(self.ws.recv(), idle))
                if msg.get("method") == "eth_subscription":
                    self.notes.append(msg)
        except (asyncio.TimeoutError, websockets.ConnectionClosed):
            pass


class ServerTestCase(unittest.IsolatedAsyncioTestCase):
    async def serve(self, **kw):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        kw.setdefault("rate", FAST)
        kw.setdefault("out_dir", self.tmp.name)
        kw.setdefault("jsonl_path", rs.DEFAULT_JSONL)
        srv = rs.ReplayServer(GT, **kw)
        port = await srv.start("127.0.0.1", 0)
        self.addAsyncCleanup(srv.stop)
        return srv, port

    async def http(self, port, payload, raw=False):
        return await asyncio.get_event_loop().run_in_executor(None, http_post, port, payload, raw)

    def events(self):
        with open(os.path.join(self.tmp.name, "replay_events.csv"), newline="") as fh:
            return list(csv.DictReader(fh))

    def run_info(self):
        with open(os.path.join(self.tmp.name, "replay_run.json")) as fh:
            return json.load(fh)

    async def subscribe(self, port, flt=None):
        c = await WsClient.connect(port)
        self.addAsyncCleanup(c.ws.close)
        reply = await c.call("eth_subscribe", ["logs"] + ([flt] if flt is not None else []))
        self.assertIn("result", reply, reply)
        return c, reply["result"]

    async def collect_all(self, srv, client, expect, timeout=30):
        """Wait until the replay is done and `expect` notifications arrived (or the socket closed)."""
        await asyncio.wait_for(srv.done.wait(), timeout)
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout
        while len(client.notes) < expect and loop.time() < deadline:
            try:
                msg = json.loads(await asyncio.wait_for(client.ws.recv(), 2))
            except (asyncio.TimeoutError, websockets.ConnectionClosed):
                break
            if msg.get("method") == "eth_subscription":
                client.notes.append(msg)
        await client.drain(0.2)      # anything beyond `expect` would be a duplicate


class GroundTruthData(unittest.TestCase):
    def test_ground_truth_is_the_committed_set(self):
        self.assertEqual(N, 2693)
        self.assertEqual(len({key(r) for r in GT}), N)
        self.assertEqual(GT[0]["blockNumber"], 8982349)
        self.assertTrue(START <= GT[0]["blockNumber"] and GT[-1]["blockNumber"] <= END)


class ClockTest(unittest.TestCase):
    def test_head_follows_rate_and_is_capped(self):
        t = [100.0]
        clock = rs.Clock(START, END, 2.0, mono=lambda: t[0], wall=lambda: 5000.0 + t[0])
        self.assertEqual(clock.head(), START)               # not started
        t[0] = 200.0
        clock.start()
        self.assertEqual(clock.head(), START)
        t[0] = 203.4
        self.assertEqual(clock.head(), START + 6)           # floor(3.4 * 2)
        t[0] = 203.5
        self.assertEqual(clock.head(), START + 7)
        self.assertAlmostEqual(clock.due_mono(START + 7), 203.5)
        self.assertAlmostEqual(clock.due_wall(START + 7), 5000.0 + 203.5)
        t[0] = 1e9
        self.assertEqual(clock.head(), END)
        self.assertFalse(clock.start())                      # starts once

    def test_rate_must_be_positive(self):
        with self.assertRaises(ValueError):
            rs.Clock(START, END, 0)

    def test_visibility_follows_the_head_without_sockets(self):
        t = [0.0]
        srv = rs.ReplayServer(GT, rate=1.0, mono=lambda: t[0], wall=lambda: t[0])
        first = GT[0]["blockNumber"]
        call = lambda m, p=None: json.loads(srv.handle_text(json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": m, "params": p or []}), None)[0])
        self.assertEqual(call("eth_blockNumber")["result"], hex(START))
        srv.clock.start()
        t[0] = first - START - 1
        self.assertEqual(int(call("eth_blockNumber")["result"], 16), first - 1)
        window = [{"fromBlock": hex(first - 3), "toBlock": hex(first + 6)}]
        self.assertEqual(call("eth_getLogs", window)["result"], [])      # the log is ahead of the head
        t[0] = first - START
        self.assertEqual([as_truth(x) for x in call("eth_getLogs", window)["result"]], expected(first - 3, first + 6))
        self.assertEqual(len(call("eth_getLogs", window)["result"]), 1)

    def test_plan_rejects_bad_settings(self):
        with self.assertRaises(ValueError):
            rs.ReplayServer(GT, corrupt=1.5)
        with self.assertRaises(ValueError):
            rs.ReplayServer(GT, gaps=[(START - 1, START + 5)])
        with self.assertRaises(ValueError):
            rs.parse_gap("9:3")
        self.assertEqual(rs.parse_gap("8990000:8991000"), (8990000, 8991000))


class GetLogsFidelity(ServerTestCase):
    async def asyncSetUp(self):
        self.srv, self.port = await self.serve()
        await asyncio.wait_for(self.srv.done.wait(), 10)
        self.ws = await WsClient.connect(self.port)
        self.addAsyncCleanup(self.ws.ws.close)

    async def both(self, req):
        status, http_resp = await self.http(self.port, req)
        ws_resp = await self.ws.call(req["method"], req["params"])
        ws_resp.pop("id")
        http_resp.pop("id")
        self.assertEqual(http_resp, ws_resp)
        return status, http_resp

    async def test_chain_id_block_number_and_misc_methods(self):
        _, r = await self.both({"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []})
        self.assertEqual(r["result"], "0xaa36a7")
        self.assertEqual(int("0xaa36a7", 16), 11155111)
        _, r = await self.both({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []})
        self.assertEqual(r["result"], hex(END))
        _, r = await self.both({"jsonrpc": "2.0", "id": 1, "method": "net_version", "params": []})
        self.assertEqual(r["result"], "11155111")

    async def test_random_ranges_match_the_ground_truth(self):
        rng = random.Random(20261128)
        blocks = [r["blockNumber"] for r in GT]
        with_logs = without = 0
        for i in range(400):
            span = rng.randint(1, 10)
            if i % 4 == 0:
                lo = rng.randint(START - 5, END + 5)                 # anywhere, mostly empty
            else:
                lo = rng.choice(blocks) - rng.randint(0, span - 1)   # a window that contains a log
            hi = lo + span - 1
            _, resp = await self.both(getlogs_req(lo, hi, address=CONTRACT))
            got = [as_truth(x) for x in resp["result"]]
            self.assertEqual(got, expected(lo, min(hi, END)), (lo, hi))
            with_logs += bool(got)
            without += not got
        self.assertGreater(with_logs, 100)
        self.assertGreater(without, 20)

    async def test_every_log_is_served_exactly_once_by_consecutive_windows(self):
        got = []
        for lo in range(GT[0]["blockNumber"], GT[-1]["blockNumber"] + 1, 10):
            r = await self.ws.call("eth_getLogs", [{"fromBlock": hex(lo), "toBlock": hex(lo + 9), "address": CONTRACT}])
            got += [as_truth(x) for x in r["result"]]
        self.assertEqual(got, GT)

    async def test_address_and_topic_filters(self):
        rec = GT[100]
        lo, hi = rec["blockNumber"] - 4, rec["blockNumber"] + 5
        window = expected(lo, hi)
        t0, t1, t2 = rec["topics"][:3]

        async def q(**f):
            r = await self.ws.call("eth_getLogs", [dict(fromBlock=hex(lo), toBlock=hex(hi), **f)])
            self.assertIn("result", r, r)
            return [as_truth(x) for x in r["result"]]

        self.assertEqual(await q(), window)
        self.assertEqual(await q(address=CONTRACT.upper().replace("0X", "0x")), window)
        self.assertEqual(await q(address=["0x" + "11" * 20, CONTRACT]), window)
        self.assertEqual(await q(address="0x" + "11" * 20), [])
        self.assertEqual(await q(topics=[t0]), window)
        self.assertEqual(await q(topics=[[t0, "0x" + "22" * 32]]), window)
        self.assertEqual(await q(topics=[None, t1, t2]), [r for r in window if r["topics"][1:3] == [t1, t2]])
        self.assertIn(rec, await q(topics=[None, None, t2]))
        self.assertEqual(await q(topics=["0x" + "22" * 32]), [])
        self.assertEqual(await q(topics=[t0, None, "0x" + "%064x" % 99999999]), [])
        self.assertEqual(await q(topics=[t0, None, None, "0x" + "33" * 32]), [])    # a position the log lacks

    async def test_tags_block_hash_and_reversed_ranges(self):
        r = await self.ws.call("eth_getLogs", [{"fromBlock": "latest", "toBlock": "latest"}])
        self.assertEqual(r["result"], [])                        # no log in the last block of the range
        r = await self.ws.call("eth_getLogs", [{"fromBlock": hex(END - 9), "toBlock": "latest"}])
        self.assertEqual([as_truth(x) for x in r["result"]], expected(END - 9, END))
        r = await self.ws.call("eth_getLogs", [{"fromBlock": "earliest", "toBlock": "0x5"}])
        self.assertEqual(r["result"], [])
        rec = GT[5]
        r = await self.ws.call("eth_getLogs", [{"fromBlock": hex(rec["blockNumber"] + 5),
                                                "toBlock": hex(rec["blockNumber"])}])
        self.assertEqual(r["result"], [])                        # from > to is empty, as on Alchemy
        same_block = [x for x in GT if x["blockHash"] == rec["blockHash"]]
        r = await self.ws.call("eth_getLogs", [{"blockHash": rec["blockHash"]}])
        self.assertEqual([as_truth(x) for x in r["result"]], same_block)
        r = await self.ws.call("eth_getLogs", [{"blockHash": "0x" + "44" * 32}])
        self.assertEqual(r["result"], [])
        r = await self.ws.call("eth_getLogs", [{"blockHash": rec["blockHash"], "fromBlock": "0x1"}])
        self.assertEqual(r["error"]["code"], -32602)

    async def test_bad_parameters(self):
        status, r = await self.http(self.port, getlogs_req("zzz", "0x10"))
        self.assertEqual((status, r["error"]["code"], r["error"]["message"]), (400, -32602, 'Invalid fromBlock: "zzz"'))
        status, r = await self.http(self.port, getlogs_req(1, 2, address="0x123"))
        self.assertEqual(r["error"]["code"], -32602)
        status, r = await self.http(self.port, {"jsonrpc": "2.0", "id": 7, "method": "eth_nope", "params": []})
        self.assertEqual((status, r["error"]["code"], r["error"]["message"], r["id"]),
                         (400, -32600, "Unsupported method: eth_nope on ETH_SEPOLIA", 7))
        status, r = await self.http(self.port, b"{not json", raw=True)
        self.assertEqual((status, r["error"]["code"], r["id"]), (400, -32700, None))
        status, r = await self.http(self.port, {"jsonrpc": "2.0", "id": "abc", "method": "eth_chainId"})
        self.assertEqual((status, r["id"], r["result"]), (200, "abc", "0xaa36a7"))

    async def test_batch_over_http_and_websocket(self):
        batch = [{"jsonrpc": "2.0", "id": 1, "method": "eth_chainId"},
                 {"jsonrpc": "2.0", "id": 2, "method": "eth_blockNumber"}]
        status, r = await self.http(self.port, batch)
        self.assertEqual((status, [x["id"] for x in r], [x["result"] for x in r]), (200, [1, 2], ["0xaa36a7", hex(END)]))
        await self.ws.ws.send(json.dumps(batch))
        r = json.loads(await asyncio.wait_for(self.ws.ws.recv(), 5))
        self.assertEqual([x["result"] for x in r], ["0xaa36a7", hex(END)])

    async def test_subscribing_over_http_is_refused(self):
        status, r = await self.http(self.port, {"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe",
                                                "params": ["logs"]})
        self.assertEqual(r["error"]["code"], -32601)


class BlockRangeLimit(ServerTestCase):
    async def test_ten_blocks_pass_and_eleven_fail_with_the_alchemy_error(self):
        srv, port = await self.serve()
        await asyncio.wait_for(srv.done.wait(), 10)
        ws = await WsClient.connect(port)
        self.addAsyncCleanup(ws.ws.close)
        rec = GT[0]
        lo = rec["blockNumber"]
        for transport in ("http", "ws"):
            async def call(req):
                if transport == "http":
                    return await self.http(port, req)
                resp = await ws.call(req["method"], req["params"])
                return None, resp

            status, ok = await call(getlogs_req(lo, lo + 9, address=CONTRACT))        # 10 blocks
            self.assertEqual([as_truth(x) for x in ok["result"]], expected(lo, lo + 9))
            for hi in (lo + 10, lo + 11, lo + 1000, END):                              # 11 blocks and more
                status, bad = await call(getlogs_req(lo, hi, address=CONTRACT))
                self.assertEqual(bad["error"]["code"], -32600, (transport, hi))
                self.assertEqual(bad["error"]["message"], FREE_TIER_MESSAGE % (hex(lo), hex(lo + 9)))
                self.assertNotIn("result", bad)
                if transport == "http":
                    self.assertEqual(status, 400)
            status, bad = await call(getlogs_req(lo, "latest"))                         # latest resolves to the head
            self.assertEqual(bad["error"]["code"], -32600)
            status, bad = await call(getlogs_req(1, 20))                                # no address: same limit
            self.assertEqual(bad["error"]["message"], FREE_TIER_MESSAGE % ("0x1", "0xa"))
            status, ok = await call(getlogs_req(lo + 20, lo + 10))                      # reversed: empty, not an error
            self.assertEqual(ok["result"], [])
        # the error text Alchemy returned when it was probed, written out in full
        self.assertEqual(FREE_TIER_MESSAGE % ("0x890f4d", "0x890f56"),
                         "Under the Free tier plan, you can make eth_getLogs requests with up to a 10 block range. "
                         "Based on your parameters, this block range should work: [0x890f4d, 0x890f56]. "
                         "Upgrade to PAYG for expanded block range.")


class Delivery(ServerTestCase):
    async def test_start_on_subscribe_holds_the_clock_until_the_first_subscription(self):
        srv, port = await self.serve(rate=REPLAY, start_on_subscribe=True)
        await asyncio.sleep(0.3)
        self.assertFalse(srv.clock.started)
        status, r = await self.http(port, {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []})
        self.assertEqual(r["result"], hex(START))
        self.assertEqual(self.run_info()["status"], "waiting")
        c, _ = await self.subscribe(port)
        self.assertTrue(srv.clock.started)
        await self.collect_all(srv, c, N)

    async def test_start_delay(self):
        srv, port = await self.serve(rate=FAST, start_delay=0.5)
        await asyncio.sleep(0.2)
        self.assertFalse(srv.clock.started)
        await asyncio.wait_for(srv.done.wait(), 5)
        self.assertEqual(self.run_info()["status"], "finished")

    async def test_every_log_exactly_once_in_order_and_equal_to_the_truth(self):
        srv, port = await self.serve(rate=REPLAY, start_on_subscribe=True)
        c, sub_id = await self.subscribe(port, {"address": CONTRACT})
        self.assertRegex(sub_id, r"^0x[0-9a-f]{32}$")
        await self.collect_all(srv, c, N)
        self.assertEqual(len(c.notes), N)
        for note in c.notes:
            self.assertEqual((note["jsonrpc"], note["method"], note["params"]["subscription"]),
                             ("2.0", "eth_subscription", sub_id))
        got = [as_truth(n["params"]["result"]) for n in c.notes]
        self.assertEqual(got, GT)                                            # order and content
        self.assertTrue(all(v == 1 for v in collections.Counter(map(key, got)).values()))
        # the head ended at the end of the range
        r = await c.call("eth_blockNumber")
        self.assertEqual(r["result"], hex(END))
        # records
        rows = self.events()
        self.assertEqual(len(rows), N)
        self.assertEqual([int(x["seq"]) for x in rows], list(range(N)))
        self.assertEqual({x["action"] for x in rows}, {"emitted"})
        self.assertEqual({x["subscribers"] for x in rows}, {"1"})
        self.assertEqual([(int(x["blockNumber"]), int(x["logIndex"]), x["transactionHash"]) for x in rows],
                         [(r_["blockNumber"], r_["logIndex"], r_["transactionHash"]) for r_ in GT])
        info = self.run_info()
        self.assertEqual((info["status"], info["logs"], info["dispatched"]["emitted"]), ("finished", N, N))
        self.assertEqual(info["dispatched"]["notifications_queued"], N)
        passed = [float(x["head_passed_unix"]) for x in rows]
        self.assertEqual(passed, sorted(passed))
        for x in rows:                       # the head passed block b at start + (b - 8982308) / rate
            self.assertAlmostEqual(float(x["head_passed_unix"]),
                                   info["clock_started_unix"] + (int(x["blockNumber"]) - START) / REPLAY, places=5)
            self.assertGreaterEqual(float(x["emitted_unix"]), float(x["head_passed_unix"]) - 1e-6)
        self.assertEqual(len(info["ground_truth_sha256"]), 64)

    async def test_two_subscribers_each_get_every_log_and_filters_apply(self):
        pick = GT[1500]
        srv, port = await self.serve(rate=REPLAY, start_on_subscribe=True)
        a, _ = await self.subscribe(port)
        b, _ = await self.subscribe(port, {"address": CONTRACT, "topics": [None, None, pick["topics"][2]]})
        other, _ = await self.subscribe(port, {"address": "0x" + "11" * 20})
        await self.collect_all(srv, a, N)
        await b.drain(0.3)
        await other.drain(0.3)
        self.assertEqual([as_truth(n["params"]["result"]) for n in a.notes], GT)
        self.assertEqual([as_truth(n["params"]["result"]) for n in b.notes],
                         [r for r in GT if r["topics"][2] == pick["topics"][2]])
        self.assertIn(pick, [as_truth(n["params"]["result"]) for n in b.notes])
        self.assertEqual(other.notes, [])
        counts = collections.Counter(int(x["subscribers"]) for x in self.events())
        self.assertEqual(sum(counts.values()), N)                   # a: all of them, b: the matching ones
        self.assertEqual(set(counts), {1, 2})
        self.assertEqual(counts[2], len([r for r in GT if r["topics"][2] == pick["topics"][2]]))

    async def test_unsubscribe_stops_notifications(self):
        srv, port = await self.serve(rate=REPLAY, start_on_subscribe=True)
        c, sub_id = await self.subscribe(port)
        while len(c.notes) < 5:
            c.notes.append(json.loads(await asyncio.wait_for(c.ws.recv(), 10)))
        r = await c.call("eth_unsubscribe", [sub_id])
        self.assertIs(r["result"], True)
        seen = len(c.notes)
        self.assertIs((await c.call("eth_unsubscribe", [sub_id]))["result"], False)    # already gone
        self.assertIs((await c.call("eth_unsubscribe", ["0x" + "0" * 32]))["result"], False)
        c.notes.clear()
        await c.drain(0.5)
        self.assertEqual(c.notes, [], "notifications after eth_unsubscribe")
        self.assertGreater(seen, 4)
        # another connection cannot unsubscribe it
        c2, sub2 = await self.subscribe(port)
        other = await WsClient.connect(port)
        self.addAsyncCleanup(other.ws.close)
        self.assertIs((await other.call("eth_unsubscribe", [sub2]))["result"], False)
        self.assertIs((await c2.call("eth_unsubscribe", [sub2]))["result"], True)

    async def test_only_the_logs_subscription_is_supported(self):
        srv, port = await self.serve(rate=FAST, start_on_subscribe=True)
        c = await WsClient.connect(port)
        self.addAsyncCleanup(c.ws.close)
        r = await c.call("eth_subscribe", ["newHeads"])
        self.assertEqual(r["error"]["code"], -32602)
        self.assertFalse(srv.clock.started)


class Gap(ServerTestCase):
    def gap_bounds(self):
        lo, hi = GT[800]["blockNumber"], GT[1100]["blockNumber"]
        return lo, hi, [i for i, r in enumerate(GT) if lo <= r["blockNumber"] <= hi]

    async def test_gap_drops_exactly_the_logs_in_range(self):
        lo, hi, dropped = self.gap_bounds()
        self.assertGreater(len(dropped), 250)
        srv, port = await self.serve(rate=REPLAY, start_on_subscribe=True, gaps=[(lo, hi)], seed=3)
        c, _ = await self.subscribe(port)
        await self.collect_all(srv, c, N - len(dropped))
        gone = set(dropped)
        self.assertEqual([as_truth(n["params"]["result"]) for n in c.notes],
                         [r for i, r in enumerate(GT) if i not in gone])
        rows = self.events()
        self.assertEqual({int(x["seq"]) for x in rows if x["action"] == "dropped"}, gone)
        self.assertEqual(sum(1 for x in rows if x["action"] == "emitted"), N - len(gone))
        self.assertEqual({x["subscribers"] for x in rows if x["action"] == "dropped"}, {"0"})
        info = self.run_info()
        self.assertEqual(info["gaps"], ["%d:%d" % (lo, hi)])
        self.assertEqual((info["planned_dropped"], info["dispatched"]["dropped"]), (len(gone), len(gone)))
        # boundaries are inclusive: the first and last log of the gap are dropped, their neighbours are not
        self.assertEqual(rows[dropped[0]]["action"], "dropped")
        self.assertEqual(rows[dropped[-1]]["action"], "dropped")
        self.assertEqual(rows[dropped[0] - 1]["action"], "emitted")
        self.assertEqual(rows[dropped[-1] + 1]["action"], "emitted")
        # the truth is still served by eth_getLogs, window by window
        recovered = []
        for start in range(lo, hi + 1, 10):
            r = await c.call("eth_getLogs", [{"fromBlock": hex(start), "toBlock": hex(min(start + 9, hi)),
                                              "address": CONTRACT}])
            recovered += [as_truth(x) for x in r["result"]]
        self.assertEqual(recovered, [GT[i] for i in dropped])

    async def test_gap_close_drops_the_socket_and_recovery_completes_the_set(self):
        lo, hi, dropped = self.gap_bounds()
        before = [r for r in GT if r["blockNumber"] < lo]
        srv, port = await self.serve(rate=REPLAY, start_on_subscribe=True, gaps=[(lo, hi)], gap_close=True, seed=3)
        a, _ = await self.subscribe(port)
        await a.drain(2.0)                                       # returns when the socket is closed
        with self.assertRaises(websockets.ConnectionClosed):
            await asyncio.wait_for(a.ws.recv(), 2)
        self.assertEqual([as_truth(n["params"]["result"]) for n in a.notes], before)
        # a client that reconnects after the drop is notified of what comes after the gap and misses the gap
        await asyncio.wait_for(srv.done.wait(), 20)
        info = self.run_info()
        self.assertEqual(len(info["gap_close_events"]), 1)
        self.assertEqual(info["gap_close_events"][0]["gap"], "%d:%d" % (lo, hi))
        self.assertEqual(info["gap_close_events"][0]["closed_sockets"], 1)
        rows = self.events()
        self.assertEqual({int(x["seq"]) for x in rows if x["action"] == "dropped"}, set(dropped))
        after_gap = [x for x in rows if int(x["blockNumber"]) > hi]
        self.assertEqual({x["subscribers"] for x in after_gap}, {"0"})      # nobody was connected any more

    async def test_reconnect_during_the_gap_and_recover_with_get_logs(self):
        # An early gap that lasts 2.4 s at 500 blocks/s, so a client can reconnect while the head is inside it.
        lo = GT[5]["blockNumber"]
        hi = lo + 1200
        gap_logs = [r for r in GT if lo <= r["blockNumber"] <= hi]
        self.assertGreater(len(gap_logs), 10)
        srv, port = await self.serve(rate=500.0, start_on_subscribe=True, gaps=[(lo, hi)], gap_close=True, seed=3)
        a, _ = await self.subscribe(port)
        await a.drain(30)                                         # returns when the socket drops, at head == lo
        b, _ = await self.subscribe(port)                         # reconnect
        head = int((await b.call("eth_blockNumber"))["result"], 16)
        self.assertTrue(lo <= head < hi, "the reconnect must happen inside the gap (head %d)" % head)
        while not any(int(n["params"]["result"]["blockNumber"], 16) > hi for n in b.notes):
            b.notes.append(json.loads(await asyncio.wait_for(b.ws.recv(), 30)))
        # notifications arrive in block order, so every block below the newest one is complete
        cutoff = max(int(n["params"]["result"]["blockNumber"], 16) for n in b.notes) - 1
        self.assertGreaterEqual(cutoff, hi)
        got = {key(as_truth(n["params"]["result"])): as_truth(n["params"]["result"]) for n in a.notes + b.notes}
        # what the notifications missed lies inside the gap; the head has passed the gap, so eth_getLogs has it all
        missed = {key(r) for r in GT if r["blockNumber"] <= cutoff} - set(got)
        self.assertEqual(missed, {key(r) for r in gap_logs})
        for start in range(lo, hi + 1, 10):
            r = await b.call("eth_getLogs", [{"fromBlock": hex(start), "toBlock": hex(min(start + 9, hi)),
                                              "address": CONTRACT}])
            for x in r["result"]:
                got.setdefault(key(as_truth(x)), as_truth(x))
        self.assertEqual([got[k] for k in sorted(got) if k[0] <= cutoff], [r for r in GT if r["blockNumber"] <= cutoff])
        # the server's record agrees: the gap logs are dropped, the logs after it went to the reconnected client
        rows = self.events()
        self.assertEqual({int(x["seq"]) for x in rows if x["action"] == "dropped"},
                         {i for i, r in enumerate(GT) if lo <= r["blockNumber"] <= hi})
        after = [x for x in rows if hi < int(x["blockNumber"]) <= cutoff + 1]    # the block B saw first is included
        self.assertTrue(after and {x["subscribers"] for x in after} == {"1"})

    async def test_several_gaps(self):
        g1 = (GT[100]["blockNumber"], GT[120]["blockNumber"])
        g2 = (GT[2000]["blockNumber"], GT[2010]["blockNumber"])
        srv, port = await self.serve(rate=FAST, gaps=[g1, g2])
        await asyncio.wait_for(srv.done.wait(), 10)
        want = {i for i, r in enumerate(GT) if g1[0] <= r["blockNumber"] <= g1[1] or g2[0] <= r["blockNumber"] <= g2[1]}
        self.assertEqual({int(x["seq"]) for x in self.events() if x["action"] == "dropped"}, want)


class Corruption(ServerTestCase):
    P = 0.1

    async def run_corrupt(self, seed, **kw):
        srv, port = await self.serve(rate=REPLAY, start_on_subscribe=True, seed=seed, corrupt=self.P, **kw)
        c, _ = await self.subscribe(port)
        await self.collect_all(srv, c, N - kw.get("expect_missing", 0))
        return srv, port, c

    def diff_fields(self, sent, true):
        sent, true = as_truth(sent), dict(true)
        changed = [k for k in true if sent[k] != true[k] and k != "topics"]
        if sent["topics"] != true["topics"]:
            self.assertEqual(sent["topics"][:2], true["topics"][:2])
            self.assertEqual(len(sent["topics"]), len(true["topics"]))
            self.assertEqual([i for i, (a, b) in enumerate(zip(sent["topics"], true["topics"])) if a != b], [2])
            changed.append("proposalId")
        return changed

    async def test_corruption_hits_the_seeded_set_and_nothing_else(self):
        seed, k = 11, int(round(self.P * N))
        srv, port, c = await self.run_corrupt(seed)
        self.assertEqual(len(c.notes), N)
        rows = self.events()
        by_seq = {int(x["seq"]): x for x in rows}
        corrupted = sorted(i for i, x in by_seq.items() if x["action"] == "corrupted")
        self.assertEqual(len(corrupted), k)                               # round(P * N)
        self.assertEqual(k, 269)
        # the documented rule: the first draw of random.Random(seed) is the sample of round(P*N) indexes
        self.assertEqual(corrupted, sorted(random.Random(seed).sample(range(N), k)))
        notes = [n["params"]["result"] for n in c.notes]
        changed_fields = collections.Counter()
        for i, (note, true) in enumerate(zip(notes, GT)):
            fields = self.diff_fields(note, true)
            if i in set(corrupted):
                self.assertEqual(len(fields), 1, (i, fields))
                self.assertEqual(fields[0], by_seq[i]["field_changed"])
                self.assertIn(fields[0], ("proposalId", "data"))
                changed_fields[fields[0]] += 1
                if fields[0] == "proposalId":
                    self.assertEqual(by_seq[i]["original_value"], str(int(true["topics"][2], 16)))
                    self.assertEqual(by_seq[i]["sent_value"], str(int(note["topics"][2], 16)))
                    self.assertNotEqual(by_seq[i]["original_value"], by_seq[i]["sent_value"])
                else:
                    lo, hi = rs.payload_span(true["data"])
                    self.assertEqual(note["data"][:lo], true["data"][:lo])        # ABI header untouched
                    self.assertEqual(note["data"][hi:], true["data"][hi:])
                    self.assertEqual(len(note["data"]), len(true["data"]))
                    self.assertEqual(by_seq[i]["original_value"], "0x" + true["data"][lo:hi])
                    self.assertEqual(by_seq[i]["sent_value"], "0x" + note["data"][lo:hi])
                    self.assertNotEqual(note["data"], true["data"])
            else:
                self.assertEqual(fields, [], (i, fields))                          # untouched
                self.assertEqual(as_truth(note), true)
                self.assertEqual(by_seq[i]["action"], "emitted")
                self.assertEqual(by_seq[i]["field_changed"], "")
        self.assertGreater(changed_fields["proposalId"], 50)                       # both fields occur
        self.assertGreater(changed_fields["data"], 50)
        info = self.run_info()
        self.assertEqual((info["corrupt_chosen"], info["planned_corrupted"], info["dispatched"]["corrupted"]), (k, k, k))
        self.assertEqual(sum(info["planned_corrupted_by_field"].values()), k)
        self.assertEqual(info["seed"], seed)

    async def test_get_logs_never_serves_a_corrupted_log(self):
        srv, port, c = await self.run_corrupt(5)
        rows = self.events()
        corrupted = [int(x["seq"]) for x in rows if x["action"] == "corrupted"]
        self.assertEqual(len(corrupted), 269)
        for i in corrupted:
            b = GT[i]["blockNumber"]
            r = await c.call("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(b), "address": CONTRACT}])
            self.assertIn(GT[i], [as_truth(x) for x in r["result"]])
            self.assertEqual([as_truth(x) for x in r["result"]], expected(b, b))
        status, r = await self.http(port, getlogs_req(GT[corrupted[0]]["blockNumber"],
                                                      GT[corrupted[0]]["blockNumber"] + 9))
        self.assertEqual([as_truth(x) for x in r["result"]],
                         expected(GT[corrupted[0]]["blockNumber"], GT[corrupted[0]]["blockNumber"] + 9))

    async def test_same_seed_same_set_different_seed_different_set(self):
        def chosen(seed, p=0.1, gaps=()):
            plan = rs.plan_faults(GT, CONTRACT, seed, p, list(gaps))
            return [i for i, e in enumerate(plan) if e["action"] == "corrupted"], plan
        a, plan_a = chosen(7)
        b, plan_b = chosen(7)
        c, _ = chosen(8)
        self.assertEqual(a, b)
        self.assertEqual([(e["field"], e["original"], e["sent"], e["json"]) for e in plan_a],
                         [(e["field"], e["original"], e["sent"], e["json"]) for e in plan_b])
        self.assertNotEqual(a, c)
        self.assertEqual((len(a), len(c)), (269, 269))
        self.assertEqual(chosen(7, p=0.0)[0], [])
        self.assertEqual(len(chosen(7, p=1.0)[0]), N)
        # two live servers with the same seed produce the same records
        srv1, _ = await self.serve(rate=FAST, seed=7, corrupt=0.1)
        await asyncio.wait_for(srv1.done.wait(), 10)
        first = [(x["seq"], x["action"], x["field_changed"], x["original_value"], x["sent_value"])
                 for x in self.events()]
        srv2, _ = await self.serve(rate=FAST, seed=7, corrupt=0.1)
        await asyncio.wait_for(srv2.done.wait(), 10)
        second = [(x["seq"], x["action"], x["field_changed"], x["original_value"], x["sent_value"])
                  for x in self.events()]
        self.assertEqual(first, second)

    async def test_the_plan_does_not_depend_on_gaps_and_a_gap_wins_over_corruption(self):
        lo, hi = GT[800]["blockNumber"], GT[1100]["blockNumber"]
        free = rs.plan_faults(GT, CONTRACT, 9, 0.2, [])
        gapped = rs.plan_faults(GT, CONTRACT, 9, 0.2, [(lo, hi)])
        for i, (a, b) in enumerate(zip(free, gapped)):
            if lo <= GT[i]["blockNumber"] <= hi:
                self.assertEqual(b["action"], "dropped")
            else:
                self.assertEqual((a["action"], a["json"]), (b["action"], b["json"]))
        self.assertTrue(any(free[i]["action"] == "corrupted" and gapped[i]["action"] == "dropped" for i in range(N)))
        dropped = [i for i, r in enumerate(GT) if lo <= r["blockNumber"] <= hi]
        srv, port = await self.serve(rate=FAST, seed=9, corrupt=0.2, gaps=[(lo, hi)])
        await asyncio.wait_for(srv.done.wait(), 10)
        rows = self.events()
        self.assertEqual({int(x["seq"]) for x in rows if x["action"] == "dropped"}, set(dropped))
        self.assertEqual({int(x["seq"]) for x in rows if x["action"] == "corrupted"},
                         {i for i, e in enumerate(free) if e["action"] == "corrupted" and i not in set(dropped)})
        info = self.run_info()
        self.assertGreater(info["corrupt_chosen"], info["planned_corrupted"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
