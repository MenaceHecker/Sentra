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
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field, field_validator

from app.config import get_settings
from app.generator import _tick_service, tick
from app.seed import seed_deploy_history
from app.state import Store, store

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
        try:
            staging = _build_baseline(request)
        except Exception as exc:
            store.record_setup(attempt, ok=False)
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, f"Setup failed: {exc}") from exc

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
        store.tick_interval_seconds = request.tick_interval_seconds
        store.reference_time = request.reference_time
        store.generation += 1
        store.record_setup(attempt, ok=True)

        interval = timedelta(seconds=request.tick_interval_seconds)
        return SetupResponse(
            ready=True,
            generation=store.generation,
            seed=request.seed,
            reference_time=request.reference_time,
            baseline_start=request.reference_time - interval * (request.baseline_ticks - 1),
            baseline_end=request.reference_time,
            baseline_ticks=request.baseline_ticks,
            tick_interval_seconds=request.tick_interval_seconds,
            freeze_clock=request.freeze_clock,
            snapshot_hash=store.snapshot_hash(request.reference_time),
            services={
                name: ServiceCounts(logs=len(svc.logs), metrics=len(svc.metrics), deploys=len(svc.deploys))
                for name, svc in store.services.items()
            },
        )
    finally:
        store.lock.release()


@router.post("/tick", response_model=TickResponse)
def controlled_tick(request: TickRequest) -> TickResponse:
    _acquire_lock()
    try:
        if not store.frozen or store.clock is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "Controlled ticks need a setup with freeze_clock=true")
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
