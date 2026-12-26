"""Evaluation-only setup for the simulator (TASKS.md item 6, session 4a).

This is harness setup, not a product feature and not an agent tool. It exists
so a benchmark run can start from a known, reproducible simulator state. It
does not replace or change /scenarios/{id}/reset, which still only clears one
scenario's active flag for the demo.

Access
  * Off unless EVALUATION_MODE=true. When off, every route here answers 404,
    as if it did not exist.
  * Needs the harness credential in the X-Eval-Setup-Token header, checked
    against EVAL_SETUP_TOKEN. If the mode is on but no token is configured the
    routes answer 503 rather than run open.

Backend handoff contract (what the backend harness, session 4b, relies on)
  POST /eval/setup is synchronous. A 200 response means the simulator is fully
  restored: ready is true, every service's active scenario, logs, metrics and
  deploys were replaced by the seeded baseline, and the response carries a
  generation number plus a snapshot_hash of the normalized baseline.

  The only signal that a run is ready is the 200 response to that run's own
  setup call. Any other status (401, 404, 422, 500, 503) means setup did NOT
  complete for that call, and the harness must stop. It must not fall back to
  GET /eval/status: ready there is about the last completed generation, which
  is the previous run's, not this one's. To make that checkable, status always
  reports its generation and snapshot_hash, and the harness proves readiness by
  matching both to the values in its own 200 response. Setup attempts are
  numbered in arrival order, and status reports ready=false whenever the
  latest attempt failed while running (500) or could not take the simulator
  lock (503), until a later setup succeeds. This does not depend on the order
  overlapping requests finish in. Rejected requests
  (401, 404, 422) never reach the store, so they leave status unchanged. The
  backend must not start an investigation, and must not trust anything
  ingested, until it has (1) cleaned its own stored copy of simulator data and
  (2) seen a 200 setup for this run. Clearing the backend's database and
  ingestion state is session 4b, not this module.

  POST /eval/tick generates controlled ticks and works only after a setup that
  froze the clock (409 otherwise). GET /eval/status reports readiness, the
  generation, the frozen clock, and the hash of the current normalized state.
"""

import random
import secrets
from collections import deque
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator

from app.config import get_settings
from app.fixture_engine import FINE_END, FINE_START, FINE_TICK_SECONDS, Rendered, render
from app.fixture_loader import FixtureError, fixture_dir, load_fixture
from app.generator import GENERATOR_VERSION, _tick_service, tick
from app.scenarios import SCENARIOS
from app.seed import seed_deploy_history
from app.state import Deploy, LogEntry, MetricPoint, Store, store

SETUP_LOCK_TIMEOUT_SECONDS = 10.0
MAX_BASELINE_TICKS = 200


