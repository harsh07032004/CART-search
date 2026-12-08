from pydantic_settings import BaseSettings
import os


class Settings(BaseSettings):
    MONGO_URI: str = "mongodb://localhost:27017"
    MONGO_DB: str = "ecommerce"
    ES_HOST: str = "http://localhost:9200"
    ES_INDEX: str = "products"
    # Optional: when set, POST/PUT/DELETE endpoints require header X-API-Key
    ADMIN_API_KEY: str = ""
    # Comma-separated list of allowed frontend origins ("*" = any)
    CORS_ORIGINS: str = "*"
    # Optional public URL the server pings every 10 min to stay awake. Off by
    # default: a self-ping keeps a free Render service up 24/7 and uses the
    # whole account's 750 free hours, which then suspends every service.
    KEEP_ALIVE_URL: str = ""
    # Search behaviour (measured on Amazon ESCI: see backend/eval/esci)
    SEARCH_MODE: str = "hybrid"          # "hybrid" = keywords + meaning (RRF), "keyword" = BM25 only
    BRAND_MODE: str = "filter"           # "filter" = a typed brand must match, "boost" = it only ranks higher
    SEMANTIC_MIN_SIMILARITY: float = 0.55
    TEXT_BOOST: float = 1.0              # weight of the whole-query text match
    RERANK: bool = True                  # stage 3: cross-encoder re-ranks the top candidates
    RERANK_DEPTH: int = 20               # how many top candidates it reorders (keeps the free host fast)
    RECONCILE_SECONDS: int = 30          # how often unfinished index writes are repaired (0 = off)
    LOG_QUERIES: bool = False            # print every ES query body (debugging)

    model_config = {
        "env_file": os.path.join(os.path.dirname(os.path.abspath(__file__)), "../.env"),
        "extra": "ignore",
    }


settings = Settings()
