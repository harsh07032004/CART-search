"""MongoDB is the source of truth and the search index is made to match it. These
tests need no real databases; test_integration.py repeats the key ones on real ones."""

import pytest
from bson import ObjectId

from app import models
from app.cache import InMemoryCache
from app.services import product_service
from app.services.product_service import ProductService, reconcile, sync_product


class Crash(BaseException):
    """The process dying: nothing after this line runs, not even `except Exception`."""


class Result:
    def __init__(self, matched=0, deleted=0, inserted_id=None):
        self.matched_count, self.deleted_count, self.inserted_id = matched, deleted, inserted_id


class Cursor(list):
    def limit(self, n):
        return Cursor(self[:n])


class FakeCollection:
    """Just enough of a pymongo collection."""

    def __init__(self, key="_id"):
        self.docs, self.key, self.fail = {}, key, False

    def _match(self, q):
        return [d for d in self.docs.values() if all(d.get(k) == v for k, v in q.items())]

    def find_one(self, q):
        found = self._match(q)
        return dict(found[0]) if found else None

    def find(self, q, projection=None):
        return Cursor(dict(d) for d in self._match(q))

    def insert_one(self, doc):
        if self.fail:
            raise RuntimeError("mongo down")
        doc = {"_id": ObjectId(), **doc}
        self.docs[doc["_id"]] = doc
        return Result(inserted_id=doc["_id"])

    def update_one(self, q, update, upsert=False):
        if self.fail:
            raise RuntimeError("mongo down")
        found = self._match(q)
        if not found and not upsert:
            return Result()
        doc = found[0] if found else self.docs.setdefault(q[self.key], dict(q))
        doc.update(update.get("$set", {}))
        for k, n in update.get("$inc", {}).items():
            doc[k] = doc.get(k, 0) + n
        for k in update.get("$unset", {}):
            doc.pop(k, None)
        return Result(matched=1)

    def delete_one(self, q):
        if self.fail:
            raise RuntimeError("mongo down")
        found = self._match(q)
        if found:
            del self.docs[found[0][self.key]]
        return Result(deleted=len(found[:1]))


class FakeES:
    def __init__(self):
        self.down, self.crash, self.index_docs = False, False, {}

    def _check(self):
        if self.crash:
            raise Crash()
        if self.down:
            raise ConnectionError("es down")

    def update(self, index, id, body, **kw):
        self._check()
        new = body["script"]["params"]["doc"]
        if self.index_docs.get(id, {}).get("sync_version", -1) <= new["sync_version"]:
            self.index_docs[id] = new

    def delete(self, index, id, **kw):
        self._check()
        self.index_docs.pop(id, None)

    def get(self, index, id):
        return {"_id": id, "_source": dict(self.index_docs[id])}


@pytest.fixture
def env(monkeypatch):
    products, failures, es = FakeCollection(), FakeCollection("mongo_id"), FakeES()
    monkeypatch.setattr(product_service, "product_collection", products)
    monkeypatch.setattr(product_service, "sync_failures", failures)
    monkeypatch.setattr(product_service, "es_client", es)
    monkeypatch.setattr(product_service.time, "sleep", lambda s: None)
    oid = products.insert_one({"name": "Red Shoe", "price": 999, "version": 1}).inserted_id
    es.index_docs[str(oid)] = {"name": "Red Shoe", "price": 999, "sync_version": 1}
    return products, failures, es, oid


def test_update_failure_in_es_is_recorded_then_replayed(env):
    products, failures, es, oid = env
    es.down = True
    ProductService.update_product(str(oid), models.ProductUpdate(price=799))
    assert failures.docs[str(oid)]["op"] == "index"
    assert ProductService.sync_status() == {"pending_failures": 1}

    es.down = False
    assert ProductService.resync_failed() == {"resynced": 1, "still_failed": 0}
    assert es.index_docs[str(oid)]["price"] == 799  # latest Mongo state, not a stale copy
    assert not failures.docs and "dirty" not in products.docs[oid]


def test_crash_between_the_two_writes_of_an_update_is_repaired(env):
    products, failures, es, oid = env
    es.crash = True
    with pytest.raises(Crash):
        ProductService.update_product(str(oid), models.ProductUpdate(price=799))
    assert es.index_docs[str(oid)]["price"] == 999  # MongoDB and the index disagree

    es.crash = False  # the process is back
    assert reconcile() == {"resynced": 1, "still_failed": 0}
    assert es.index_docs[str(oid)]["price"] == 799


def test_crash_after_insert_is_repaired(env, monkeypatch):
    products, failures, es, _ = env
    monkeypatch.setattr("app.utils.auto_synonyms.fetch_auto_synonyms", lambda c: [])
    es.crash = True
    with pytest.raises(Crash):
        ProductService.create_product(models.ProductCreate(name="Blue Boot", category="boots", brand="acme", price=10))
    es.crash = False
    reconcile()
    assert "Blue Boot" in [d["name"] for d in es.index_docs.values()]


def test_crash_during_delete_is_repaired(env):
    products, failures, es, oid = env
    es.crash = True
    with pytest.raises(Crash):
        ProductService.delete_product(str(oid))
    es.crash = False
    reconcile()
    assert str(oid) not in es.index_docs and not failures.docs


def test_a_late_older_write_cannot_replace_a_newer_one(env):
    products, failures, es, oid = env
    es.index_docs[str(oid)] = {"price": 500, "sync_version": 9}  # someone newer got there first
    sync_product(str(oid))  # carries version 1
    assert es.index_docs[str(oid)]["price"] == 500


def test_a_change_during_indexing_is_indexed_too(env):
    products, failures, es, oid = env
    write = es.update

    def edit_while_writing(index, id, body, **kw):
        es.update = write
        write(index, id, body)
        products.update_one({"_id": oid}, {"$set": {"price": 1, "dirty": True}, "$inc": {"version": 1}})

    es.update = edit_while_writing
    assert sync_product(str(oid))
    assert es.index_docs[str(oid)]["price"] == 1


def test_mongo_failure_leaves_search_index_untouched(env):
    products, failures, es, oid = env
    products.fail = True
    assert ProductService.update_product(str(oid), models.ProductUpdate(price=1)) is None
    assert ProductService.delete_product(str(oid)) is False
    assert es.index_docs[str(oid)]["price"] == 999
    products.fail = False
    reconcile()  # the noted delete never happened, so the product stays
    assert es.index_docs[str(oid)]["price"] == 999


def test_failed_delete_is_replayed_as_delete(env):
    products, failures, es, oid = env
    es.down = True
    assert ProductService.delete_product(str(oid)) is True
    assert failures.docs[str(oid)]["op"] == "delete"

    es.down = False
    ProductService.resync_failed()
    assert str(oid) not in es.index_docs


def test_internal_fields_never_reach_the_client(env):
    products, failures, es, oid = env
    out = ProductService.update_product(str(oid), models.ProductUpdate(price=5))
    assert not {"sync_version", "version", "dirty"} & set(out)


def test_cache_is_bounded_and_refuses_results_computed_before_a_change():
    c = InMemoryCache(max_entries=2)
    before = c.generation
    c.delete_prefix("search:")  # a product changed while a search was running
    c.set("search:a", [1], generation=before)
    assert c.get("search:a") is None
    for key in "xyz":
        c.set(key, key)
    assert c.get("x") is None and c.get("z") == "z"
