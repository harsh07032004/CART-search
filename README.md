# CART — NLP-Powered E-Commerce Search Engine

This is the reliability and load upgrade of
[CART-NLP-Search-v2](https://github.com/harsh07032004/CART-NLP-Search-v2). That repository has the
[earlier live demo](https://harsh07032004.github.io/CART-NLP-Search-v2/), which still runs the earlier code.

**Live demo of this version: https://cart-search.harshshettyrm.workers.dev** (try "cheapest red nike shoes under 3000").
Where it runs: one AWS EC2 server in Mumbai (Elasticsearch, MongoDB and the FastAPI service in Docker Compose),
created from a CloudFormation template in [`deploy/aws`](deploy/aws); Caddy gives the server a free HTTPS certificate;
a Cloudflare Worker serves the React app and forwards API calls to the server. It is a single small server with no
backups, and the demo catalogue is re-seeded every night (search can be briefly empty while that runs). A fresh server
needs about 20 minutes after creation before the catalogue is searchable. Run it locally with Docker (below).

> **Full-stack placement project** demonstrating production-grade NLP, Elasticsearch search, and modern React development with a clean, deployable architecture.

[![FastAPI](https://img.shields.io/badge/Backend-FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![React](https://img.shields.io/badge/Frontend-React_18-61DAFB?logo=react&logoColor=black)](https://react.dev/)
[![Elasticsearch](https://img.shields.io/badge/Search-Elasticsearch_7-005571?logo=elasticsearch&logoColor=white)](https://www.elastic.co/)
[![MongoDB](https://img.shields.io/badge/Database-MongoDB_Atlas-47A248?logo=mongodb&logoColor=white)](https://www.mongodb.com/)

---

## ✨ What This Project Does

**CART** is a smart e-commerce search engine where users type natural language queries like:

- *"cheapest red Nike shoes for men under ₹3000"*
- *"50% off jackets"*
- *"best rated Samsung phones"*
- *"samusng phone"* ← typo handled automatically

The backend **parses these queries with NLP**, extracts structured intent (brand, category, color, gender, price, sort order), and runs a targeted **Elasticsearch bool query** — returning highly relevant results in milliseconds.

---

## 🚀 Key Features

| Feature | Description |
|---|---|
| **NLP Query Parser** | spaCy + RapidFuzz pipeline extracts category, brand, color, gender, price range, sort intent, sale/discount intent from raw text |
| **Smart Elasticsearch Search** | Multi-match + filter + sort driven by NLP-parsed structured intent |
| **Sort Intent Routing** | "cheapest" → price ASC; "best rated" → rating DESC; "newest" → created_at DESC; "most discounted" → discount DESC |
| **Progressive Fallback Search** | 5-step filter relaxation on zero results — never drops category, relaxes brand → price → discount/stock → keyword |
| **Real-time Autocomplete** | Entity-level (brand/category) + product name prefix suggestions on every keystroke |
| **Voice Search** | Web Speech API microphone button — speak your query in English |
| **"Did You Mean?"** | Fuzzy spell-correction hints for misspelled brands and categories |
| **Live Entity Chips** | Real-time AI parsing chips show what the engine understood as you type |
| **Crash-safe index sync** | MongoDB is the source of truth. Each write marks the product in the same atomic update; a reconciler (start-up, every 30 s, `POST /resync`) copies anything still marked, and the index refuses a version older than the one it holds |
| **Similar Products** | `GET /recommendations/similar/{id}` — Elasticsearch `more_like_this` within the same category, boosted by brand |
| **Search Analytics** | Every search is logged; `GET /analytics/stats` reports volume, zero-result rate and click-through rate; `GET /analytics/top-searches` |
| **In-Memory TTL Cache** | 2-minute cache per search query, 5-minute cache for product list, thread-safe and size-limited — no Redis required |
| **User Ratings** | Submit per-product star ratings; averaged and persisted back to MongoDB + Elasticsearch |
| **Add Product Form** | Create products directly from the UI; auto-discovers synonyms via Datamuse API |
| **Filter Sidebar** | Client-side filtering by category, price range, and minimum rating |
| **Full Product Detail Page** | Breadcrumb nav, quantity picker, wishlist, share, discount badge, stock status, description tab, reviews tab, related products section |
| **Responsive Cart** | Add/remove/adjust quantity, order summary with tax calculation, checkout confirmation |
| **Render Deployment** | One-click `render.yaml` for full-stack deployment (Python web + static site) |


---

## Metrics

`GET /metrics` is a Prometheus scrape target. It reports requests and a latency histogram per route pattern (ids never create new series), unhandled errors split into store outages and bugs, how long requests queued for a free model slot, how many products the reconciler repaired or could not repair, and how many products are waiting to be repaired right now (read from the database at scrape time). The load test in `backend/eval/reliability/load.py` also reads the server's own p95 from this histogram and prints it as `server_p95_ms` next to the client-measured `p95_ms`, as a coarse cross-check: the histogram only has a bucket from 0.5 s to 1 s, so its estimate (about 0.96 s in CI) sits above the exact client-side figure (about 0.8 s) and is good for spotting gross disagreement, not for quoting. No Prometheus or Grafana server is shipped; the endpoint is what one would scrape.

## Reliability and load: measured

**Keeping search and database in agreement.** A product write goes to MongoDB, then to the search
index. If the server died between the two, the old code lost the second step for good, because the
failure was only logged after retries had run. Now the product is marked in the same MongoDB write
and a reconciler finishes the job. Deletes, which cannot carry a mark, are noted before they happen.

| 30 writes cut off by a simulated crash (10 creates, 10 updates, 10 deletes) | Products still wrong after recovery |
|---|---|
| Before | 30 |
| After | 0 |

**Searching while others search.** Routes were `async def` but called blocking database clients, so
one request at a time held the whole server. They now run on a thread pool.

| 32 concurrent users, distinct queries | Requests/s | p95 | `/health` p95 during load |
|---|---|---|---|
| Search engine on the same machine: before → after | 45 → 56 | 1.09 s → 0.74 s | 3.5 s → 0.52 s |
| 30 ms added to each search-engine call: before → after | 14 → 58 | 3.8 s → 0.73 s | 11.7 s → 0.46 s |
| 30 ms, vector search and re-ranker on, 16 users: before → after | 7 → 25 | 4.4 s → 0.80 s | 12.4 s → 0.36 s |

Conditions: one GitHub Actions runner (4 vCPU), Elasticsearch 7.17 and MongoDB 7 in containers,
the demo catalogue, 600 requests (200 with models), cache bypassed by using distinct queries. The
30 ms delay stands in for a hosted cluster. It is a comparison, not a capacity figure for the free
host. Reproduce with the **Reliability benchmark** workflow (`backend/eval/reliability/`). Figures are from the first of two runs; throughput in the second was within 3%. In the same-machine case the median was slightly higher after the change (0.50 s → 0.56 s) while the slow tail improved.

**Limits.** The cache lives in one process. A delete that races a very slow older write relies on
the writer re-checking MongoDB. Writes now wait for the next index refresh, up to about a second.
Twenty products edited concurrently stayed correct both before and after, so the version guard is
protection that the tests exercise, not a bug this benchmark caught.

---

## 🆕 What's new in v2

| Change | Why it matters |
|---|---|
| **26x faster query parsing** — mean parse time 41.9 ms → 1.6 ms | spaCy now loads only the tagger/lemmatizer (parser + NER disabled) and lemmas are memoised; parse output verified identical on the built-in test queries |
| **50-query labeled parser benchmark** ([`backend/eval/parser_benchmark.json`](backend/eval/parser_benchmark.json)) | `python eval/eval_parser.py` reports field-level accuracy; runs in CI as a regression gate (133/133 fields) |
| **Fixed "Did you mean" false corrections** | `"boat earphones in stock"` used to suggest *"boots earphone in fastrack"*; valid brands, categories, synonyms and intent words are no longer "corrected" |
| **Typo categories** | `"sheos for men"` now resolves to `shoes` (lemmatisation breaks on typos, so the surface form is also fuzzy-matched) |
| **`POST /resync` + `GET /sync-status`** | The resync routine existed but had no endpoint |
| **Update/delete are synced too** | Only creates used to be retried; a failed MongoDB update still changed Elasticsearch. Now MongoDB goes first, and every missed ES write is recorded and replayed (`tests/test_sync.py`) |
| **v3: tested on real Amazon queries (ESCI)** | NDCG@10 0.345 → 0.554 on 750 held-out queries (plain BM25: 0.490); see *Tested on real Amazon search queries* below |
| **Meaning-based search + RRF** | bge-small ONNX vectors in Elasticsearch, fused with keyword results; finds products when no keyword matches |
| **Safer query understanding** | No typo-correction of real words, filters only on certain matches, main-noun rule, user's own words always count |
| **v4: fine-tuned re-ranker (stage 3)** | Re-orders the top 20 with a small cross-encoder fine-tuned on Amazon ESCI pairs: NDCG@10 0.535 → 0.554, KDD Cup Task 1 0.822 (BM25) → 0.849 |
| **Similar-products + analytics endpoints** | The frontend already called `/recommendations/*` and `/analytics/*`, which returned 404 — the "similar products" strip was always empty |
| **Cache invalidation on writes** | Updates/deletes now clear cached searches instead of serving stale results for 2 minutes |
| **Optional API key on writes** | Set `ADMIN_API_KEY` to require `X-API-Key` on POST/PUT/DELETE/resync |
| **CORS + keep-alive fixes** | Wildcard origin no longer combined with credentials. The server no longer pings itself 24/7: that alone used up Render's 750 free monthly hours and got every free service suspended. A scheduled ping within a fixed hour budget replaces it |
| **Tests + CI/CD** | 97 pytest tests (parser, fallback ladder, API auth, and end-to-end tests against real Elasticsearch 7.17 + MongoDB service containers) run on GitHub Actions with the frontend build and Docker image builds |
| **Docker** | Backend `Dockerfile` + `docker-compose.yml` (Elasticsearch, MongoDB, backend, frontend) for one-command local setup |
| **Removed dead code** | Unused Firebase placeholder config and the stale `bun.lockb` |

### Run it locally with Docker

```bash
docker compose up --build
docker compose exec backend python seed_fast.py
# API: http://localhost:8000/docs   Frontend: http://localhost:3000
```

### Run the tests and benchmark

```bash
cd backend
pip install -r requirements.txt pytest httpx
pytest -v                    # integration tests auto-skip if Elasticsearch isn't running
python eval/eval_parser.py   # parser accuracy + latency
```

---

## 📏 Tested on real Amazon search queries (ESCI)

The 50-query benchmark above was written by me. To know whether CART actually ranks well, it is now also scored on **Amazon's Shopping Queries Dataset (ESCI)**: real queries whose results were judged by people as *Exact / Substitute / Complement / Irrelevant* ([paper](https://arxiv.org/abs/2206.06588), Apache-2.0).

* **Sample** (`backend/eval/esci/prepare.py`, fixed seed): 1,000 English queries and all 20,137 products judged for them, in one index, so every query has to find its products among ~20k others. 250 queries were used for tuning, **750 were held back** and only scored at the end.
* **Metric:** NDCG@10 (ranking quality, 1.0 = perfect order; gains E=1, S=0.1, C=0.01) and the share of each query's Exact products found in the top 10.
* **Reproduce:** `python eval/esci/run.py --split test` against any Elasticsearch 7.x (results in `eval/esci/results_test.json`).

Search works in **3 simple stages**:

1. **Understand the query** (rules): brand, category, colour, price, sort order.
2. **Find candidates**: keyword search (BM25) + meaning search (embeddings), merged by rank (RRF).
3. **Re-rank the top 20**: a small model reads *query + product title together* and puts the best matches first.

| 750 held-out queries | NDCG@10 | Exact in top 10 | No results |
|---|---|---|---|
| CART v2 as it was (commit `2de0bfd`) | 0.345 | 34.9% | 1.3% |
| Plain BM25, no query understanding | 0.490 | 48.8% | 0.8% |
| CART stage 1 only (rules) | 0.489 | 49.0% | 1.3% |
| CART stages 1-2 (rules + keyword + meaning) | 0.535 | 54.1% | 0.4% |
| **CART stages 1-3 (+ fine-tuned re-ranker)** (shipped) | **0.554** | **56.3%** | **0.4%** |

The official **KDD Cup 2022 Task 1** setting is easier: re-order each query's own ~20 judged products. There, BM25 scores 0.822, the original re-ranker 0.835 and the fine-tuned one **0.849**. It's reported separately because it is a different task from searching all 20k products.

**What the benchmark exposed, and what changed.** On real queries the old parser was *worse than plain keyword search*. With 1,000 real brand names almost any word is "close" to some brand, and a wrong guess became a hard filter:

| Query | Old parser | Result |
|---|---|---|
| aquarium light | brand = *aquarius* | wrong brand filtered → 0 relevant |
| men's ivory dress shirts | category = *dresses* | 0 relevant |
| low waisted mini skirt | category = *shirts* | 0 relevant |

General rules replaced the over-eager behaviour (none of them is a per-query patch):

1. **Only typo-correct unknown words.** A word the catalog uses, or a common English word (the ~20k whole words in the embedding model's vocabulary), is never "corrected". `sheos`/`samusng` are still fixed; `aquarium`/`skirt`/`wear` no longer are. Elasticsearch fuzziness is limited the same way (no fuzzy match under 5 letters, first letter fixed), so "wear" can't match "gear".
2. **Filter only on what is certain.** Typo-corrected or synonym-only matches ("top" → shirts) lift products up the ranking instead of removing everything else. A named brand is a strong preference, except with an explicit sort ("cheapest adidas shoes"), where it filters.
3. **The main noun wins:** "dress *shirts*", "jean *jacket*".
4. **Text relevance is never thrown away.** The user's own words (not synonym rewrites) always count, even when most of the query became filters.
5. **Meaning-based search** (`app/utils/embeddings.py`): bge-small (8-bit ONNX, 32 MB, CPU) vectors in an Elasticsearch `dense_vector` field, same hard filters, merged with the keyword results by reciprocal rank fusion. "something warm to wear in winter" returns 0 results by keywords and fleece jackets with meaning search. ~300 MB RAM in total; `SEMANTIC_SEARCH=0` turns it off.

6. **Stage 3, re-ranker** (`app/utils/reranker.py`): a cross-encoder (MiniLM-L6, 23 MB, 8-bit ONNX, CPU) re-orders only the top 20 candidates, so the free server stays fast (~0.3 s per search here). It started as a model trained on web search (MS MARCO) and was **fine-tuned on ~36k labelled Amazon query-product pairs** from ESCI's *train* split (`eval/esci/finetune_reranker.py`, 2 epochs on a laptop CPU; never on benchmark queries). If it fails, search keeps the stage-2 order. `RERANK=0` turns it off.

What didn't make the cut: a LightGBM learning-to-rank layer on top (+0.03 NDCG on the tuning set) was dropped because the extra features and training pipeline weren't worth the complexity. Fine-tuning only on judged pairs also taught me something: it improved re-ordering judged lists, but re-ranking the top 50 search results got slightly *worse*, because the model never saw the unrelated products search returns. Re-ranking only the top 20 avoids that.

**Honest caveats.** ESCI products have no price or category, so a category is derived from titles with CART's own vocabulary (23% of products get one), and price/"newest" sorting can't be judged here. The sample is small next to Amazon's catalog. Rules alone only tie plain BM25 on this data; the measured gains come from meaning search and the re-ranker, while the rules provide filters, sorting and typo handling for users. Full search across 20k products tops out around 0.55-0.57 NDCG@10 with these small free CPU models; going much higher would need larger models or a GPU.

## 🧠 NLP Engine — How It Works

The core of CART is [`backend/app/utils/query_parser.py`](backend/app/utils/query_parser.py). Given a free-text query, it produces a structured intent object:

```
Query: "cheapest red Nike shoes for men under ₹3000"

Parsed: {
  "category":  "shoes",
  "brand":     "nike",
  "color":     "red",
  "gender":    "men",
  "price_max": 3000,
  "sort_by":   "price_asc",
  "keywords":  [],
  "is_sale":   false,
  "in_stock":  false,
  "min_discount": null,
  "did_you_mean": null
}
```

### Pipeline (in order):
1. **Multi-word synonym normalisation** — regex patterns map `"running shoes"` → `"shoes"`, `"earbuds"` → `"earphone"` before tokenisation
2. **Sort intent extraction** — regex detects `"cheapest"`, `"best rated"`, `"newest"`, `"most discounted"` and strips them from the query
3. **Sale / discount intent** — detects `"on sale"`, `"clearance"`, `"flash sale"`
4. **In-stock intent** — detects `"in stock"`, `"available now"`
5. **Percentage discount pattern** — `"50% off"` → `min_discount: 50`
6. **Price range extraction** — supports `₹`, `Rs`, `INR`, and natural language operators (`under`, `above`, `between`, `atleast`)
7. **spaCy tokenisation + lemmatisation** — `en_core_web_sm` model normalises word forms
8. **Entity classification** — exact → fuzzy (RapidFuzz) matching for: colour → gender → category → brand (priority order)
9. **"Did you mean?" generation** — fuzzy-corrects misspelled tokens against known brand/category lists

### Synonym System
- **Hardcoded defaults** in `SYNONYM_MAP` (e.g., `"headphones"` → `"earphone"`)
- **Auto-discovery** via Datamuse API when new products are added
- **Persisted in MongoDB** `synonyms` collection; loaded into memory on startup
- Brand typo correction built-in: `"samusng"` → `"samsung"`, `"addidas"` → `"adidas"`

---

## 🗂 Project Structure

```
CART_MINIMAL/
│
├── docker-compose.yml            # Local stack: Elasticsearch + MongoDB + backend + frontend
├── .github/workflows/ci.yml      # Tests (with ES + Mongo services), frontend build, Docker builds
├── render.yaml                   # One-click Render deployment config
├── runtime.txt                   # Python 3.11
│
├── backend/
│   ├── main.py                   # FastAPI app, lifespan startup, optional keep-alive thread
│   ├── Dockerfile
│   ├── eval/                     # Labeled parser benchmark + scorer
│   ├── tests/                    # pytest: parser, search service, API, ES/Mongo integration
│   ├── requirements.txt          # Python dependencies
│   ├── seed_fast.py              # Product seeder script
│   ├── synonym.json              # Exported synonym reference
│   ├── migrate_synonyms.py       # Synonym migration utility
│   ├── data_loader.py            # Data loading helper
│   ├── es_query.py               # Standalone ES query helper
│   └── app/
│       ├── config.py             # Pydantic settings (MONGO_URI, ES_HOST, ES_INDEX)
│       ├── db.py                 # MongoDB + Elasticsearch client setup, index init
│       ├── models.py             # Pydantic schemas: ProductCreate, ProductUpdate, ProductResponse
│       ├── cache.py              # In-memory TTL cache (no Redis)
│       ├── routes/
│       │   ├── product_routes.py      # Product + search REST endpoints, /resync
│       │   └── insight_routes.py      # Similar products, trending, search analytics
│       ├── services/
│       │   └── product_service.py     # CRUD, NLP search, autocomplete, fallback, resync
│       └── utils/
│           ├── query_parser.py        # ⭐ NLP engine (spaCy + RapidFuzz)
│           └── auto_synonyms.py       # Datamuse API + curated product synonyms
│
└── frontend/
    ├── index.html
    ├── vite.config.js
    ├── tailwind.config.js
    └── src/
        ├── main.jsx
        ├── App.jsx               # Routes + providers + lazy-loading
        ├── pages/
        │   ├── Index.jsx         # Home — hero section + product grid + filter sidebar
        │   ├── Products.jsx      # Listing with filter sidebar, skeleton states, empty state
        │   ├── ProductDetail.jsx # Full PDP: image, pricing, qty picker, tabs, reviews, related
        │   ├── Cart.jsx          # Cart with qty controls, order summary, checkout toast
        │   ├── AddProduct.jsx    # Product creation form
        │   └── NotFound.jsx      # 404 page
        ├── components/
        │   ├── SmartSearchBar.jsx   # ⭐ Typewriter placeholder, autocomplete, voice, entity chips
        │   ├── Header.jsx           # Fixed nav, debounced search, cart badge, mobile menu
        │   ├── ProductCard.jsx      # Card with discount badge, rating, add-to-cart
        │   ├── ProductList.jsx      # List layout wrapper
        │   ├── FilterPanel.jsx      # Category, price range, rating filters
        │   ├── ProductForm.jsx      # Reusable product form component
        │   └── UserRating.jsx       # Star rating input component
        ├── contexts/
        │   ├── ProductsContext.jsx  # Products state, search, CRUD, rating
        │   └── CartContext.jsx      # Cart state: add, remove, qty, wishlist, checkout
        ├── hooks/
        │   ├── useDebounce.js       # Debounce hook for search inputs
        │   ├── useKeepAlive.js      # Pings /health; shows "waking up" toast on cold start
        │   ├── use-toast.js         # Toast notification hook
        │   └── use-mobile.jsx       # Responsive breakpoint hook
        └── lib/
            ├── api.js               # All API calls with timeout, mapping, error handling
            └── utils.js             # formatPrice, getAvgRating helpers
```

---

## 🌐 API Endpoints

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/` | API root, NLP readiness status |
| `GET` | `/health` | Health check (used by keep-alive) |
| `GET` | `/nlp-status` | NLP engine: brand count, category count, synonym groups |
| `GET` | `/search?q=...&size=N` | NLP-powered product search |
| `GET` | `/search/meta?q=...` | Search + parsed entity metadata (chips, did_you_mean, sort_by) |
| `GET` | `/search/parse?q=...` | Parse query without executing search — entity chips only |
| `GET` | `/search/autocomplete?q=...&limit=N` | Entity + product name prefix suggestions |
| `GET` | `/products?limit=N` | All products (cached 5 min) |
| `GET` | `/products/{id}` | Single product by ID |
| `POST` | `/products` | Create new product (dual-write: MongoDB + ES) |
| `PUT` | `/products/{id}` | Update product (dual-write) |
| `DELETE` | `/products/{id}` | Delete product (dual-write) |
| `POST` | `/refresh-nlp` | Reload brands/categories from DB into NLP parser |

---

## 🛠 Local Setup

### Prerequisites
- Python 3.10+ with `pip`
- Node.js 18+
- MongoDB (local or Atlas)
- Elasticsearch 7.x (local, Bonsai.io, or Elastic Cloud)

### 1. Backend

```bash
cd backend

# Create and activate virtual environment (recommended)
python -m venv venv
venv\Scripts\activate        # Windows
# source venv/bin/activate   # macOS/Linux

# Install dependencies + download spaCy model
pip install -r requirements.txt
python -m spacy download en_core_web_sm

# Configure environment
# Edit .env with your actual values:
# MONGO_URI=mongodb+srv://...
# MONGO_DB=ecommerce
# ES_HOST=https://...
# ES_INDEX=products

# Start the API server
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

### 2. Seed the Database (First Run)

```bash
# Inside backend/ with venv active
python seed_fast.py
```

### 3. Frontend

```bash
cd frontend
npm install

# Set API URL (for local dev)
echo "VITE_API_URL=http://localhost:8000" > .env.local

npm run dev    # Opens at http://localhost:5173
```

---

## ☁️ Deployment (Render)

The [`render.yaml`](render.yaml) at the project root configures both services:

| Service | Type | Details |
|---|---|---|
| `cart-search-api` | Python Web Service | `uvicorn main:app`, `/health` health check |
| `cart-search-frontend` | Static Site | `npm run build`, SPA rewrites enabled |

Set these environment variables in the Render dashboard:
- `MONGO_URI` — MongoDB Atlas connection string
- `ES_HOST` — Elasticsearch host URL (e.g., Bonsai.io)
- `MONGO_DB` = `ecommerce`
- `ES_INDEX` = `products`

---

## 📊 Technical Concepts (Interview-Ready)

### Elasticsearch Bool Query Structure
```python
{
  "must":   [multi_match on name/description/brand/category/color],  # text relevance
  "filter": [term(category), term(brand), range(price), range(discount)],  # exact, no scoring
  "should": [term(color, boost=4.0), term(gender, boost=2.5)],  # soft boost
  "sort":   dynamic — driven by NLP sort_by field
}
```

### Progressive Fallback (6 Levels)
When 0 results found, filters are relaxed in order — **category is NEVER dropped**:
1. Full query (retry)
2. Drop brand filter
3. Drop price filter
4. Drop discount/stock filters (show all category items)
5. Use `match_all` + category (handle bad typos)
6. `match_all` everywhere (only if no category specified)

### Dual-Write with Retry
- **MongoDB** = source of truth (inserted first)
- **Elasticsearch** = search index, written second (3 attempts, 0.5 s / 1 s back-off)
- If MongoDB fails, Elasticsearch is not touched, so the index never gets ahead of the database
- **`sync_failures` collection** = which ids Elasticsearch missed and whether it was an index or a delete. `POST /resync` re-reads each document from MongoDB and re-indexes it (or deletes it if it's gone), so a replay can never write stale data

### In-Memory TTL Cache
Custom `InMemoryCache` class — no Redis, no external dependency:
- Search results: 2-minute TTL per `(query, size)` cache key (MD5 hash)
- Product list: 5-minute TTL
- Invalidated on create/update/delete

### Entity Extraction Priority
`color → gender → category (exact) → brand (exact) → category (fuzzy) → brand (fuzzy) → keyword`

This ordering prevents mis-classification — e.g., `"boat"` is never fuzzily matched to `"boots"` because brand exact-match takes priority.

---

## 👨‍💻 Author

**Harsh Kumar** — [GitHub](https://github.com/harsh07032004)

*Built as a showcase project for placements — demonstrating full-stack development, NLP, and search engineering.*
