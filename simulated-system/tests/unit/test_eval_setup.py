"""Tests for the evaluation-only setup (app/routers/eval_setup.py).

No real credential is used: the token below is a made-up test value set on
the in-memory settings object only.
"""

import random
import threading
from collections.abc import Generator
from datetime import UTC, datetime

import pytest
from app import generator
from app.config import get_settings
from app.generator import tick
from app.routers import eval_setup
from app.state import store
from fastapi.testclient import TestClient

TOKEN = "test-only-token-not-a-secret"
HEADERS = {"X-Eval-Setup-Token": TOKEN}
REFERENCE = "2026-12-20T12:00:00+00:00"
REFERENCE_DT = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
SERVICES = ["checkout-service", "payments-service", "inventory-service"]


@pytest.fixture
def eval_client(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient, None, None]:
    settings = get_settings()
    monkeypatch.setattr(settings, "evaluation_mode", True)
    monkeypatch.setattr(settings, "eval_setup_token", TOKEN)
    yield client


def _setup(client: TestClient, seed: int = 1, freeze: bool = True, **extra) -> dict:
    body = {"seed": seed, "reference_time": REFERENCE, "baseline_ticks": 10, "freeze_clock": freeze, **extra}
    response = client.post("/eval/setup", json=body, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _snapshot() -> dict:
    return store.normalized_snapshot(REFERENCE_DT)


def _run(client: TestClient, scenario_id: str, ticks: int = 8) -> dict:
    """One controlled run: setup, inject, a few controlled ticks, then a snapshot."""
    _setup(client)
    assert client.post(f"/scenarios/{scenario_id}/inject").status_code == 201
    assert client.post("/eval/tick", json={"count": ticks}, headers=HEADERS).status_code == 200
    return _snapshot()


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------


def test_routes_do_not_exist_outside_evaluation_mode(client: TestClient) -> None:
    for method, path in [("post", "/eval/setup"), ("post", "/eval/tick"), ("get", "/eval/status")]:
        response = getattr(client, method)(path, headers=HEADERS, **({"json": {}} if method == "post" else {}))
        assert response.status_code == 404


def test_missing_or_wrong_credential_is_rejected(eval_client: TestClient) -> None:
    body = {"seed": 1, "reference_time": REFERENCE}
    assert eval_client.post("/eval/setup", json=body).status_code == 401
    assert eval_client.post("/eval/setup", json=body, headers={"X-Eval-Setup-Token": "wrong"}).status_code == 401
    assert eval_client.get("/eval/status").status_code == 401


def test_enabled_mode_without_a_configured_token_refuses_to_run(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "evaluation_mode", True)
    monkeypatch.setattr(settings, "eval_setup_token", "")

    response = client.post("/eval/setup", json={"seed": 1, "reference_time": REFERENCE}, headers=HEADERS)

    assert response.status_code == 503


def test_rejected_setup_changes_nothing(eval_client: TestClient) -> None:
    before = _snapshot_now()

    eval_client.post("/eval/setup", json={"seed": 1, "reference_time": REFERENCE})

    assert _snapshot_now() == before


def _snapshot_now() -> dict:
    return store.normalized_snapshot(datetime(2000, 1, 1, tzinfo=UTC))


@pytest.mark.parametrize(
    "body",
    [
        {"seed": 1, "reference_time": "2026-12-20T12:00:00"},  # no timezone
        {"seed": 1, "reference_time": REFERENCE, "baseline_ticks": 0},
        {"seed": 1, "reference_time": REFERENCE, "baseline_ticks": 100000},
        {"reference_time": REFERENCE},  # no seed
    ],
)
def test_invalid_setup_request_is_rejected(eval_client: TestClient, body: dict) -> None:
    assert eval_client.post("/eval/setup", json=body, headers=HEADERS).status_code == 422


# ---------------------------------------------------------------------------
# Baseline reproducibility
# ---------------------------------------------------------------------------


def test_setup_response_reports_readiness_and_the_baseline(eval_client: TestClient) -> None:
    body = _setup(eval_client)

    assert body["ready"] is True
    assert body["generation"] == 1
    assert body["baseline_ticks"] == 10
    assert body["baseline_end"] == "2026-12-20T12:00:00Z"
    for name in SERVICES:
        assert body["services"][name]["metrics"] == 30  # 3 metrics per tick
        assert body["services"][name]["deploys"] == 6

    status_body = eval_client.get("/eval/status", headers=HEADERS).json()
    assert status_body["ready"] is True
    assert status_body["snapshot_hash"] == body["snapshot_hash"]


def test_identical_inputs_give_equivalent_baseline_evidence(eval_client: TestClient) -> None:
    first = _setup(eval_client, seed=7)
    first_snapshot = _snapshot()
    second = _setup(eval_client, seed=7)

    assert first["snapshot_hash"] == second["snapshot_hash"]
    assert _snapshot() == first_snapshot
    assert second["generation"] == first["generation"] + 1


def test_different_seeds_give_different_evidence(eval_client: TestClient) -> None:
    assert _setup(eval_client, seed=1)["snapshot_hash"] != _setup(eval_client, seed=2)["snapshot_hash"]


def test_setup_clears_everything_that_was_there_before(eval_client: TestClient) -> None:
    eval_client.post("/scenarios/checkout-500s/inject")
    tick(store)
    assert store.services["checkout-service"].active_scenario is not None

    _setup(eval_client)

    for svc in store.services.values():
        assert svc.active_scenario is None
        assert all(entry.timestamp <= REFERENCE_DT for entry in svc.logs)
        assert all(point.timestamp <= REFERENCE_DT for point in svc.metrics)
        assert all(deploy.deployed_at <= REFERENCE_DT for deploy in svc.deploys)
    assert not any("shipping_method" in entry.message for entry in store.services["checkout-service"].logs)


def test_setup_does_not_reseed_global_randomness(eval_client: TestClient) -> None:
    random.seed(123)
    expected = random.random()
    random.seed(123)

    _setup(eval_client, seed=999)
    tick(store, at=REFERENCE_DT)

    assert random.random() == expected


def test_frozen_store_ignores_timer_ticks_and_only_explicit_ticks_add_data(eval_client: TestClient) -> None:
    _setup(eval_client, freeze=True)
    before = _snapshot()

    assert tick(store) is False
    assert _snapshot() == before

    response = eval_client.post("/eval/tick", json={"count": 3}, headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["clock"] == "2026-12-20T12:00:06Z"  # 3 ticks of the default 2s interval
    assert len(store.services["checkout-service"].metrics) == (10 + 3) * 3


def test_controlled_ticks_need_a_frozen_setup(eval_client: TestClient) -> None:
    _setup(eval_client, freeze=False)

    assert eval_client.post("/eval/tick", json={"count": 1}, headers=HEADERS).status_code == 409


def test_unfrozen_store_keeps_ticking_on_the_timer(eval_client: TestClient) -> None:
    _setup(eval_client, freeze=False)

    assert tick(store) is True


# ---------------------------------------------------------------------------
# A -> B -> A
# ---------------------------------------------------------------------------


def test_a_then_b_then_a_gives_equivalent_a_snapshots_and_no_a_remnants_in_b(eval_client: TestClient) -> None:
    a_first = _run(eval_client, "checkout-500s")
    b = _run(eval_client, "payments-timeout")
    a_second = _run(eval_client, "checkout-500s")

    assert a_first == a_second

    # B has nothing of A: no active scenario on A's service, no A messages or deploy.
    assert b["checkout-service"]["active_scenario"] is None
    assert b["payments-service"]["active_scenario"]["id"] == "payments-timeout"
    all_messages = [entry[2] for svc in b.values() for entry in svc["logs"]]
    all_deploys = [d[2] for svc in b.values() for d in svc["deploys"]]
    assert not any("shipping_method" in message for message in all_messages)
    assert "Add shipping method to checkout request schema" not in all_deploys
    # B's own signature is present, so the check above isn't passing on empty data.
    assert any("payment-provider" in message for message in all_messages)
    assert len(b["checkout-service"]["deploys"]) == 6  # seeded history only


def test_the_snapshot_actually_contains_a_distinct_signature(eval_client: TestClient) -> None:
    a = _run(eval_client, "checkout-500s")
    b = _run(eval_client, "payments-timeout")

    assert a != b
    assert a["checkout-service"]["active_scenario"]["id"] == "checkout-500s"
    assert any("shipping_method" in entry[2] for entry in a["checkout-service"]["logs"])


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------


def test_a_tick_in_flight_cannot_write_stale_data_after_setup(
    eval_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Barrier test. A tick is held mid-generation. Setup must wait for it, and
    once both are done the store holds exactly the clean baseline, with nothing
    the held tick wrote."""
    _setup(eval_client, seed=5)
    clean = _setup(eval_client, seed=5)["snapshot_hash"]  # what a clean setup produces

    inside_tick = threading.Event()
    release_tick = threading.Event()
    real_tick_service = generator._tick_service

    def blocking_tick_service(service_state, timestamp, rng) -> None:
        real_tick_service(service_state, timestamp, rng)
        inside_tick.set()  # the tick has already written its data
        assert release_tick.wait(timeout=10)

    monkeypatch.setattr(generator, "_tick_service", blocking_tick_service)
    stale_time = datetime(2026, 12, 19, 8, 0, tzinfo=UTC)  # clearly older than the baseline
    tick_thread = threading.Thread(target=lambda: tick(store, at=stale_time))
    tick_thread.start()
    assert inside_tick.wait(timeout=10)

    setup_result: dict = {}

    def run_setup() -> None:
        response = eval_client.post(
            "/eval/setup",
            json={"seed": 5, "reference_time": REFERENCE, "baseline_ticks": 10, "freeze_clock": True},
            headers=HEADERS,
        )
        setup_result["status"] = response.status_code
        setup_result["hash"] = response.json()["snapshot_hash"]

    setup_thread = threading.Thread(target=run_setup)
    setup_thread.start()
    setup_thread.join(timeout=0.5)
    assert setup_thread.is_alive(), "setup must wait for the in-flight tick"
    assert "status" not in setup_result

    release_tick.set()
    tick_thread.join(timeout=10)
    setup_thread.join(timeout=10)

    assert setup_result["status"] == 200
    assert setup_result["hash"] == clean
    for svc in store.services.values():
        assert not any(entry.timestamp == stale_time for entry in svc.logs)
        assert not any(point.timestamp == stale_time for point in svc.metrics)
    assert store.snapshot_hash(REFERENCE_DT) == clean


def test_a_tick_that_starts_after_setup_cannot_bring_back_old_data(eval_client: TestClient) -> None:
    _setup(eval_client, seed=5, freeze=False)
    eval_client.post("/scenarios/checkout-500s/inject")

    _setup(eval_client, seed=5, freeze=False)
    tick(store)  # a timer tick right after setup: new data, but of the baseline kind

    checkout = store.services["checkout-service"]
    assert checkout.active_scenario is None
    assert not any("shipping_method" in entry.message for entry in checkout.logs)


def test_injection_waits_for_the_store_lock(eval_client: TestClient) -> None:
    _setup(eval_client)
    done = threading.Event()

    def inject() -> None:
        eval_client.post("/scenarios/checkout-500s/inject")
        done.set()

    with store.lock:
        thread = threading.Thread(target=inject)
        thread.start()
        assert not done.wait(timeout=0.3), "injection must wait while the store lock is held"
    assert done.wait(timeout=10)
    thread.join(timeout=10)


# ---------------------------------------------------------------------------
# Failure behaviour
# ---------------------------------------------------------------------------


def test_failed_setup_returns_non_success_marks_not_ready_and_changes_nothing(
    eval_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(eval_client, seed=3)
    before = _snapshot()

    def explode(_request):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(eval_setup, "_build_baseline", explode)
    response = eval_client.post(
        "/eval/setup", json={"seed": 3, "reference_time": REFERENCE, "freeze_clock": True}, headers=HEADERS
    )

    assert response.status_code == 500
    assert _snapshot() == before  # the live store was not half-reset
    assert eval_client.get("/eval/status", headers=HEADERS).json()["ready"] is False

    monkeypatch.undo()
    monkeypatch.setattr(get_settings(), "evaluation_mode", True)
    monkeypatch.setattr(get_settings(), "eval_setup_token", TOKEN)
    _setup(eval_client, seed=3)
    assert eval_client.get("/eval/status", headers=HEADERS).json()["ready"] is True


def test_setup_returns_503_and_changes_nothing_when_the_simulator_is_busy(
    eval_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(eval_client)
    before = _snapshot()
    monkeypatch.setattr(eval_setup, "SETUP_LOCK_TIMEOUT_SECONDS", 0.2)
    result: dict = {}

    def attempt() -> None:
        result["status"] = eval_client.post(
            "/eval/setup", json={"seed": 9, "reference_time": REFERENCE}, headers=HEADERS
        ).status_code

    with store.lock:
        thread = threading.Thread(target=attempt)
        thread.start()
        thread.join(timeout=5)

    assert result["status"] == 503
    assert _snapshot() == before

    # The earlier generation must not look ready for the run that just failed
    # to set up. Readiness is tied to a completed setup, and the caller stops
    # on the non-200 anyway.
    status_body = eval_client.get("/eval/status", headers=HEADERS).json()
    assert status_body["ready"] is False
    assert status_body["generation"] == 1

    monkeypatch.undo()
    monkeypatch.setattr(get_settings(), "evaluation_mode", True)
    monkeypatch.setattr(get_settings(), "eval_setup_token", TOKEN)
    again = _setup(eval_client)
    assert again["generation"] == 2
    assert eval_client.get("/eval/status", headers=HEADERS).json()["ready"] is True


def test_rejected_requests_never_reach_the_store_and_status_stays_tied_to_its_generation(
    eval_client: TestClient,
) -> None:
    good = _setup(eval_client)

    assert eval_client.post("/eval/setup", json={"seed": 2, "reference_time": REFERENCE}).status_code == 401
    assert (
        eval_client.post("/eval/setup", json={"seed": 2, "reference_time": "2026-12-20T12:00:00"}, headers=HEADERS)
    ).status_code == 422

    # Status still describes the last completed generation, and carries the
    # generation and hash a caller must match against its own 200 response.
    status_body = eval_client.get("/eval/status", headers=HEADERS).json()
    assert status_body["generation"] == good["generation"]
    assert status_body["snapshot_hash"] == good["snapshot_hash"]


def test_remediation_reset_waits_for_the_store_lock(client: TestClient) -> None:
    client.post("/scenarios/checkout-500s/inject")
    done = threading.Event()

    def reset() -> None:
        client.post("/scenarios/checkout-500s/reset")
        done.set()

    with store.lock:
        thread = threading.Thread(target=reset)
        thread.start()
        assert not done.wait(timeout=0.3), "reset must wait while the store lock is held"
        assert store.services["checkout-service"].active_scenario is not None
    assert done.wait(timeout=10)
    thread.join(timeout=10)
    assert store.services["checkout-service"].active_scenario is None


@pytest.mark.usefixtures("clean_store")
def test_timer_tick_waiting_on_the_store_lock_does_not_block_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app import main

    monkeypatch.setattr(main.settings, "tick_interval_seconds", 0.01)
    holder_ready = threading.Event()
    release = threading.Event()
    holder_done = threading.Event()

    def hold_lock() -> None:  # stands in for a setup that is holding the lock
        with store.lock:
            holder_ready.set()
            release.wait(timeout=10)
        holder_done.set()

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert holder_ready.wait(timeout=10)

    progress: list[tuple[int, bool]] = []

    async def scenario() -> None:
        stop = asyncio.Event()
        loop_task = asyncio.create_task(main._tick_loop(stop))
        await asyncio.sleep(0.05)  # the timer loop is now waiting on the lock
        for index in range(5):
            progress.append((index, holder_done.is_set()))
            await asyncio.sleep(0.02)
        release.set()  # let the waiting tick finish before shutting down
        stop.set()
        await loop_task

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        holder.join(timeout=10)
    # Every step ran while the lock was still held, so a tick waiting on it did
    # not stop the loop.
    assert progress == [(index, False) for index in range(5)], "the event loop was blocked by the waiting tick"


@pytest.mark.usefixtures("clean_store")
def test_shutdown_waits_for_an_in_flight_tick_and_nothing_changes_after_it(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app import main

    monkeypatch.setattr(main.settings, "tick_interval_seconds", 0.01)
    holder_ready = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with store.lock:
            holder_ready.set()
            release.wait(timeout=10)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert holder_ready.wait(timeout=10)
    before = store.snapshot_hash(REFERENCE_DT)
    observed: dict = {}

    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(main._tick_loop(stop))
        await asyncio.sleep(0.1)  # a tick is now in its worker thread, waiting for the lock
        stop.set()  # shutdown begins
        await asyncio.sleep(0.1)
        observed["done_while_tick_in_flight"] = task.done()
        release.set()  # the tick can now run and finish
        await asyncio.wait_for(task, timeout=10)
        observed["hash_at_shutdown"] = store.snapshot_hash(REFERENCE_DT)
        await asyncio.sleep(0.1)
        observed["hash_after"] = store.snapshot_hash(REFERENCE_DT)

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        holder.join(timeout=10)

    assert observed["done_while_tick_in_flight"] is False, "shutdown must wait for the tick in flight"
    assert observed["hash_at_shutdown"] != before, "the in-flight tick finished before shutdown completed"
    assert observed["hash_after"] == observed["hash_at_shutdown"], "nothing touched the store after shutdown"


@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.usefixtures("clean_store")
def test_lifespan_exit_waits_for_an_in_flight_tick_and_stops_ticking_even_on_error(
    monkeypatch: pytest.MonkeyPatch, raises: bool
) -> None:
    """Drives the real lifespan, not the loop directly: exiting it, normally or
    with an exception thrown through it, must wait for a tick in flight and then
    leave nothing ticking."""
    import asyncio

    from app import main

    monkeypatch.setattr(main.settings, "tick_interval_seconds", 0.01)
    holder_ready = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with store.lock:
            holder_ready.set()
            release.wait(timeout=10)

    observed: dict = {}

    async def scenario() -> None:
        context = main.lifespan(main.app)
        await context.__aenter__()  # startup, then the timer loop is ticking
        holder = threading.Thread(target=hold_lock)
        holder.start()
        assert await asyncio.to_thread(holder_ready.wait, 10)
        await asyncio.sleep(0.1)  # the loop's next tick is now waiting in its worker thread

        if raises:
            exit_task = asyncio.create_task(context.__aexit__(RuntimeError, RuntimeError("boom"), None))
        else:
            exit_task = asyncio.create_task(context.__aexit__(None, None, None))
        await asyncio.sleep(0.1)
        observed["exit_done_while_tick_in_flight"] = exit_task.done()

        release.set()
        await asyncio.wait_for(exit_task, timeout=10)
        holder.join(timeout=10)
        observed["hash_at_exit"] = store.snapshot_hash(REFERENCE_DT)
        await asyncio.sleep(0.2)
        observed["hash_after"] = store.snapshot_hash(REFERENCE_DT)

    try:
        asyncio.run(scenario())
    finally:
        release.set()

    assert observed["exit_done_while_tick_in_flight"] is False, "lifespan exit must wait for the tick in flight"
    assert observed["hash_after"] == observed["hash_at_exit"], "nothing kept ticking after the lifespan exited"


def test_a_setup_that_times_out_after_another_started_leaves_readiness_false_whatever_finishes_last(
    eval_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attempt 1 is a good setup, held mid-build. Attempt 2 arrives later and times out.
    Attempt 1 then finishes successfully. The latest attempt failed, so status must
    say not ready, which is what a timeout write racing the success used to get wrong."""
    _setup(eval_client)  # generation 1, so there is an earlier good state
    entered = threading.Event()
    release = threading.Event()
    real_build = eval_setup._build_baseline
    calls = {"count": 0}

    def slow_build(request):
        calls["count"] += 1
        if calls["count"] == 1:
            entered.set()
            assert release.wait(timeout=10)
        return real_build(request)

    monkeypatch.setattr(eval_setup, "_build_baseline", slow_build)
    monkeypatch.setattr(eval_setup, "SETUP_LOCK_TIMEOUT_SECONDS", 0.2)
    results: dict = {}
    body = {"seed": 4, "reference_time": REFERENCE, "baseline_ticks": 5, "freeze_clock": True}

    def first() -> None:
        results["first"] = eval_client.post("/eval/setup", json=body, headers=HEADERS).status_code

    first_thread = threading.Thread(target=first)
    first_thread.start()
    assert entered.wait(timeout=10)

    second = eval_client.post("/eval/setup", json=body, headers=HEADERS)  # arrives later, times out
    assert second.status_code == 503

    release.set()
    first_thread.join(timeout=10)
    assert results["first"] == 200

    status_body = eval_client.get("/eval/status", headers=HEADERS).json()
    assert status_body["generation"] == 2
    assert status_body["ready"] is False

    # And the next setup, which becomes the latest attempt, is ready again.
    monkeypatch.undo()
    monkeypatch.setattr(get_settings(), "evaluation_mode", True)
    monkeypatch.setattr(get_settings(), "eval_setup_token", TOKEN)
    assert _setup(eval_client)["generation"] == 3
    assert eval_client.get("/eval/status", headers=HEADERS).json()["ready"] is True


# ---------------------------------------------------------------------------
# Existing behaviour is unchanged
# ---------------------------------------------------------------------------


def test_existing_remediation_reset_only_clears_the_active_scenario(client: TestClient) -> None:
    client.post("/scenarios/checkout-500s/inject")
    tick(store)
    logs_before = len(store.services["checkout-service"].logs)
    deploys_before = len(store.services["checkout-service"].deploys)

    assert client.post("/scenarios/checkout-500s/reset").status_code == 204

    checkout = store.services["checkout-service"]
    assert checkout.active_scenario is None
    assert len(checkout.logs) == logs_before  # history is kept, same as before
    assert len(checkout.deploys) == deploys_before


def test_demo_defaults_are_unchanged(client: TestClient) -> None:
    assert store.frozen is False
    assert store.clock is None
    assert tick(store) is True
