"""Prometheus metrics, exposed at GET /metrics.

Requests are counted and timed per route *pattern* (never the raw path, so ids do not create new
series). Three things are specific to this service: how long a request waited for a free model
slot, how many products are waiting to be repaired in the search index, and how many the
background reconciler fixed or could not fix.
"""
import time
from contextlib import contextmanager

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)

REQUESTS = Counter("cart_http_requests_total", "API requests", ["method", "route", "status"])
LATENCY = Histogram("cart_http_request_seconds", "API request latency", ["method", "route"], buckets=_BUCKETS)
ERRORS = Counter("cart_unhandled_errors_total", "Requests that ended in 503 (store outage) or 500 (bug)", ["kind"])
MODEL_WAIT = Histogram("cart_model_slot_wait_seconds", "Time spent waiting for a free model inference slot",
                       buckets=(0.001, 0.005, 0.025, 0.1, 0.25, 0.5, 1, 2.5, 10))
RECONCILED = Counter("cart_reconciled_products_total", "Products the reconciler tried to repair", ["result"])
BACKLOG = Gauge("cart_index_out_of_sync_products", "Products whose search-index copy may be stale (read at scrape time)")


def route_of(request) -> str:
    route = request.scope.get("route")
    return getattr(route, "path", None) or "unmatched"


def observe(request, status: int, seconds: float) -> None:
    route = route_of(request)
    if route == "/metrics":
        return
    REQUESTS.labels(request.method, route, str(status)).inc()
    LATENCY.labels(request.method, route).observe(seconds)


@contextmanager
def timed_slot(semaphore):
    """`with semaphore:` that also records how long the caller queued for it."""
    start = time.perf_counter()
    with semaphore:
        MODEL_WAIT.observe(time.perf_counter() - start)
        yield


def render() -> tuple[bytes, str]:
    return generate_latest(), CONTENT_TYPE_LATEST
