import hashlib
import json
import random
import string
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.config import get_settings

settings = get_settings()

SERVICE_NAMES = ["checkout-service", "payments-service", "inventory-service"]


@dataclass
class LogEntry:
    timestamp: datetime
    service: str
    level: str
    message: str
    trace_id: str


@dataclass
class MetricPoint:
    timestamp: datetime
    service: str
    metric_name: str
    value: float


@dataclass
class Deploy:
    sha: str
    service: str
    message: str
    deployed_at: datetime
    deployed_by: str


@dataclass
class ActiveScenario:
    scenario_id: str
    injected_at: datetime


@dataclass
class ServiceState:
    name: str
    description: str
    logs: deque[LogEntry] = field(default_factory=lambda: deque(maxlen=settings.log_buffer_size))
    metrics: deque[MetricPoint] = field(default_factory=lambda: deque(maxlen=settings.metric_buffer_size))
    deploys: list[Deploy] = field(default_factory=list)
    active_scenario: ActiveScenario | None = None


def random_sha(length: int = 7, rng: random.Random | None = None) -> str:
    """A short fake commit sha, drawn from the store's own random source by
    default so seeding one store never touches the global `random` module."""
    source = rng if rng is not None else store.rng
    return "".join(source.choices(string.hexdigits.lower()[:16], k=length))


class Store:
    """Holds everything in memory. This is a live demo system, not a database,
    so a restart just goes back to a fresh healthy baseline."""

    def __init__(self) -> None:
        # One lock serialises everything that changes the store: a generator
        # tick, a scenario injection, and the evaluation setup. Without it a
        # tick that was already running could write into a store the setup
        # had just cleared.
        self.lock = threading.RLock()
        # Store-local randomness, so seeding it for a benchmark run never
        # reseeds the global `random` module.
        self.rng = random.Random()
        # Evaluation controls. By default the store behaves like the live demo:
        # real clock, background ticks. Evaluation setup can freeze the clock
        # so only explicit ticks add data.
        self.frozen = False
        self.clock: datetime | None = None
        self.tick_interval_seconds = settings.tick_interval_seconds
        self.generation = 0  # how many evaluation setups have completed
        self.reference_time: datetime | None = None
        self.fixture_id: str | None = None  # set while a fixture, not the live generator, supplies the data
        # Setup bookkeeping. Attempts are numbered in arrival order and the
        # outcome of each is recorded under state_lock, a small lock that is
        # never held while waiting for the store lock. Readiness is then "the
        # latest attempt did not fail", which does not depend on the order
        # overlapping requests happen to finish in.
        self.state_lock = threading.Lock()
        self.setup_attempts = 0
        self.last_ok_attempt = 0
        self.last_failed_attempt = 0
        self.services: dict[str, ServiceState] = {
            "checkout-service": ServiceState(
                name="checkout-service",
                description="Handles cart checkout and order creation.",
            ),
            "payments-service": ServiceState(
                name="payments-service",
                description="Talks to the payment provider and records charges.",
            ),
            "inventory-service": ServiceState(
                name="inventory-service",
                description="Tracks stock levels and reserves inventory for orders.",
            ),
        }

    def get(self, service_name: str) -> ServiceState | None:
        return self.services.get(service_name)

    def begin_setup(self) -> int:
        with self.state_lock:
            self.setup_attempts += 1
            return self.setup_attempts

    def record_setup(self, attempt: int, ok: bool) -> None:
        with self.state_lock:
            if ok:
                self.last_ok_attempt = max(self.last_ok_attempt, attempt)
            else:
                self.last_failed_attempt = max(self.last_failed_attempt, attempt)

    @property
    def ready(self) -> bool:
        """True once a setup has completed and no later-arriving setup attempt has failed."""
        with self.state_lock:
            return self.generation > 0 and self.last_ok_attempt > self.last_failed_attempt

    def now(self) -> datetime:
        """The store's current time: the frozen clock if evaluation froze it, otherwise the real one."""
        if self.frozen and self.clock is not None:
            return self.clock
        return now()

    def normalized_snapshot(self, reference_time: datetime) -> dict:
        """Everything an investigator could see, with timestamps as millisecond
        offsets from `reference_time`, so two runs with different wall-clock
        times compare equal when their evidence is equivalent."""

        def offset(ts: datetime) -> int:
            return round((ts - reference_time) / timedelta(milliseconds=1))

        snapshot: dict = {}
        for name, svc in self.services.items():
            active = svc.active_scenario
            snapshot[name] = {
                "active_scenario": (
                    {"id": active.scenario_id, "injected_offset_ms": offset(active.injected_at)} if active else None
                ),
                "logs": [[offset(e.timestamp), e.level, e.message, e.trace_id] for e in svc.logs],
                "metrics": [[offset(m.timestamp), m.metric_name, round(m.value, 6)] for m in svc.metrics],
                "deploys": [[offset(d.deployed_at), d.sha, d.message, d.deployed_by] for d in svc.deploys],
            }
        return snapshot

    def snapshot_hash(self, reference_time: datetime) -> str:
        payload = json.dumps(self.normalized_snapshot(reference_time), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()


store = Store()


def now() -> datetime:
    return datetime.now(UTC)
