import os

# Keep the background tick loop from firing mid-test. Startup still runs one
# tick immediately (see app/main.py), which is all tests rely on.
os.environ.setdefault("TICK_INTERVAL_SECONDS", "999")

# Assigned, not defaulted: a .env set up for benchmark runs turns evaluation mode on, and tests that need it
# switch it on themselves.
os.environ["EVALUATION_MODE"] = "false"

import random  # noqa: E402
from collections.abc import Generator  # noqa: E402

import pytest  # noqa: E402
from app.main import app  # noqa: E402
from app.state import store  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def clean_store() -> None:
    """For tests that drive the tick loop or the lifespan themselves. They must not also use `client`, whose own
    loop may still be on its first tick and would then pick up a shortened interval and keep ticking."""
    # store is a module-level singleton, so wipe it before each test rather
    # than after: that way lifespan startup (seed + first tick) always runs
    # against a clean slate.
    for service_state in store.services.values():
        service_state.active_scenario = None
        service_state.logs.clear()
        service_state.metrics.clear()
        service_state.deploys.clear()
    # Evaluation controls live on the store too, so put them back to the
    # live-demo defaults.
    store.rng = random.Random()
    store.frozen = False
    store.clock = None
    store.generation = 0
    store.reference_time = None
    store.fixture_id = None
    store.setup_attempts = 0
    store.last_ok_attempt = 0
    store.last_failed_attempt = 0


@pytest.fixture
def client(clean_store: None) -> Generator[TestClient, None, None]:
    with TestClient(app) as test_client:
        yield test_client
