"""
Product Service — handles create, search, get, update, delete with:
- MongoDB as the source of truth; Elasticsearch is a copy that is made to match it
- Crash-safe sync: a write marks the product `dirty` in the same MongoDB operation,
  and a reconciler repairs anything still marked (see sync_product / reconcile)
- Result caching (2-minute TTL per query string)
- Proper sorting and scoring
- Sort-intent awareness (cheapest, best rated, newest, etc.)
- Autocomplete suggestions from entity knowledge base
"""

import time
import json
from typing import List, Optional
from datetime import datetime

from bson import ObjectId
from app import models
from app.db import product_collection, es_client, db, settings, vector_script
from app.utils.query_parser import parse_query, get_autocomplete_suggestions
from app.cache import cache, cache_key
from app.metrics import RECONCILED

# Deletes in progress and writes that Elasticsearch refused, kept until the index matches
sync_failures = db["sync_failures"]

# ---------------------------------------------------------------------------
# Sort-intent → ES sort clause mapping
# ---------------------------------------------------------------------------
_SORT_INTENT_MAP = {
    "price_asc":     [{"price": {"order": "asc"}},  {"rating": {"order": "desc", "missing": 0}}],
    "price_desc":    [{"price": {"order": "desc"}}, {"rating": {"order": "desc", "missing": 0}}],
    "rating_desc":   [{"rating": {"order": "desc", "missing": 0}}, {"price": {"order": "asc"}}],
    "discount_desc": [{"discount": {"order": "desc", "missing": 0}}, {"rating": {"order": "desc", "missing": 0}}],
    "newest":        [{"created_at": {"order": "desc", "missing": "_last"}}, {"rating": {"order": "desc", "missing": 0}}],
}

