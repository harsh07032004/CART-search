"""
Search latency and throughput while many people search at once. Starts the server of
the given backend, loads the demo catalogue and sends distinct queries (so the result
cache does not answer them). Needs MongoDB and Elasticsearch on localhost.

    python eval/reliability/load.py path/to/backend [--delay-ms 30] [--models]
"""

import argparse
import itertools
import json
import os
import random
import re
import statistics
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

parser = argparse.ArgumentParser()
parser.add_argument("backend")
parser.add_argument("--delay-ms", type=float, default=0, help="added to every call to the search engine")
parser.add_argument("--models", action="store_true", help="include vector search and the re-ranker")
parser.add_argument("--requests", type=int, default=600)
parser.add_argument("--concurrency", type=int, default=32)
args = parser.parse_args()

here, backend = Path(__file__).resolve().parent, Path(args.backend).resolve()
run = uuid.uuid4().hex[:8]
env = {**os.environ, "ES_INDEX": f"load-{run}", "MONGO_DB": f"load_{run}", "PYTHONUNBUFFERED": "1",
       "SEMANTIC_SEARCH": "1" if args.models else "0", "RERANK": "1" if args.models else "0"}
base = "http://127.0.0.1:8765"
processes = []

try:
    subprocess.run([sys.executable, "seed_fast.py"], cwd=backend, env=env, check=True, stdout=subprocess.DEVNULL)
    if args.delay_ms:
        processes.append(subprocess.Popen([sys.executable, str(here / "slow_link.py"), "9201", "9200", str(args.delay_ms)]))
        env["ES_HOST"] = "http://127.0.0.1:9201"
    processes.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--port", "8765", "--log-level", "warning"],
                                      cwd=backend, env=env, stdout=subprocess.DEVNULL))
    for _ in range(600):
        try:
            if requests.get(f"{base}/health", timeout=2).json()["nlp_ready"]:
                break
        except requests.RequestException:
            pass
        time.sleep(0.5)
    else:
        raise SystemExit("server did not become ready")

    words = [["", "red", "black", "blue", "white", "green"], ["nike", "adidas", "puma", "samsung", "sony", "levis", ""],
             ["shoes", "phone", "shirt", "jeans", "headphones", "watch", "jacket", "laptop"],
             ["", "for men", "for women", "under 3000", "under 20000", "on sale", "in stock"]]
    queries = [" ".join(w for w in combo if w) for combo in itertools.product(*words)]
    random.Random(7).shuffle(queries)
    queries = queries[: args.requests]

    local = threading.local()

    def timed(path, params=None):
        session = getattr(local, "session", None) or requests.Session()
        local.session = session
        start = time.perf_counter()
        ok = session.get(base + path, params=params, timeout=120).status_code == 200
        return (time.perf_counter() - start) * 1000, ok

    timed("/search/meta", {"q": "warm up"})
    health, done = [], threading.Event()

    def probe():  # a request that needs no database: does searching freeze it?
        while not done.is_set():
            health.append(timed("/health")[0])
            time.sleep(0.05)

    watcher = threading.Thread(target=probe)
    watcher.start()
    start = time.perf_counter()
    with ThreadPoolExecutor(args.concurrency) as pool:
        results = list(pool.map(lambda q: timed("/search/meta", {"q": q}), queries))
    seconds = time.perf_counter() - start
    done.set()
    watcher.join()

    def pct(values, p):
        return round(statistics.quantiles(values, n=100)[p - 1], 1)

    latency = [ms for ms, _ in results]

    def server_p95_ms():
        """p95 as the server itself recorded it (Prometheus histogram at /metrics); None on code without metrics."""
        try:
            reply = requests.get(base + "/metrics", timeout=10)
        except requests.RequestException:
            return None
        if reply.status_code != 200:
            return None
        found = {}
        for line in reply.text.splitlines():
            m = re.match(r'cart_http_request_seconds_bucket\{(.*)\} (\S+)$', line)
            if m:
                labels = dict(re.findall(r'(\w+)="([^"]*)"', m[1]))
                if labels.get("method") == "GET" and labels.get("route", "").startswith("/search"):
                    found.setdefault(labels["route"], []).append((float("inf") if labels["le"] == "+Inf" else float(labels["le"]), float(m[2])))
        if not found:
            print("no /search histogram in /metrics:", sorted({l.split("{")[0] for l in reply.text.splitlines() if not l.startswith("#")})[:8], file=sys.stderr)
            return None
        buckets = sorted(max(found.values(), key=lambda b: max(c for _, c in b)))
        target, below, count = 0.95 * buckets[-1][1], 0.0, 0.0
        for upper, total in buckets:
            if total >= target:  # linear inside the bucket, as Prometheus' histogram_quantile does
                return round((below + (upper - below) * (target - count) / max(total - count, 1)) * 1000, 1)
            below, count = upper, total

    print("RESULT " + json.dumps({
        "code": str(backend), "delay_ms": args.delay_ms, "models": args.models,
        "requests": len(results), "concurrency": args.concurrency, "errors": sum(not ok for _, ok in results),
        "requests_per_second": round(len(results) / seconds, 1),
        "p50_ms": pct(latency, 50), "p95_ms": pct(latency, 95), "server_p95_ms": server_p95_ms(), "health_p95_ms": pct(health, 95) if len(health) > 1 else None,
    }))
finally:
    for p in processes:
        p.terminate()
    subprocess.run([sys.executable, "-c",
                    "from app.db import es_client, mongo_client, settings as s;"
                    "es_client.indices.delete(index=s.ES_INDEX, ignore=[404]); mongo_client.drop_database(s.MONGO_DB)"],
                   cwd=backend, env={**env, "ES_HOST": os.environ.get("ES_HOST", "http://localhost:9200")})
