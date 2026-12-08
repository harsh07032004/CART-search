# elasticsearch-py 7.x references np.float_, removed in NumPy 2.0. Patch it
# BEFORE importing elasticsearch so any entry point (tests, scripts) works.
import numpy as np
if not hasattr(np, 'float_'):
    np.float_ = np.float64

from pymongo import MongoClient
import elasticsearch
from elasticsearch import Elasticsearch
from app.config import settings

# MongoDB
mongo_client = MongoClient(settings.MONGO_URI, serverSelectionTimeoutMS=5000)  # fail fast, not after 30 s
db = mongo_client[settings.MONGO_DB]
product_collection = db["products"]
synonym_collection = db["synonyms"]

# Elasticsearch
# requests run on a thread pool: keep enough connections open (the 7.x client keeps 10)
es_client = Elasticsearch(settings.ES_HOST, **({"maxsize": 40} if elasticsearch.__version__[0] < 8 else {}))

_ENGINE: dict = {}


def is_opensearch() -> bool:
    """The hosted demo runs OpenSearch, local/CI run Elasticsearch: vectors
    use a different field type and query in each."""
    if "os" not in _ENGINE:
        try:
            _ENGINE["os"] = es_client.info()["version"].get("distribution") == "opensearch"
        except Exception:
            _ENGINE["os"] = False
    return _ENGINE["os"]


def vector_mapping() -> dict:
    if is_opensearch():
        return {"type": "knn_vector", "dimension": 384}
    return {"type": "dense_vector", "dims": 384}


def vector_script(qv: list) -> dict:
    """Score = 1 + cosine similarity, on both engines."""
    if is_opensearch():
        # OpenSearch k-NN Painless function: plain cosine, same scale as ES
        return {"lang": "painless", "source": "1.0 + cosineSimilarity(params.query_value, doc[params.field])",
                "params": {"field": "embedding", "query_value": qv}}
    return {"source": "cosineSimilarity(params.qv, 'embedding') + 1.0", "params": {"qv": qv}}


def init_es_index():
    """Ensures the Elasticsearch index exists with proper mapping."""
    if not es_client.indices.exists(index=settings.ES_INDEX):
        try:
            es_client.indices.create(
                index=settings.ES_INDEX,
                body={
                    "mappings": {
                        "properties": {
                            "name": {"type": "text"},
                            "description": {"type": "text"},
                            "category": {"type": "keyword"},
                            "brand": {"type": "keyword"},
                            "price": {"type": "float"},
                            "image_url": {"type": "keyword"},
                            "created_at": {"type": "date"},
                            "rating": {"type": "float"},
                            "discount": {"type": "integer"},
                            "stock": {"type": "integer"},
                            "color": {"type": "keyword"},
                            "gender": {"type": "keyword"},
                            "sync_version": {"type": "long"},
                            "embedding": vector_mapping(),
                        }
                    }
                }
            )
            print(f"Index '{settings.ES_INDEX}' created.")
        except Exception as e:
            print(f"Error creating index: {e}")
    else:
        print(f"Index '{settings.ES_INDEX}' already exists.")
        # Older indexes have no vectors: fill them in the background so the
        # API starts serving (keyword search) right away.
        import threading

        threading.Thread(target=ensure_embeddings, daemon=True).start()


def add_embeddings(docs: list) -> list:
    """Attach a meaning vector to each product dict (in place). No-op when
    semantic search is off or the model can't load, so indexing never fails
    because of it."""
    from app.utils import embeddings

    if not embeddings.ENABLED or not docs:
        return docs
    try:
        for doc, vec in zip(docs, embeddings.embed_products(docs)):
            doc["embedding"] = vec
    except Exception as e:
        print(f"Embeddings skipped: {e}")
    return docs


# What the background vector fill did last (shown by GET /nlp-status).
EMBED_STATUS: dict = {"state": "not started"}


def ensure_embeddings(batch: int = 200) -> int:
    """Older indexes were created without vectors: add the mapping and
    backfill every product that has none. Returns how many were filled."""
    from app.utils import embeddings
    from elasticsearch import helpers

    if not embeddings.ENABLED:
        EMBED_STATUS.update(state="disabled")
        return 0
    EMBED_STATUS.update(state="running", filled=0)
    try:
        props = es_client.indices.get_mapping(index=settings.ES_INDEX)[settings.ES_INDEX]["mappings"].get("properties", {})
        if "embedding" not in props:
            es_client.indices.put_mapping(index=settings.ES_INDEX,
                                          body={"properties": {"embedding": vector_mapping()}})
        missing = es_client.search(index=settings.ES_INDEX, body={
            "size": 10000, "_source": ["name", "brand", "color", "category"],
            "query": {"bool": {"must_not": [{"exists": {"field": "embedding"}}]}}})["hits"]["hits"]
        filled = 0
        for i in range(0, len(missing), batch):
            part = missing[i:i + batch]
            docs = [h["_source"] for h in part]
            vecs = embeddings.embed_products(docs)
            helpers.bulk(es_client, ({"_op_type": "update", "_index": settings.ES_INDEX, "_id": h["_id"],
                                      "doc": {"embedding": v}} for h, v in zip(part, vecs)))
            filled += len(part)
            EMBED_STATUS["filled"] = filled
        EMBED_STATUS.update(state="done", missing_at_start=len(missing))
        if filled:
            es_client.indices.refresh(index=settings.ES_INDEX)
            print(f"Backfilled embeddings for {filled} products")
        return filled
    except Exception as e:
        EMBED_STATUS.update(state="failed", error=f"{type(e).__name__}: {e}"[:300])
        print(f"Embedding backfill skipped: {e}")
        return 0

