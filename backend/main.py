import os
import asyncio
import logging
import uuid
import threading
import time
import requests as _requests

import numpy as np
if not hasattr(np, "float_"):
    np.float_ = np.float64

from elasticsearch.exceptions import ConnectionError as ESConnectionError
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pymongo.errors import ConnectionFailure

from app.routes import product_routes, insight_routes
from app import metrics
from app.db import init_es_index
from contextlib import asynccontextmanager

log = logging.getLogger("cart")

# @app.on_event("startup")
# async def startup_event():
# new way to do the same 
@asynccontextmanager
async def lifespan(app : FastAPI):
    # 1. Ensure ES index exists with correct mapping
    init_es_index()

    # 1b. Hosted demo: seed the catalog once if the index is empty
    if os.environ.get("AUTO_SEED") == "1":
        threading.Thread(target=_seed_if_empty, daemon=True).start()

    # 2. Load NLP data in background (non-blocking — server accepts requests immediately)
    asyncio.create_task(_load_nlp_data())

    # 2b. Repair index writes that a crash or an outage left unfinished
    threading.Thread(target=_reconcile_worker, daemon=True).start()

    # 3. Start keep-alive daemon thread
    ka_thread = threading.Thread(target=_keep_alive_worker, daemon=True)
    ka_thread.start()
    print("Startup: Keep-alive thread started")

    yield  # Hand control back to FastAPI — server is now running

# ---------------------------------------------------------------------------
# App definition
# ---------------------------------------------------------------------------

app = FastAPI(
    title="CART — Smart E-Commerce Search",
    description="NLP-powered e-commerce search engine with Elasticsearch",
    version="3.0.0",
    lifespan=lifespan
)

from app.config import settings


@app.middleware("http")
async def request_id_and_errors(request: Request, call_next):
    """One place for unexpected errors: outages are 503, bugs are 500, and the
    reply carries an id to find in the logs instead of the exception text."""
    request_id = request.headers.get("x-request-id", "")[:64] or uuid.uuid4().hex[:12]
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception as e:
        outage = isinstance(e, (ESConnectionError, ConnectionFailure))
        metrics.ERRORS.labels("outage" if outage else "bug").inc()
        log.error("request %s %s %s failed", request_id, request.method, request.url.path, exc_info=e)
        response = JSONResponse(
            status_code=503 if outage else 500,
            content={"detail": "Search is temporarily unavailable" if outage else "Something went wrong",
                     "request_id": request_id},
        )
    response.headers["x-request-id"] = request_id
    metrics.observe(request, response.status_code, time.perf_counter() - started)
    return response


# added after the middleware above, so CORS headers are put on error replies too
_origins = [o.strip() for o in settings.CORS_ORIGINS.split(",") if o.strip()] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    # Browsers reject credentials with a wildcard origin, so only enable them
    # when explicit origins are configured.
    allow_credentials=_origins != ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# NLP readiness flag
# Prevents half-initialised NLP state from being used during cold-start
# ---------------------------------------------------------------------------
_nlp_ready = False


def _seed_if_empty():
    """Seed the demo catalog when the configured index has no documents.
    Only touches settings.ES_INDEX / settings.MONGO_DB, so other indexes or
    databases on the same cluster are left alone."""
    try:
        from app.db import es_client, settings
        count = es_client.count(index=settings.ES_INDEX)["count"]
        if count == 0:
            print(f"AUTO_SEED: '{settings.ES_INDEX}' is empty - seeding demo catalog")
            import seed_fast
            seed_fast.seed()
            from app.cache import cache
            cache.clear()  # drop anything cached while the index was empty
            product_routes.set_nlp_ready(False)
            asyncio.run(_load_nlp_data())  # reload brands/categories from the new data
        else:
            print(f"AUTO_SEED: '{settings.ES_INDEX}' already has {count} products")
    except Exception as e:
        print(f"AUTO_SEED failed: {e}")


async def _load_nlp_data():
    """Load brand/category entities from ES into the NLP parser. Sets the
    readiness flag so route handlers know it's safe to use parse_query()."""
    global _nlp_ready
    print("Startup: Loading NLP Knowledge Base...")
    try:
        from app.db import es_client, settings
        from app.utils.query_parser import update_entities, load_synonyms_from_db

        # Load synonyms persisted in MongoDB
        load_synonyms_from_db()

        # Pull brands + categories from Elasticsearch aggregations
        res = es_client.search(
            index=settings.ES_INDEX,
            body={
                "size": 0,
                "aggs": {
                    "unique_brands": {"terms": {"field": "brand", "size": 1000}},
                    "unique_categories": {"terms": {"field": "category", "size": 100}},
                },
            },
        )
        brands = [b["key"] for b in res["aggregations"]["unique_brands"]["buckets"]]
        categories = [c["key"] for c in res["aggregations"]["unique_categories"]["buckets"]]

        if brands or categories:
            update_entities(new_brands=brands, new_categories=categories)
            print(f"Startup: NLP loaded - {len(brands)} brands, {len(categories)} categories")

        # Words the catalog uses are real words, never "typos" to correct.
        from elasticsearch import helpers
        from app.utils.query_parser import set_catalog_vocab

        names = (h["_source"].get("name", "") for h in helpers.scan(
            es_client, index=settings.ES_INDEX, query={"_source": ["name"]}, size=1000))
        print(f"Startup: catalog vocabulary {set_catalog_vocab(names)} words")

    except Exception as e:
        print(f"Warning: NLP startup load failed: {e}")
    finally:
        _nlp_ready = True
        # Inject the flag into the product routes module
        product_routes.set_nlp_ready(True)
        print("Startup: NLP is ready")


