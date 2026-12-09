"""Prometheus metrics: counted per route pattern, errors by kind, model queueing."""
import threading

import pytest
from fastapi.testclient import TestClient

import main
from app import metrics
from app.services.product_service import ProductService
from test_errors import es_unreachable


def scrape(client):
    return client.get("/metrics").text


def test_requests_are_counted_and_timed_per_route_pattern():
    client = TestClient(main.app)
    client.get("/health")
    client.get("/health")
    text = scrape(client)
    line = [l for l in text.splitlines() if l.startswith('cart_http_requests_total{method="GET",route="/health",status="200"}')]
    assert line and float(line[0].split()[-1]) >= 2
    assert 'cart_http_request_seconds_bucket{le="0.005",method="GET",route="/health"}' in text
    assert 'route="/metrics"' not in text  # the scrape itself is not counted


def test_ids_in_the_path_do_not_create_new_series(monkeypatch):
    monkeypatch.setattr(ProductService, "get_product", lambda *a, **kw: {"id": "x"}, raising=False)
    client = TestClient(main.app)
    client.get("/products/some-unique-id-12345")
    text = scrape(client)
    assert "some-unique-id-12345" not in text
    assert 'route="/products/{product_id}"' in text


@pytest.mark.parametrize("error, kind", [(es_unreachable(), "outage"), (RuntimeError("bug"), "bug")])
def test_failures_are_counted_by_kind(monkeypatch, error, kind):
    def boom(*a, **kw):
        raise error

    monkeypatch.setattr(ProductService, "get_all_products", boom)
    client = TestClient(main.app)
    before = metrics.ERRORS.labels(kind)._value.get()
    client.get("/products")
    assert metrics.ERRORS.labels(kind)._value.get() == before + 1
    assert f'cart_unhandled_errors_total{{kind="{kind}"}}' in scrape(client)


def test_waiting_for_a_model_slot_is_measured():
    slots = threading.Semaphore(1)
    before = metrics.MODEL_WAIT._sum.get()
    with metrics.timed_slot(slots):
        pass
    assert metrics.MODEL_WAIT._sum.get() >= before
    assert "cart_model_slot_wait_seconds_count" in scrape(TestClient(main.app))
