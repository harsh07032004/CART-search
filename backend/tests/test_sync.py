"""Dual-write tests: MongoDB is the source of truth, Elasticsearch failures are
recorded and replayed from MongoDB's current state (no real databases needed)."""

import pytest
from bson import ObjectId

from app import models
from app.services import product_service
from app.services.product_service import ProductService


class Result:
    def __init__(self, matched=1, deleted=1):
        self.matched_count = matched
        self.deleted_count = deleted


class FakeCollection:
    """Tiny in-memory stand-in for a pymongo collection."""

    def __init__(self, fail=False):
        self.docs = {}
        self.fail = fail

    def find_one(self, q):
        doc = self.docs.get(q.get("_id") or q.get("mongo_id"))
        return dict(doc) if doc is not None else None  # pymongo returns a fresh dict

    def find(self, q):
        return list(self.docs.values())

    def update_one(self, q, update, upsert=False):
        if self.fail:
            raise RuntimeError("mongo down")
        key = q.get("_id") or q.get("mongo_id")
        if key not in self.docs and not upsert:
            return Result(matched=0)
        self.docs.setdefault(key, dict(q)).update(update["$set"])
        return Result()

    def delete_one(self, q):
        if self.fail:
            raise RuntimeError("mongo down")
        key = q.get("_id") or q.get("mongo_id")
        return Result(deleted=1 if self.docs.pop(key, None) is not None else 0)


class FakeES:
    def __init__(self, down=False):
        self.down = down
        self.index_docs = {}
        self.indices = self

    def refresh(self, index):
        pass

    def index(self, index, id, body):
        if self.down:
            raise ConnectionError("es down")
        self.index_docs[id] = body

    def delete(self, index, id):
        if self.down:
            raise ConnectionError("es down")
        self.index_docs.pop(id, None)

    def get(self, index, id):
        return {"_id": id, "_source": self.index_docs[id]}


@pytest.fixture
def env(monkeypatch):
    products, failures, es = FakeCollection(), FakeCollection(), FakeES()
    monkeypatch.setattr(product_service, "product_collection", products)
    monkeypatch.setattr(product_service, "sync_failures", failures)
    monkeypatch.setattr(product_service, "es_client", es)
    monkeypatch.setattr(product_service.time, "sleep", lambda s: None)
    oid = ObjectId()
    products.docs[oid] = {"_id": oid, "name": "Red Shoe", "price": 999}
    return products, failures, es, oid


def test_update_failure_in_es_is_recorded_then_replayed(env):
    products, failures, es, oid = env
    es.down = True
    ProductService.update_product(str(oid), models.ProductUpdate(price=799))
    assert failures.docs[str(oid)]["op"] == "index"

    es.down = False
    assert ProductService.resync_failed() == {"resynced": 1, "still_failed": 0}
    assert es.index_docs[str(oid)]["price"] == 799  # latest Mongo state, not a stale copy
    assert not failures.docs


def test_mongo_failure_leaves_search_index_untouched(env):
    products, failures, es, oid = env
    es.index_docs[str(oid)] = {"name": "Red Shoe", "price": 999}
    products.fail = True
    assert ProductService.update_product(str(oid), models.ProductUpdate(price=1)) is None
    assert ProductService.delete_product(str(oid)) is False
    assert es.index_docs[str(oid)]["price"] == 999


def test_failed_delete_is_replayed_as_delete(env):
    products, failures, es, oid = env
    es.index_docs[str(oid)] = {"name": "Red Shoe"}
    es.down = True
    assert ProductService.delete_product(str(oid)) is True
    assert failures.docs[str(oid)]["op"] == "delete"

    es.down = False
    ProductService.resync_failed()
    assert str(oid) not in es.index_docs
