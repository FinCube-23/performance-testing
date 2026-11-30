#!/usr/bin/env python3
"""Rate-limiting JSON-RPC proxy for the DORI canonical RPC (eth_getTransactionReceipt).

Wraps a real Ethereum RPC endpoint in a token bucket (N req/s, default 5) so that
the observer never sees an HTTP 429. Requests that arrive when no token is available
queue until one becomes available; queue_wait_ms_total counts that wait time separately
from the RPC latency (rpc_ms_total). Both are written to proxy_metrics.json at shutdown.

Usage (started by run_one.sh inside a Docker container on the FinCube compose network):
  canonical_proxy.py --port PORT [--rps N] [--out-dir DIR]

Environment:
  CANONICAL_TARGET_URL   the real Ethereum RPC URL (required; never logged)
  PROXY_RPS              req/s override (also settable with --rps)

The 429-retry loop acquires a fresh token for each attempt and waits RETRY_WAIT_S before
retrying, so back-pressure from Alchemy is absorbed without inflating queue_wait_ms_total
beyond the per-request token wait.

On SIGTERM: writes proxy_metrics.json to --out-dir, logs the snapshot and exits.
"""
import argparse
import http.server
import json
import logging
import os
import re
import signal
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.request

logger = logging.getLogger("proxy")

MAX_RETRIES = 5
RETRY_WAIT_S = 1.0


class TokenBucket:
    """Thread-safe token bucket."""
    def __init__(self, rate: float, capacity=None):  # capacity: float | None
        self.rate = rate
        self.capacity = float(capacity if capacity is not None else rate)
        self._tokens = self.capacity
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self) -> float:
        """Block until one token is available. Returns the wait in ms."""
        t0 = time.monotonic()
        while True:
            with self._lock:
                now = time.monotonic()
                self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate)
                self._last = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return (time.monotonic() - t0) * 1000.0
            time.sleep(0.01)


class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self.requests_total = 0
        self.alchemy_429_total = 0
        self.retries_total = 0
        self.queue_wait_ms_total = 0.0
        self.rpc_ms_total = 0.0
        self.rpc_ms_max = 0.0
        self.errors_total = 0

    def record_request(self, queue_wait_ms: float, rpc_ms: float) -> None:
        with self._lock:
            self.requests_total += 1
            self.queue_wait_ms_total += queue_wait_ms
            self.rpc_ms_total += rpc_ms
            if rpc_ms > self.rpc_ms_max:
                self.rpc_ms_max = rpc_ms

    def record_429(self) -> None:
        with self._lock:
            self.alchemy_429_total += 1

    def record_retry(self) -> None:
        with self._lock:
            self.retries_total += 1

    def record_error(self) -> None:
        with self._lock:
            self.errors_total += 1

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "requests_total": self.requests_total,
                "alchemy_429_total": self.alchemy_429_total,
                "retries_total": self.retries_total,
                "queue_wait_ms_total": round(self.queue_wait_ms_total, 1),
                "rpc_ms_total": round(self.rpc_ms_total, 1),
                "rpc_ms_max": round(self.rpc_ms_max, 1),
                "errors_total": self.errors_total,
            }


_bucket: TokenBucket = None  # type: ignore[assignment]
_metrics: Metrics = None  # type: ignore[assignment]
_target_url: str = ""


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # silence per-request access log to avoid leaking URLs in logs

    def do_GET(self):
        """Health check: returns 200 OK without touching the upstream."""
        body = b'{"status":"ok"}'
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        try:
            length = int(self.headers.get("content-length", 0))
            body = self.rfile.read(length) if length > 0 else b""
        except Exception:
            self.send_error(400, "bad request")
            return

        queue_wait_ms = _bucket.acquire()
        rpc_start = time.monotonic()
        response_body = None  # bytes | None
        status_code = 200

        for attempt in range(MAX_RETRIES):
            if attempt > 0:
                _metrics.record_retry()
                queue_wait_ms += _bucket.acquire()
                time.sleep(RETRY_WAIT_S * attempt)
            try:
                req = urllib.request.Request(
                    _target_url,
                    data=body,
                    headers={"content-type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=20) as resp:
                    response_body = resp.read()
                    status_code = resp.status
                break
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    _metrics.record_429()
                    if attempt < MAX_RETRIES - 1:
                        continue
                    response_body = e.read()
                    status_code = 429
                    break
                else:
                    _metrics.record_error()
                    try:
                        response_body = e.read()
                    except Exception:
                        response_body = b'{"error":"upstream http error"}'
                    status_code = e.code
                    break
            except Exception as exc:
                _metrics.record_error()
                logger.warning("proxy upstream error (attempt %d): %s", attempt + 1,
                               re.sub(r"https?://\S+", "<url>", str(exc))[:200])
                if attempt < MAX_RETRIES - 1:
                    continue
                self.send_error(502, "upstream error")
                rpc_ms = (time.monotonic() - rpc_start) * 1000.0
                _metrics.record_request(queue_wait_ms, rpc_ms)
                return

        rpc_ms = (time.monotonic() - rpc_start) * 1000.0
        _metrics.record_request(queue_wait_ms, rpc_ms)

        if response_body is None:
            self.send_error(502, "no response")
            return

        self.send_response(status_code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(response_body)))
        self.end_headers()
        self.wfile.write(response_body)


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    global _bucket, _metrics, _target_url

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--rps", type=float, default=5.0)
    ap.add_argument("--out-dir", default="/out")
    args = ap.parse_args()

    _target_url = os.environ.get("CANONICAL_TARGET_URL", "")
    if not _target_url:
        sys.exit("CANONICAL_TARGET_URL is not set")

    rps = float(os.environ.get("PROXY_RPS", str(args.rps)))
    _bucket = TokenBucket(rps, capacity=max(rps, 10.0))
    _metrics = Metrics()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        stream=sys.stdout)
    logger.info("canonical proxy starting: port=%d rps=%.1f max_retries=%d", args.port, rps, MAX_RETRIES)

    server = ThreadingHTTPServer(("0.0.0.0", args.port), ProxyHandler)
    shutdown_event = threading.Event()

    def handle_signal(sig, frame):
        logger.info("signal %d received; writing metrics and stopping", sig)
        shutdown_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    logger.info("canonical proxy ready on port %d", args.port)

    shutdown_event.wait()

    snap = _metrics.snapshot()
    out_path = os.path.join(args.out_dir, "proxy_metrics.json")
    try:
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(snap, fh, indent=2)
        logger.info("proxy metrics written: %s", json.dumps(snap))
    except OSError as exc:
        logger.error("could not write proxy metrics to %s: %s", out_path, exc)

    logger.info("canonical proxy stopped")


if __name__ == "__main__":
    main()
