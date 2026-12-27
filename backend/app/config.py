from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "development"
    log_level: str = "INFO"

    database_url: str = "postgresql+psycopg://sentra:sentra@localhost:5432/sentra"

    jwt_secret: str = "change-me-in-production"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 10080

    llm_provider: str = "openai"
    openai_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    embedding_model: str = "text-embedding-3-small"

    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"

    # Claude (LLM_PROVIDER=anthropic). The model id is deliberately a setting,
    # not a constant: check it against Anthropic's current model list before a
    # benchmark run and change it here, nothing else needs touching.
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-haiku-5-5"
    # Thinking tokens count toward this cap, so it is sized with room for them.
    anthropic_max_output_tokens: int = 16000
    # Empty means "use the API's default effort for the model".
    anthropic_effort: str = ""
    anthropic_timeout_seconds: float = 120.0

    sim_system_base_url: str = "http://localhost:9000"
    # Harness-only credential for the simulator's evaluation setup routes.
    # Placeholder here, set in your own environment, never committed.
    sim_eval_setup_token: str = ""
    # How long ingestion or an evaluation setup waits for the shared
    # advisory lock before giving up.
    ingestion_lock_timeout_seconds: float = 30.0

    # Benchmark evaluation (same EVALUATION_MODE switch the simulator uses).
    # Off by default. When on, the backend does not ingest on its own timer:
    # telemetry only changes through app.ingestion.setup, which also deletes
    # it, so it will only run against a database whose name matches
    # evaluation_database_name. Leave that empty and setup refuses to run.
    # Where Gemini requests are counted against the free tier's limits (app/agent/pacing.py). Empty uses
    # ~/.sentra/gemini_quota.json. The backend and the harness must see the same file.
    gemini_quota_file: str = ""

    evaluation_mode: bool = False
    evaluation_database_name: str = ""

    # Background jobs (ingestion from the simulated system, runbook seeding).
    # Tests set this to false so they never touch the real dev database or
    # depend on the simulated system being up.
    enable_background_jobs: bool = True
    ingestion_interval_seconds: float = 10.0

    backend_cors_origins: str = "http://localhost:3000"

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.backend_cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
