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

    model_config = {
        "env_file": os.path.join(os.path.dirname(os.path.abspath(__file__)), "../.env"),
        "extra": "ignore",
    }


settings = Settings()