def _reconcile_worker():
    from app.config import settings
    from app.db import product_collection
    from app.services.product_service import reconcile

    if settings.RECONCILE_SECONDS <= 0:
        return
    try:
        product_collection.create_index("dirty", sparse=True)  # only marked products are listed
    except Exception as e:
        log.warning("could not create the reconcile index: %s", e)
    while True:
        try:
            outcome = reconcile()
            if outcome["resynced"] or outcome["still_failed"]:
                log.warning("reconciled the search index: %s", outcome)
        except Exception as e:  # the database may be down; try again next time
            log.warning("reconcile failed: %s", e)
        time.sleep(settings.RECONCILE_SECONDS)


# ---------------------------------------------------------------------------
# Keep-Alive: optional self-ping (off unless KEEP_ALIVE_URL is set)
# ---------------------------------------------------------------------------

def _keep_alive_worker(interval_seconds: int = 600):
    """Daemon thread that pings KEEP_ALIVE_URL/health every `interval_seconds`
    (default 10 min). The hosted demo doesn't need it: an external scheduled
    ping (.github/workflows/keep-alive.yml) keeps the Space awake instead."""
    from app.config import settings

    if not settings.KEEP_ALIVE_URL:
        print("[KeepAlive] KEEP_ALIVE_URL not set - self-ping disabled")
        return
    url = settings.KEEP_ALIVE_URL.rstrip("/") + "/health"
    time.sleep(30)
    while True:
        try:
            resp = _requests.get(url, timeout=10)
            print(f"[KeepAlive] Heartbeat -> status {resp.status_code}")
        except Exception as e:
            print(f"[KeepAlive] Heartbeat failed (will retry next cycle): {e}")
        time.sleep(interval_seconds)


# ---------------------------------------------------------------------------
# Startup / Shutdown events
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

app.include_router(product_routes.router)
app.include_router(insight_routes.router)


@app.get("/")
def read_root():
    return {
        "message": "CART API is running!",
        "nlp_ready": _nlp_ready,
        "features": ["NLP Search", "Elasticsearch", "Keep-Alive"],
    }


@app.get("/health")
def health_check():
    """Health probe — used by keep-alive pinger and Render health checks."""
    return {"status": "healthy", "nlp_ready": _nlp_ready}


@app.get("/metrics", include_in_schema=False)
def prometheus_metrics():
    """Prometheus scrape target: request counts and latency per route, model queueing, index backlog."""
    try:
        from app.services.product_service import _out_of_sync
        metrics.BACKLOG.set(len(_out_of_sync(5000)))
    except Exception:  # a store outage must not break the scrape
        metrics.BACKLOG.set(-1)
    body, content_type = metrics.render()
    return Response(body, media_type=content_type)


@app.get("/ready")
def ready():
    """Can this instance actually serve? Unlike /health it checks both stores."""
    from app.db import es_client, mongo_client

    checks = {}
    for name, ping in (("mongodb", lambda: mongo_client.admin.command("ping")),
                       ("search", lambda: es_client.info())):
        try:
            ping()
            checks[name] = "up"
        except Exception:
            checks[name] = "down"
    return JSONResponse(checks, status_code=200 if set(checks.values()) == {"up"} else 503)


@app.get("/nlp-status")
def nlp_status():
    """Detailed NLP engine status — useful for debugging cold-start issues."""
    try:
        from app.utils.query_parser import BRANDS, CATALOG_VOCAB, RAW_CATEGORIES, SYNONYM_MAP
        from app.db import EMBED_STATUS, es_client
        from app.utils import embeddings

        try:
            info = es_client.info()["version"]
            es_version = f"{info.get('distribution', 'elasticsearch')} {info['number']}"
        except Exception as e:
            es_version = f"unknown ({type(e).__name__})"

        try:
            with_vectors = es_client.count(index=settings.ES_INDEX, body={
                "query": {"exists": {"field": "embedding"}}})["count"]
        except Exception:
            with_vectors = None
        return {
            "nlp_ready": _nlp_ready,
            "brand_count": len(BRANDS),
            "category_count": len(RAW_CATEGORIES),
            "catalog_vocabulary": len(CATALOG_VOCAB),
            "synonym_groups": {k: len(v) for k, v in SYNONYM_MAP.items()},
            "search_mode": settings.SEARCH_MODE if embeddings.ENABLED else "keyword",
            "products_with_vectors": with_vectors,
            "vector_fill": EMBED_STATUS,
            "semantic_search": __import__("app.services.product_service", fromlist=["x"]).SEMANTIC_STATUS,
            "es_version": es_version,
        }
    except Exception as e:
        return {"nlp_ready": _nlp_ready, "error": str(e)}
