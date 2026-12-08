"""Outages give clear answers and never leak internals."""

import pytest
from elasticsearch.exceptions import ConnectionError as ESConnectionError
from fastapi.testclient import TestClient

import main
from app.services.product_service import ProductService


def es_unreachable():
    try:  # the pinned 7.x client; 8.x takes only the message
        return ESConnectionError("N/A", "secret-host:9200 refused", Exception())
    except TypeError:
        return ESConnectionError("secret-host:9200 refused")


@pytest.mark.parametrize("error, status", [
    (es_unreachable(), 503),
    (RuntimeError("password=hunter2"), 500),
])
def test_errors_are_mapped_without_internals(monkeypatch, error, status):
    def boom(*a, **kw):
        raise error

    monkeypatch.setattr(ProductService, "get_all_products", boom)
    response = TestClient(main.app).get("/products", headers={"Origin": "http://shop.example"})
    assert response.status_code == status
    assert "secret-host" not in response.text and "hunter2" not in response.text
    assert response.json()["request_id"] == response.headers["x-request-id"]
    assert response.headers["access-control-allow-origin"]  # the browser can read the error


def test_overlong_query_is_rejected():
    assert TestClient(main.app).get("/search", params={"q": "a" * 500}).status_code == 422
