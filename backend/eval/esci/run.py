"""
Score CART's search on real Amazon queries (ESCI sample, see prepare.py).

    ES_HOST=http://localhost:9200 python eval/esci/run.py [--split dev|test] [--reindex]

All 20k sample products go into one index ("esci_eval"); every query is run
through CART's real search code (app/services/product_service.py) with the
setting being compared switched on, and ranked against the human labels:

* NDCG@10  - ranking quality. Gains as in the ESCI paper: Exact 1.0,
             Substitute 0.1, Complement 0.01, Irrelevant 0. 1.0 = perfect order.
* Exact@10 - share of each query's Exact products found in the top 10.
* Zero     - share of queries that returned nothing.
Unjudged products in the results count as not relevant (standard practice, and
it slightly penalises every system equally).

Tune on --split dev; report --split test, which no setting was chosen on.
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import os

import numpy as np
import sys
import time
from pathlib import Path

os.environ.setdefault("ES_INDEX", "esci_eval")
os.environ.setdefault("SEMANTIC_SEARCH", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.cache import cache  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import es_client, init_es_index  # noqa: E402
from app.services.product_service import ProductService, _map_hit  # noqa: E402

HERE = Path(__file__).parent
GAIN = {"E": 1.0, "S": 0.1, "C": 0.01, "I": 0.0}
VECTORS = Path(os.environ.get("ESCI_VECTORS", HERE.parents[3] / "data" / "esci_vectors.npy"))

# name: (search mode, brand mode, re-rank); None = plain BM25 baseline, no parsing
SYSTEMS = {
    "Plain BM25 (no query understanding)": None,
    "CART rules only":                     ("keyword", "filter", False),
    "CART hybrid (v3)":                    ("hybrid", "filter", False),
    "CART v4: hybrid + re-ranker (top 20)": ("hybrid", "filter", True),
}


def load(split: str):
    sample = HERE / os.environ.get("ESCI_SAMPLE", "sample")
    products = [json.loads(l) for l in gzip.open(sample / "products.jsonl.gz", "rt", encoding="utf-8")]
    queries = [json.loads(l) for l in open(sample / "queries.jsonl", encoding="utf-8")]
    return products, [q for q in queries if q["split"] == split]


def build_index(products: list[dict]) -> None:
    import numpy as np
    from elasticsearch import helpers

    from app.utils import embeddings

    es_client.indices.delete(index=settings.ES_INDEX, ignore=[400, 404])
    init_es_index()
    if VECTORS.exists():
        vecs = np.load(VECTORS)
    else:
        print(f"Embedding {len(products)} products (one-off, cached to {VECTORS}) ...")
        t = time.time()
        vecs = np.array(embeddings.embed_products(products), dtype=np.float32)
        VECTORS.parent.mkdir(parents=True, exist_ok=True)
        np.save(VECTORS, vecs)
        print(f"  done in {time.time() - t:.0f} s")

    def actions():
        for p, v in zip(products, vecs):
            doc = {k: p[k] for k in ("name", "brand", "color", "description") if p.get(k)}
            if p.get("category"):
                doc["category"] = p["category"]
            doc.update({"stock": 100, "rating": 0.0, "discount": 0, "embedding": v.tolist()})
            yield {"_index": settings.ES_INDEX, "_id": p["id"], "_source": doc}

    helpers.bulk(es_client, actions(), chunk_size=500, request_timeout=120)
    es_client.indices.refresh(index=settings.ES_INDEX)
    print(f"Indexed {es_client.count(index=settings.ES_INDEX)['count']} products into '{settings.ES_INDEX}'")


def load_entities() -> None:
    """Same as the API's startup: teach the parser the catalog's brands and
    categories from Elasticsearch aggregations (top 1000 brands)."""
    from app.utils.query_parser import update_entities

    aggs = es_client.search(index=settings.ES_INDEX, body={
        "size": 0, "aggs": {"b": {"terms": {"field": "brand", "size": 1000}},
                            "c": {"terms": {"field": "category", "size": 100}}}})["aggregations"]
    update_entities(new_brands=[x["key"] for x in aggs["b"]["buckets"]],
                    new_categories=[x["key"] for x in aggs["c"]["buckets"]])
    from elasticsearch import helpers
    from app.utils.query_parser import set_catalog_vocab

    set_catalog_vocab(h["_source"].get("name", "") for h in helpers.scan(
        es_client, index=settings.ES_INDEX, query={"_source": ["name"]}, size=1000))


def plain_bm25(query: str, size: int) -> list[dict]:
    res = es_client.search(index=settings.ES_INDEX, body={
        "size": size, "_source": {"excludes": ["embedding"]},
        "query": {"multi_match": {"query": query, "fields": ["name^5", "brand^3", "color^2", "description"]}}})
    return [_map_hit(h) for h in res["hits"]["hits"]]


def ndcg10(ranked: list[str], labels: dict[str, str]) -> float:
    dcg = sum(GAIN.get(labels.get(pid, "I"), 0.0) / math.log2(i + 2) for i, pid in enumerate(ranked[:10]))
    ideal = sorted((GAIN[l] for l in labels.values()), reverse=True)[:10]
    idcg = sum(g / math.log2(i + 2) for i, g in enumerate(ideal))
    return dcg / idcg if idcg else 0.0


def evaluate(queries: list[dict], system) -> dict:
    cache.clear()
    if system is not None:
        settings.SEARCH_MODE, settings.BRAND_MODE, settings.RERANK = system
    nd, ex, zero, times = [], [], 0, []
    for q in queries:
        t = time.perf_counter()
        hits = plain_bm25(q["query"], 10) if system is None else \
            ProductService.search_products(q["query"], size=50)
        times.append(time.perf_counter() - t)
        ranked = [h["id"] for h in hits][:10]
        zero += not ranked
        nd.append(ndcg10(ranked, q["labels"]))
        exact = {p for p, l in q["labels"].items() if l == "E"}
        ex.append(len(exact & set(ranked)) / min(len(exact), 10))
    n = len(queries)
    return {"ndcg10": sum(nd) / n, "exact10": sum(ex) / n, "zero": zero / n,
            "p50_ms": sorted(times)[n // 2] * 1000, "per_query": nd}


def task1(queries: list[dict]) -> dict:
    """ESCI Task 1 / KDD Cup 2022 setting: re-order each query's own judged
    products (~20, all relevant to some degree), NDCG over the whole list.
    A different, easier task than finding products among 20k: reported
    separately, never mixed with the main numbers."""
    from app.utils import reranker

    def full_ndcg(ranked, labels):
        dcg = sum(GAIN[labels[p]] / math.log2(i + 2) for i, p in enumerate(ranked))
        ideal = sorted((GAIN[l] for l in labels.values()), reverse=True)
        return dcg / sum(g / math.log2(i + 2) for i, g in enumerate(ideal))

    lists = []
    for q in queries:
        got = es_client.mget(index=settings.ES_INDEX, body={"ids": list(q["labels"])}, _source_excludes=["embedding"])
        docs = [{**d["_source"], "id": d["_id"]} for d in got["docs"] if d.get("found")]
        labels = {d["id"]: q["labels"][d["id"]] for d in docs}
        if docs and any(GAIN[l] for l in labels.values()):
            lists.append((q, docs, labels))

    out = {"BM25 order": []}
    for q, docs, labels in lists:
        res = es_client.search(index=settings.ES_INDEX, body={
            "size": len(docs), "_source": False,
            "query": {"bool": {"filter": [{"ids": {"values": list(labels)}}],
                               "should": [{"multi_match": {"query": q["query"],
                                                           "fields": ["name^5", "brand^3", "color^2", "description"]}}]}}})
        bm = [h["_id"] for h in res["hits"]["hits"]]
        bm += [p for p in labels if p not in bm]
        out["BM25 order"].append(full_ndcg(bm, labels))
    for name, local in (("Original re-ranker", False), ("Fine-tuned re-ranker (shipped)", True)):
        reranker.USE_LOCAL = local
        reranker._model.cache_clear()
        out[name] = [full_ndcg([docs[i]["id"] for i in np.argsort(-reranker.scores(q["query"], docs), kind="stable")], labels)
                     for q, docs, labels in lists]
    reranker.USE_LOCAL = True
    reranker._model.cache_clear()
    return {k: sum(v) / len(v) for k, v in out.items()}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=["dev", "test"], default="dev")
    ap.add_argument("--reindex", action="store_true")
    ap.add_argument("--only", help="run only systems whose name contains this text")
    ap.add_argument("--json", help="also write the results to this file")
    ap.add_argument("--task1", action="store_true", help="also score the KDD Cup Task 1 setting (re-order judged lists)")
    args = ap.parse_args()

    products, queries = load(args.split)
    if args.reindex or not es_client.indices.exists(index=settings.ES_INDEX):
        build_index(products)
    load_entities()

    print(f"\n{len(queries)} {args.split} queries · {len(products)} products · NDCG@10 gains E=1 S=0.1 C=0.01\n")
    print(f"{'System':<40}{'NDCG@10':>9}{'Exact@10':>10}{'Zero':>7}{'p50 ms':>8}")
    out = {}
    for name, system in SYSTEMS.items():
        if args.only and args.only.lower() not in name.lower():
            continue
        r = evaluate(queries, system)
        out[name] = {k: v for k, v in r.items() if k != "per_query"}
        print(f"{name:<40}{r['ndcg10']:>9.3f}{r['exact10']:>10.1%}{r['zero']:>7.1%}{r['p50_ms']:>8.0f}")
    t1 = None
    if args.task1:
        t1 = task1(queries)
        print("\nKDD Cup 2022 Task 1 setting (re-order each query's ~20 judged products, NDCG over the list):")
        for k, v in t1.items():
            print(f"  {k:<32}{v:.3f}")
    if args.json:
        Path(args.json).write_text(json.dumps({"split": args.split, "queries": len(queries),
                                               "results": out, "task1_rerank_judged": t1}, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
