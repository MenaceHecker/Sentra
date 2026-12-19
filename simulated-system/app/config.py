from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "development"
    log_level: str = "INFO"

    # How often the background generator emits a new batch of logs and metrics.
    tick_interval_seconds: float = 2.0

    # Evaluation-only setup (see app/routers/eval_setup.py). Off by default:
    # outside evaluation mode the /eval routes don't exist. The token is a
    # placeholder here and comes from the environment, never from the repo.
    evaluation_mode: bool = False
    eval_setup_token: str = ""

    # External directory of observation-only fixture artifacts (see app/fixture_loader.py).
    # Empty means none: a setup that asks for a fixture then fails, with no fallback.
    fixture_dir: str = ""

    # How much log/metric history to keep in memory per service before old
    # entries get dropped. This is a live demo system, not a data store.
    log_buffer_size: int = 2000
    metric_buffer_size: int = 2000


@lru_cache
def get_settings() -> Settings:
    return Settings()
