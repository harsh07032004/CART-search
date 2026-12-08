"""
Does the search index still match MongoDB after crashes and simultaneous edits?
Needs real MongoDB and Elasticsearch/OpenSearch. Runs against any copy of the backend,
so two versions can be compared:

    python eval/reliability/sync_faults.py [path/to/backend]
"""

import json
import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

backend = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[2]).resolve()
run = uuid.uuid4().hex[:8]
os.environ.update(ES_INDEX=f"faults-{run}", MONGO_DB=f"faults_{run}", SEMANTIC_SEARCH="0", RERANK="0")
sys.path.insert(0, str(backend))

from app import models  # noqa: E402
from app.db import es_client, init_es_index, mongo_client, product_collection, settings  # noqa: E402
from app.services.product_service import ProductService  # noqa: E402
import app.utils.auto_synonyms as auto_synonyms  # noqa: E402

auto_synonyms.fetch_auto_synonyms = lambda category: []  # no calls to the internet


class Crash(BaseException):
    """The process dying: nothing after this runs, not even `except Exception`."""


def create(name, price=100):
    return ProductService.create_product(models.ProductCreate(name=name, category="shoes", brand="acme", price=price)).id


def crashing(action):
    """Run `action` and die at the moment it first writes to the search index."""
    def die(*a, **kw):
        raise Crash()

    saved = {n: getattr(es_client, n) for n in ("index", "update", "delete")}
    for n in saved:
        setattr(es_client, n, die)
    try:
        action()
    except Crash:
        pass
    finally:
        for n, f in saved.items():
            setattr(es_client, n, f)


def wrong_products():
    """Products where what shoppers can find differs from the database."""
    es_client.indices.refresh(index=settings.ES_INDEX)
    hits = es_client.search(index=settings.ES_INDEX, body={"size": 10000})["hits"]["hits"]
    index = {h["_id"]: (h["_source"]["name"], h["_source"]["price"]) for h in hits}
    database = {str(d["_id"]): (d["name"], d["price"]) for d in product_collection.find({})}
    return {i for i in index.keys() | database.keys() if index.get(i) != database.get(i)}


try:
    init_es_index()
    n = 10
    to_update = [create(f"update-{i}") for i in range(n)]
    to_delete = [create(f"delete-{i}") for i in range(n)]
    for i in range(n):
        crashing(lambda: create(f"new-{i}"))
        crashing(lambda: ProductService.update_product(to_update[i], models.ProductUpdate(price=1)))
        crashing(lambda: ProductService.delete_product(to_delete[i]))
    before_recovery = len(wrong_products())
    ProductService.resync_failed()  # what a restart or an operator can run
    after_crashes = len(wrong_products())

    contested = [create(f"busy-{i}") for i in range(20)]
    edits = [(pid, 100 + k) for k in range(8) for pid in contested]
    with ThreadPoolExecutor(16) as pool:
        list(pool.map(lambda e: ProductService.update_product(e[0], models.ProductUpdate(price=e[1])), edits))
    ProductService.resync_failed()
    stale = len(wrong_products() & set(contested))

    print("RESULT " + json.dumps({
        "code": str(backend),
        "writes_cut_off_by_a_crash": 3 * n,
        "products_wrong_right_after": before_recovery,
        "products_still_wrong_after_recovery": after_crashes,
        "products_edited_concurrently": len(contested),
        "left_stale": stale,
    }))
finally:
    es_client.indices.delete(index=settings.ES_INDEX, ignore=[404])
    mongo_client.drop_database(settings.MONGO_DB)