# Default sort — relevance score first, then rating, then discount, then price
_DEFAULT_SORT = [
    {"_score": "desc"},
    {"rating": {"order": "desc", "missing": 0}},
    {"discount": {"order": "desc", "missing": 0}},
    {"price": {"order": "asc"}},
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _retry(action, label: str, max_attempts: int = 3) -> bool:
    """Run an Elasticsearch call with linear back-off (0.5 s, 1 s).
    Returns True on success, False after all attempts fail."""
    for attempt in range(1, max_attempts + 1):
        try:
            action()
            return True
        except Exception as e:
            print(f"ES {label} attempt {attempt}/{max_attempts} failed: {e}")
            if attempt < max_attempts:
                time.sleep(0.5 * attempt)
    return False


def _record_sync_failure(doc_id: str, op: str) -> None:
    """Remember that the index may not match MongoDB for this id. Only the id
    and the operation are stored: a replay reads MongoDB's current state."""
    sync_failures.update_one(
        {"mongo_id": doc_id},
        {"$set": {"mongo_id": doc_id, "op": op, "failed_at": datetime.utcnow()}},
        upsert=True,
    )


# Internal bookkeeping that never leaves the service.
_PRIVATE = ("_id", "dirty", "version")


def _es_doc_from_mongo(doc: dict) -> dict:
    from app.db import add_embeddings

    es_doc = {k: v for k, v in doc.items() if k not in _PRIVATE}
    es_doc["mongo_id"] = str(doc["_id"])
    es_doc["sync_version"] = doc.get("version", 0)
    add_embeddings([es_doc])
    return es_doc


# The index itself refuses to replace a document with an older version of it, so a
# slow request or a late retry cannot undo a newer write.
_UPSERT_UNLESS_OLDER = (
    "if (ctx._source.sync_version == null || ctx._source.sync_version <= params.doc.sync_version)"
    " { ctx._source = params.doc } else { ctx.op = 'none' }"
)


def _write_index(doc_id: str, es_doc: dict) -> None:
    es_client.update(
        index=settings.ES_INDEX,
        id=doc_id,
        body={
            "scripted_upsert": True,
            "upsert": {},
            "script": {"lang": "painless", "source": _UPSERT_UNLESS_OLDER, "params": {"doc": es_doc}},
        },
        refresh="wait_for",  # the caller sees its own write
        retry_on_conflict=5,
    )


def _delete_from_index(doc_id: str) -> None:
    try:
        es_client.delete(index=settings.ES_INDEX, id=doc_id, refresh="wait_for")
    except Exception as e:  # already gone counts as success
        if getattr(e, "status_code", None) != 404:
            raise


def sync_product(doc_id: str, max_attempts: int = 3) -> bool:
    """Make the search index match MongoDB for one product. Safe to call any
    number of times, from any process. Returns False if it is still out of date."""
    try:
        oid = ObjectId(doc_id)
    except Exception:
        sync_failures.delete_one({"mongo_id": doc_id})
        return True

    for _ in range(3):  # again if the product changed while we were writing
        doc = product_collection.find_one({"_id": oid})
        if doc is None:
            ok = _retry(lambda: _delete_from_index(doc_id), f"delete {doc_id}", max_attempts)
        else:
            es_doc = _es_doc_from_mongo(doc)
            ok = _retry(lambda: _write_index(doc_id, es_doc), f"index {doc_id}", max_attempts)
        if not ok:
            _record_sync_failure(doc_id, "delete" if doc is None else "index")
            return False
        latest = product_collection.find_one({"_id": oid})
        if (latest is None) == (doc is None) and (doc is None or latest.get("version") == doc.get("version")):
            break
    else:
        return False  # stays marked; the reconciler will come back

    if doc is not None:
        # only clears the mark if nobody wrote a newer version meanwhile
        product_collection.update_one({"_id": oid, "version": doc.get("version")}, {"$unset": {"dirty": ""}})
    sync_failures.delete_one({"mongo_id": doc_id})
    return True


def _out_of_sync(limit: int = 500) -> set:
    ids = {str(d["_id"]) for d in product_collection.find({"dirty": True}, {"_id": 1}).limit(limit)}
    ids.update(f["mongo_id"] for f in sync_failures.find({}).limit(limit))
    return ids


def reconcile(limit: int = 500) -> dict:
    """Repair every product whose index copy may be wrong, including writes cut
    off by a crash. Runs at start-up, on a timer and from POST /resync."""
    resynced, still_failed = 0, 0
    for doc_id in _out_of_sync(limit):
        if sync_product(doc_id, max_attempts=2):
            resynced += 1
        else:
            still_failed += 1
    if resynced:
        _invalidate_caches()
    RECONCILED.labels("resynced").inc(resynced)
    RECONCILED.labels("failed").inc(still_failed)
    return {"resynced": resynced, "still_failed": still_failed}


def _map_hit(hit: dict) -> dict:
    """Normalize an ES hit into a consistent frontend-ready dict."""
    data = hit["_source"].copy()
    data.pop("embedding", None)
    data.pop("sync_version", None)
    data["id"] = hit["_id"]
    # Computed average rating from userRatings array
    user_ratings = data.get("userRatings", [])
    if user_ratings:
        avg = sum(r.get("rating", 0) for r in user_ratings) / len(user_ratings)
        data.setdefault("rating", round(avg, 1))
    else:
        data.setdefault("rating", data.get("rating", 0.0))
    return data


# Last meaning-search failure, shown by GET /nlp-status.
SEMANTIC_STATUS: dict = {}


def _rrf_merge(rankings: List[List[dict]], size: int, k: int = 60) -> List[dict]:
    """Reciprocal rank fusion: score(product) = sum of 1 / (k + rank) over the
    keyword and semantic lists. Uses ranks only, so the two very different
    score scales (BM25 vs cosine) need no calibration."""
    scores: dict = {}
    docs: dict = {}
    for ranking in rankings:
        for rank, doc in enumerate(ranking):
            scores[doc["id"]] = scores.get(doc["id"], 0.0) + 1.0 / (k + rank + 1)
            docs.setdefault(doc["id"], doc)
    order = sorted(scores, key=lambda i: -scores[i])
    return [docs[i] for i in order[:size]]


def _invalidate_caches() -> None:
    """Drop the product list AND every cached search, so writes are visible
    immediately instead of after the 2-minute search TTL."""
    cache.delete("all_products")
    cache.delete_prefix("search:")


def _parse_or_plain(query: str, nlp_ready: bool) -> dict:
    """Parse with NLP, or fall back to a plain keyword query during cold start."""
    if nlp_ready:
        parsed = parse_query(query)
        if settings.LOG_QUERIES:
            print(f"NLP Parsed: {json.dumps(parsed, default=str)}")
        return parsed
    return {
        "keywords": [query.strip()],
        "category": None, "brand": None,
        "color": None, "gender": None,
        "price_min": None, "price_max": None,
        "sort_by": None, "is_sale": False,
        "in_stock": False, "min_discount": None,
        "did_you_mean": None,
        "fuzzy": [],
        "text": query.strip(),
    }


# ---------------------------------------------------------------------------
# Service class
# ---------------------------------------------------------------------------

class ProductService:

    # ------------------------------------------------------------------
    # CREATE
    # ------------------------------------------------------------------
    @staticmethod
    def create_product(product: models.ProductCreate) -> models.ProductResponse:
        from app.utils.query_parser import update_entities, add_synonyms
        from app.utils.auto_synonyms import fetch_auto_synonyms

        product_dict = product.model_dump()

        # Normalise keyword fields to lowercase
        for field in ("category", "brand", "gender", "color"):
            if product_dict.get(field):
                product_dict[field] = product_dict[field].lower().strip()

        # Register new entity in NLP knowledge base
        update_entities(
            new_brands=[product_dict["brand"]],
            new_categories=[product_dict["category"]],
        )

        # Synonyms — use provided or auto-discover
        if product.synonyms:
            add_synonyms("brands", product_dict["brand"], product.synonyms)
            add_synonyms("categories", product_dict["category"], product.synonyms)
        else:
            auto_syns = fetch_auto_synonyms(product_dict["category"])
            if auto_syns:
                add_synonyms("categories", product_dict["category"], auto_syns)
                product_dict["synonyms"] = auto_syns

        product_dict["created_at"] = datetime.utcnow()

        # 1. MongoDB first, already marked as not yet searchable
        result = product_collection.insert_one({**product_dict, "version": 1, "dirty": True})
        str_id = str(result.inserted_id)

        # 2. then the search index; if this process dies here, the mark remains
        sync_product(str_id)

        # Invalidate product-list cache
        _invalidate_caches()

        return models.ProductResponse(id=str_id, **product_dict)

    # ------------------------------------------------------------------
    # PROGRESSIVE FALLBACK — relax filters stepwise, NEVER drop category
    # ------------------------------------------------------------------
    @staticmethod
    def _progressive_fallback(
        must_clauses: list,
        filter_clauses: list,
        should_clauses: list,
        sort_clause: list,
        parsed: dict,
        size: int,
    ) -> list:
        """
        Relax filters stepwise when 0 results are returned.
        KEY RULE: category filter is NEVER dropped (prevents cross-category false positives).
        If a user asks for "jackets", we ONLY show jackets at every level.

        Relaxation order (the original query already returned 0 hits):
          Level 1: category + price + discount + stock (drop brand)
          Level 2: category + discount + stock         (drop price)
          Level 3: category only                       (drop discount/stock — show all category items)
          Level 4: category + match_all (keyword typo) (drop keyword must, keep category)
          Level 5: match_all everywhere                (absolute last resort — only when NO category)
        """

        def _run_query(filters, override_must=None, include_should=True):
            active_must = override_must if override_must is not None else must_clauses
            active_should = should_clauses if include_should else []
            has_kw = bool(active_must) and any("multi_match" in m for m in active_must)
            body = {
                "size": min(size, 200),
                "min_score": 0.1 if has_kw else 0,
                "query": {
                    "bool": {
                        "must": active_must if active_must else [{"match_all": {}}],
                        "filter": filters,
                        "should": active_should,
                        "minimum_should_match": 0,
                    }
                },
                "sort": sort_clause,
                "_source": {"excludes": ["embedding"]},
            }
            try:
                res = es_client.search(index=settings.ES_INDEX, body=body)
                hits = [_map_hit(h) for h in res["hits"]["hits"]]
                if hits:
                    print(f"Fallback L{_run_query._level}: {len(hits)} results, {len(filters)} filters")
                _run_query._level += 1
                return hits
            except Exception as e:
                print(f"Fallback query error: {e}")
                return []

        _run_query._level = 1

        # Split filter_clauses by type
        category_f = [f for f in filter_clauses if "term" in f and "category" in f.get("term", {})]
        brand_f    = [f for f in filter_clauses if "term" in f and "brand" in f.get("term", {})]
        price_f    = [f for f in filter_clauses if "range" in f and "price" in f.get("range", {})]
        discount_f = [f for f in filter_clauses if "range" in f and "discount" in f.get("range", {})]
        stock_f    = [f for f in filter_clauses if "range" in f and "stock" in f.get("range", {})]

        match_all_must = [{"match_all": {}}]
        has_category = bool(category_f)

        # Level 1: drop brand (keep category + price + discount + stock)
        hits = _run_query(category_f + price_f + discount_f + stock_f)
        if hits:
            return hits

        # Level 2: drop price too (keep category + discount + stock)
        hits = _run_query(category_f + discount_f + stock_f)
        if hits:
            return hits

        # Level 3: drop discount/stock filters (show full category range)
        # This is the crucial one: "50% off jackets" with no 50%+ jackets → show all jackets
        if category_f:
            hits = _run_query(category_f)
            if hits:
                return hits

        # Level 4: keyword may be a bad typo — use match_all + category
        if category_f:
            hits = _run_query(category_f, override_must=match_all_must, include_should=False)
            if hits:
                return hits

        # Level 5: absolute last resort — no category specified, show anything relevant
        if not has_category:
            hits = _run_query([], override_must=match_all_must, include_should=False)
            if hits:
                return hits

        return []

    # ------------------------------------------------------------------
    # SEARCH  (now sort-intent aware)
    # ------------------------------------------------------------------
    @staticmethod
    def search_products(
        query: str, size: int = 100, nlp_ready: bool = True, parsed: Optional[dict] = None
    ) -> List[dict]:
        if not query or not query.strip():
            return []

        # Cache key per (query, size)
        ck = cache_key(query.lower().strip(), size, nlp_ready)
        cached_result = cache.get(f"search:{ck}")
        if cached_result is not None:
            return cached_result
        generation = cache.generation

        must_clauses = []
        filter_clauses = []   # hard: category, brand, price, discount, stock
        should_clauses = []   # soft: color, gender (boost ranking, don't eliminate results)

        if parsed is None:
            parsed = _parse_or_plain(query, nlp_ready)

        # Intent words that have been mapped to structured filters
        # Strip them so they don't pollute the text must clause
        _INTENT_NOISE = {
            "sale", "sell", "offer", "deal", "deals", "discount", "discounted",
            "clearance", "flash", "stock", "available", "availability",
        }
        effective_keywords = [kw for kw in parsed["keywords"] if kw not in _INTENT_NOISE]

        # ── Text / keyword must clause ────────────────────────────────────────
        if effective_keywords:
            must_clauses.append({
                "multi_match": {
                    "query": " ".join(effective_keywords),
                    "fields": ["name^5", "description^2", "brand^3", "category^3", "color^2"],
                    # typos only on 5+ letter words, first letter must match:
                    # "wear" must not match "gear", "sheos" still finds "shoes"
                    "fuzziness": "AUTO:5,8",
                    "prefix_length": 1,
                    "minimum_should_match": "60%",
                }
            })

            # ── Hard filters (category, brand, price, discount, stock) ────────────
            # These MUST match — they represent core user intent.
        # Only filter on what the parser is sure of. A typo-corrected guess
        # ("aquarum" -> "aquarius"?) only lifts matching products up the list.
        fuzzy = set(parsed.get("fuzzy") or [])
        if parsed["category"]:
            if "category" in fuzzy:
                should_clauses.append({"term": {"category": {"value": parsed["category"], "boost": 3.0}}})
            else:
                filter_clauses.append({"term": {"category": parsed["category"]}})
        if parsed["brand"]:
            # A brand the user typed exactly is a rule: "adidas shoes" shows
            # Adidas (the fallback relaxes it if Adidas has nothing). A
            # typo-corrected guess only lifts matching products up the list.
            if "brand" in fuzzy or settings.BRAND_MODE == "boost":
                should_clauses.append({"term": {"brand": {"value": parsed["brand"], "boost": 6.0}}})
            else:
                filter_clauses.append({"term": {"brand": parsed["brand"]}})

        price_filter = {}
        if parsed["price_min"] is not None:
            price_filter["gte"] = parsed["price_min"]
        if parsed["price_max"] is not None:
            price_filter["lte"] = parsed["price_max"]
        if price_filter:
            filter_clauses.append({"range": {"price": price_filter}})

        if parsed.get("min_discount"):
            filter_clauses.append({"range": {"discount": {"gte": parsed["min_discount"]}}})
        elif parsed.get("is_sale"):
            filter_clauses.append({"range": {"discount": {"gt": 0}}})

        if parsed.get("in_stock"):
            filter_clauses.append({"range": {"stock": {"gt": 0}}})

        # ── Soft boosts (color, gender) — raise relevance score, don't filter ─
        # "blue shirts" → blue shirts rank first, other colors still shown
        # "shirts for men" → men's & unisex rank above women's
        if parsed["color"]:
            should_clauses.append({"term": {"color": {"value": parsed["color"], "boost": 4.0}}})
        if parsed["gender"]:
            # Two separate term boosts (terms query doesn't support boost in ES 7.x)
            should_clauses.append({"term": {"gender": {"value": parsed["gender"], "boost": 2.5}}})
            should_clauses.append({"term": {"gender": {"value": "unisex", "boost": 1.5}}})

        # The whole query text always counts toward relevance, even when the
        # parser turned most of it into filters ("best earbuds" -> category):
        # otherwise every product passing the filters would score the same.
        if parsed.get("text"):
            should_clauses.append({
                "multi_match": {
                    "query": parsed["text"],
                    "fields": ["name^5", "brand^3", "category^2", "color^2", "description"],
                    "boost": settings.TEXT_BOOST,
                }
            })

        # If nothing to search on, do match_all
        if not must_clauses and not filter_clauses and not should_clauses:
            must_clauses.append({"match_all": {}})

        sort_clause = _SORT_INTENT_MAP.get(parsed.get("sort_by"), _DEFAULT_SORT)

        search_body = {
            "size": min(size, 200),
            "min_score": 0.1 if must_clauses and effective_keywords else 0,
            "query": {
                "bool": {
                    "must": must_clauses if must_clauses else [{"match_all": {}}],
                    "filter": filter_clauses,
                    "should": should_clauses,
                    "minimum_should_match": 0,  # should = optional boost only
                }
            },
            "sort": sort_clause,
            "_source": {"excludes": ["embedding"]},
        }

        if settings.LOG_QUERIES:
            print(f"ES Query: {json.dumps(search_body, default=str)}")
        res = es_client.search(index=settings.ES_INDEX, body=search_body)
        results = [_map_hit(h) for h in res["hits"]["hits"]]

        # ── Meaning-based search, fused with the keyword results ──────────────
        # Same hard filters, so "nike under 3000" stays nike and under 3000.
        # Skipped when the user asked for an explicit order ("cheapest").
        if settings.SEARCH_MODE == "hybrid" and not parsed.get("sort_by"):
            semantic = ProductService._semantic_search(query, filter_clauses, size)
            if semantic:
                results = _rrf_merge([results, semantic], size)

        # ── Stage 3: re-rank the top candidates with a cross-encoder ──────────
        if settings.RERANK and results and not parsed.get("sort_by"):
            from app.utils import reranker

            if reranker.ENABLED:
                try:
                    results = reranker.rerank(query.strip(), results, settings.RERANK_DEPTH)
                except Exception as e:  # keep stage-2 order
                    print(f"Re-ranking skipped: {e}")

        # ── Progressive fallback — only when 0 results ────────────────────────
        # IMPORTANT: We never drop category. It is the most critical intent signal.
        if not results and filter_clauses:
            results = ProductService._progressive_fallback(
                must_clauses, filter_clauses, should_clauses, sort_clause, parsed, size
            )


        # Cache for 2 minutes, unless a product changed while we were searching
        cache.set(f"search:{ck}", results, ttl=120, generation=generation)
        return results

    @staticmethod
    def _semantic_search(query: str, filter_clauses: list, size: int) -> List[dict]:
        """Products whose embedding is closest in meaning to the query, among
        those passing the hard filters. Below SEMANTIC_MIN_SIMILARITY a match is
        treated as no match, so nonsense queries still reach the fallback."""
        from app.utils import embeddings

        if not embeddings.ENABLED:
            return []
        try:
            qv = list(embeddings.embed_query(query.strip().lower()))
            body = {
                "size": min(size, 200),
                "min_score": 1.0 + settings.SEMANTIC_MIN_SIMILARITY,
                "query": {
                    "script_score": {
                        "query": {"bool": {"filter": filter_clauses + [{"exists": {"field": "embedding"}}]}},
                        "script": vector_script(qv),
                    }
                },
                "_source": {"excludes": ["embedding"]},
            }
            res = es_client.search(index=settings.ES_INDEX, body=body)
            SEMANTIC_STATUS.update(last_ok_hits=len(res["hits"]["hits"]), last_error=None)
            return [_map_hit(h) for h in res["hits"]["hits"]]
        except Exception as e:  # keyword results still stand
            SEMANTIC_STATUS["last_error"] = f"{type(e).__name__}: {e}"[:400]
            print(f"Semantic search skipped: {e}")
            return []

    # ------------------------------------------------------------------
    # SEARCH WITH METADATA (returns dict with results + did_you_mean)
    # ------------------------------------------------------------------
    @staticmethod
    def search_products_with_meta(query: str, size: int = 100, nlp_ready: bool = True) -> dict:
        """Like search_products but also returns parsed metadata for the frontend."""
        if not query or not query.strip():
            return {"results": [], "parsed": {}, "did_you_mean": None}

        parsed = _parse_or_plain(query, nlp_ready)
        results = ProductService.search_products(
            query, size=size, nlp_ready=nlp_ready, parsed=parsed
        )
        return {
            "results": results,
            "parsed": {k: v for k, v in parsed.items() if k != "did_you_mean"},
            "did_you_mean": parsed.get("did_you_mean"),
            "total": len(results),
        }

    # ------------------------------------------------------------------
    # AUTOCOMPLETE
    # ------------------------------------------------------------------
    @staticmethod
    def autocomplete(prefix: str, limit: int = 6) -> dict:
        """Return autocomplete suggestions: entity matches + recent ES product names."""
        prefix = prefix.strip().lower()
        if not prefix:
            return {"suggestions": [], "products": []}

        # 1. Entity-level suggestions from NLP knowledge base
        entity_suggestions = get_autocomplete_suggestions(prefix, limit=limit)

        # 2. Product name prefix matches from ES
        try:
            es_res = es_client.search(
                index=settings.ES_INDEX,
                body={
                    "size": limit,
                    "query": {
                        "bool": {
                            "should": [
                                {"match_phrase_prefix": {"name": {"query": prefix, "max_expansions": 10}}},
                                {"prefix": {"brand": {"value": prefix}}},
                            ]
                        }
                    },
                    "_source": ["name", "brand", "category", "price", "image_url"],
                    "sort": [{"rating": {"order": "desc", "missing": 0}}],
                },
            )
            product_hints = [
                {
                    "id": h["_id"],
                    "name": h["_source"].get("name", ""),
                    "brand": h["_source"].get("brand", ""),
                    "category": h["_source"].get("category", ""),
                    "price": h["_source"].get("price", 0),
                    "image": h["_source"].get("image_url", ""),
                }
                for h in es_res["hits"]["hits"]
            ]
        except Exception as e:
            print(f"Autocomplete ES error: {e}")
            product_hints = []

        return {
            "suggestions": entity_suggestions,
            "products": product_hints,
        }

    # ------------------------------------------------------------------
    # GET ALL
    # ------------------------------------------------------------------
    @staticmethod
    def get_all_products(limit: int = 200) -> List[dict]:
        cached_result = cache.get("all_products")
        if cached_result is not None:
            return cached_result
        generation = cache.generation

        res = es_client.search(
            index=settings.ES_INDEX,
            body={
                "query": {"match_all": {}},
                "size": min(limit, 500),
                "sort": [
                    {"rating": {"order": "desc", "missing": 0}},
                    {"discount": {"order": "desc", "missing": 0}},
                ],
            },
        )
        results = [_map_hit(h) for h in res["hits"]["hits"]]
        if results:  # never cache an empty catalog (e.g. during first-boot seeding)
            cache.set("all_products", results, ttl=300, generation=generation)  # 5 min
        return results

    # ------------------------------------------------------------------
    # GET ONE
    # ------------------------------------------------------------------
    @staticmethod
    def get_product(product_id: str) -> Optional[dict]:
        try:
            hit = es_client.get(index=settings.ES_INDEX, id=product_id)
            return _map_hit(hit)
        except Exception:
            # Fallback to MongoDB
            try:
                doc = product_collection.find_one({"_id": ObjectId(product_id)})
                if doc:
                    public = {k: v for k, v in doc.items() if k not in _PRIVATE}
                    return {**public, "id": str(doc["_id"])}
            except Exception:
                pass
            return None

    # ------------------------------------------------------------------
    # UPDATE
    # ------------------------------------------------------------------
    @staticmethod
    def update_product(product_id: str, updates: models.ProductUpdate) -> Optional[dict]:
        update_data = {k: v for k, v in updates.model_dump().items() if v is not None}
        if not update_data:
            return ProductService.get_product(product_id)

        for field in ("category", "brand", "gender", "color"):
            if update_data.get(field):
                update_data[field] = update_data[field].lower().strip()

        # 1. MongoDB is the source of truth: if it fails, touch nothing else.
        #    The change, the new version and the mark are one atomic write.
        try:
            oid = ObjectId(product_id)
            res = product_collection.update_one(
                {"_id": oid},
                {"$set": {**update_data, "updated_at": datetime.utcnow(), "dirty": True}, "$inc": {"version": 1}},
            )
        except Exception as e:
            print(f"Mongo update failed: {e}")
            return None
        if res.matched_count == 0:
            return None

        # 2. Copy the current document to the search index
        sync_product(product_id)

        _invalidate_caches()
        return ProductService.get_product(product_id)

    # ------------------------------------------------------------------
    # DELETE
    # ------------------------------------------------------------------
    @staticmethod
    def delete_product(product_id: str) -> bool:
        try:
            oid = ObjectId(product_id)
            # a deleted product cannot carry a mark, so note the delete first
            _record_sync_failure(product_id, "delete")
            res = product_collection.delete_one({"_id": oid})
        except Exception as e:
            print(f"Mongo delete failed: {e}")
            return False  # keep the search index unchanged too
        if res.deleted_count == 0:
            sync_failures.delete_one({"mongo_id": product_id})
            return False

        sync_product(product_id)
        _invalidate_caches()
        return True

    # ------------------------------------------------------------------
    # RESYNC
    # ------------------------------------------------------------------
    @staticmethod
    def resync_failed() -> dict:
        outcome = reconcile()
        _invalidate_caches()
        return outcome

    @staticmethod
    def sync_status() -> dict:
        return {"pending_failures": len(_out_of_sync())}