def require_eval_access(x_eval_setup_token: str | None = Header(default=None)) -> None:
    settings = get_settings()
    if not settings.evaluation_mode:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
    if not settings.eval_setup_token:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Evaluation setup credential is not configured")
    if x_eval_setup_token is None or not secrets.compare_digest(
        x_eval_setup_token.encode(), settings.eval_setup_token.encode()
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid evaluation setup credential")


router = APIRouter(prefix="/eval", tags=["evaluation"], dependencies=[Depends(require_eval_access)])


class SetupRequest(BaseModel):
    seed: int
    reference_time: datetime
    baseline_ticks: int = Field(default=30, ge=1, le=MAX_BASELINE_TICKS)
    tick_interval_seconds: float = Field(default=2.0, gt=0, le=3600)
    deploys_per_service: int = Field(default=6, ge=0, le=20)
    # Frozen: the timer loop stops adding data and only /eval/tick does, so a
    # run is reproducible. Not frozen: the live clock and timer carry on.
    freeze_clock: bool = False
    # Name of a fixture artifact in the configured external directory. When set, the artifact (not the
    # generator) supplies the observed window, which always ends at reference_time, and the clock must
    # be frozen. baseline_ticks and tick_interval_seconds are then ignored and the response reports the
    # fixture's own.
    fixture_id: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")

    @field_validator("reference_time")
    @classmethod
    def _must_have_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("reference_time must include a timezone")
        return value


class ServiceCounts(BaseModel):
    logs: int
    metrics: int
    deploys: int


class SetupResponse(BaseModel):
    ready: bool
    generation: int
    seed: int
    reference_time: datetime
    baseline_start: datetime
    baseline_end: datetime
    baseline_ticks: int
    tick_interval_seconds: float
    freeze_clock: bool
    snapshot_hash: str
    services: dict[str, ServiceCounts]
    fixture_id: str | None = None
    fixture_version: str | None = None


class TickRequest(BaseModel):
    count: int = Field(default=1, ge=1, le=100)


class TickResponse(BaseModel):
    generation: int
    ticks: int
    clock: datetime


class StatusResponse(BaseModel):
    ready: bool
    generation: int
    frozen: bool
    clock: datetime | None
    reference_time: datetime | None
    snapshot_hash: str | None


def _build_baseline(request: SetupRequest) -> Store:
    """Builds the baseline in a throwaway store, so a failure part-way can't leave the live one half-reset."""
    staging = Store()
    staging.rng = random.Random(request.seed)
    seed_deploy_history(staging, request.deploys_per_service, request.reference_time)

    interval = timedelta(seconds=request.tick_interval_seconds)
    start = request.reference_time - interval * (request.baseline_ticks - 1)
    for index in range(request.baseline_ticks):
        for service_state in staging.services.values():
            _tick_service(service_state, start + interval * index, staging.rng)
    return staging


def _build_fixture_baseline(request: SetupRequest) -> tuple[Store, str]:
    """Builds the fixture's whole observed window in a throwaway store. Returns it and the fixture version."""
    assert request.fixture_id is not None
    artifact = load_fixture(request.fixture_id)
    staging = Store()
    staging.rng = random.Random(request.seed)
    seed_deploy_history(staging, request.deploys_per_service, request.reference_time)
    rendered: Rendered | None = None
    try:
        rendered = render(artifact, request.reference_time)
    except Exception:
        pass  # the cause is not repeated: it could hold artifact text
    if rendered is None:
        raise FixtureError(f"{request.fixture_id}.json: could not be rendered")

    settings = get_settings()
    for name, service_state in staging.services.items():
        logs = [LogEntry(ts, name, level, message, trace) for ts, level, message, trace in rendered.logs[name]]
        points = [MetricPoint(ts, name, metric, value) for ts, metric, value in rendered.metrics[name]]
        service_state.logs = deque(logs, maxlen=max(settings.log_buffer_size, len(logs)))
        service_state.metrics = deque(points, maxlen=max(settings.metric_buffer_size, len(points)))
    for service, stamp, sha, message, by in rendered.deploys:
        staging.services[service].deploys.append(Deploy(sha, service, message, stamp, by))
        staging.services[service].deploys.sort(key=lambda d: d.deployed_at)
    return staging, artifact.fixture_version


def _acquire_lock() -> None:
    if not store.lock.acquire(timeout=SETUP_LOCK_TIMEOUT_SECONDS):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Simulator is busy, setup did not run")


@router.post("/setup", response_model=SetupResponse)
def setup(request: SetupRequest) -> SetupResponse:
    # Numbered on arrival, before waiting for the lock, so a request that times
    # out still counts as the latest attempt and the previous generation can't
    # look ready for the run that asked for this one.
    attempt = store.begin_setup()
    try:
        _acquire_lock()
    except HTTPException:
        store.record_setup(attempt, ok=False)
        raise
    try:
        fixture_version: str | None = None
        staging: Store | None = None
        failure: HTTPException | None = None
        try:
            if request.fixture_id is not None:
                if not request.freeze_clock:
                    raise FixtureError("a fixture needs freeze_clock=true")
                staging, fixture_version = _build_fixture_baseline(request)
            else:
                staging = _build_baseline(request)
                fixture_version = GENERATOR_VERSION
        except FixtureError as exc:
            failure = HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Setup failed: {exc}")
        except Exception as exc:
            # Whatever failed on the fixture path may be holding fixture text, so its message is not repeated.
            detail = "Setup failed while building the fixture" if request.fixture_id else f"Setup failed: {exc}"
            failure = HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, detail)
        # Raised here, outside the handlers, so the original exception is not kept in __context__ or __cause__.
        if failure is not None or staging is None:
            store.record_setup(attempt, ok=False)
            raise failure or HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Setup failed")

        # Replace everything in one step under the lock: scenarios, logs,
        # metrics and deploys for every service, plus the random source and
        # clock. Nothing from before survives.
        for name, live in store.services.items():
            fresh = staging.services[name]
            live.logs = fresh.logs
            live.metrics = fresh.metrics
            live.deploys = fresh.deploys
            live.active_scenario = None
        store.rng = staging.rng
        store.frozen = request.freeze_clock
        store.clock = request.reference_time if request.freeze_clock else None
        fixture_interval = FINE_TICK_SECONDS if request.fixture_id is not None else request.tick_interval_seconds
        store.tick_interval_seconds = fixture_interval
        store.reference_time = request.reference_time
        store.fixture_id = request.fixture_id
        store.generation += 1
        store.record_setup(attempt, ok=True)

        interval = timedelta(seconds=fixture_interval)
        ticks = (FINE_END - FINE_START + 1) if request.fixture_id is not None else request.baseline_ticks
        return SetupResponse(
            ready=True,
            generation=store.generation,
            seed=request.seed,
            reference_time=request.reference_time,
            baseline_start=request.reference_time - interval * (ticks - 1),
            baseline_end=request.reference_time,
            baseline_ticks=ticks,
            tick_interval_seconds=fixture_interval,
            freeze_clock=request.freeze_clock,
            snapshot_hash=store.snapshot_hash(request.reference_time),
            services={
                name: ServiceCounts(logs=len(svc.logs), metrics=len(svc.metrics), deploys=len(svc.deploys))
                for name, svc in store.services.items()
            },
            fixture_id=request.fixture_id,
            fixture_version=fixture_version,
        )
    finally:
        store.lock.release()


