"""Read settings from environment variables (see docker-compose.yml).

Every service calls get_settings() instead of hard-coding URLs or secrets.
That way the same code works on a laptop and, later, in another environment.
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # extra="ignore" = unknown env vars are skipped, not an error
    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    database_url: str
    rabbitmq_url: str
    jwt_secret: str  # must be the same in every service, or tokens will not validate
    jwt_algorithm: str = "HS256"
    user_service_url: str = "http://user-service:8000"
    group_service_url: str = "http://group-service:8000"
    itinerary_service_url: str = "http://itinerary-service:8000"
    vote_service_url: str = "http://vote-service:8000"
    chat_service_url: str = "http://chat-service:8000"


@lru_cache
def get_settings() -> Settings:
    """Load settings once and reuse them (lru_cache = remember the first result)."""
    return Settings()