@router.post("/tick", response_model=TickResponse)
def controlled_tick(request: TickRequest) -> TickResponse:
    _acquire_lock()
    try:
        if not store.frozen or store.clock is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "Controlled ticks need a setup with freeze_clock=true")
        if store.fixture_id is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "A fixture supplies the whole window; ticking is not allowed")
        interval = timedelta(seconds=store.tick_interval_seconds)
        for _ in range(request.count):
            store.clock = store.clock + interval
            tick(store, at=store.clock)
        return TickResponse(generation=store.generation, ticks=request.count, clock=store.clock)
    finally:
        store.lock.release()


@router.get("/status", response_model=StatusResponse)
def eval_status() -> StatusResponse:
    _acquire_lock()
    try:
        return StatusResponse(
            ready=store.ready and store.generation > 0,
            generation=store.generation,
            frozen=store.frozen,
            clock=store.clock if store.frozen else None,
            reference_time=store.reference_time,
            snapshot_hash=store.snapshot_hash(store.reference_time) if store.reference_time else None,
        )
    finally:
        store.lock.release()


class ReadinessResponse(BaseModel):
    """Booleans only: nothing from a fixture or a path is reported."""

    fixture_dir: bool
    fixtures: dict[str, bool]
    generated: dict[str, bool]


def _directory_usable() -> bool:
    try:
        fixture_dir()
    except FixtureError:
        return False
    return True


def _fixture_renders(fixture_id: str) -> bool:
    """Whether a setup with this fixture would get as far as having data. Rendered and thrown away."""
    try:
        render(load_fixture(fixture_id), datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    except Exception:
        return False  # the cause is not repeated: it could hold artifact text
    return True


@router.get("/readiness", response_model=ReadinessResponse)
def readiness(
    fixture_id: list[str] = Query(default=[], max_length=32),
    generated_id: list[str] = Query(default=[], max_length=32),
) -> ReadinessResponse:
    """Read only, for the preflight: says whether each scenario could be set up, and changes nothing."""
    return ReadinessResponse(
        fixture_dir=_directory_usable(),
        fixtures={i: _fixture_renders(i) for i in fixture_id},
        generated={i: i in SCENARIOS for i in generated_id},
    )
