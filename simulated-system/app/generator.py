import random
import uuid
from datetime import datetime

from app.scenarios import SCENARIOS
from app.state import LogEntry, MetricPoint, ServiceState, Store

# The version of what this generator and its scenarios produce, reported at evaluation setup and recorded with
# each run. Change it whenever their seeded output changes; a test pins the output to it.
GENERATOR_VERSION = "g1"

BASELINE_ERROR_RATE = 0.01
BASELINE_LATENCY_P50_MS = 110.0
BASELINE_REQUEST_COUNT_RANGE = (30, 70)

INFO_MESSAGES = [
    "request completed",
    "healthcheck ok",
    "processed order {order_id}",
    "cache hit for key order:{order_id}",
]

BASELINE_ERROR_MESSAGES = [
    "request to downstream dependency failed, retrying",
    "validation error on request body",
]


def _fake_order_id(rng: random.Random) -> str:
    return str(rng.randint(10000, 99999))


def _pick_message(templates: list[str], rng: random.Random) -> str:
    return rng.choice(templates).format(order_id=_fake_order_id(rng))


def _trace_id(rng: random.Random) -> str:
    # Drawn from the store's own random source (not uuid4) so a seeded run
    # produces the same ids every time.
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def _tick_service(service_state: ServiceState, timestamp: datetime, rng: random.Random) -> None:
    scenario = SCENARIOS[service_state.active_scenario.scenario_id] if service_state.active_scenario else None

    error_rate = scenario.error_rate if scenario else BASELINE_ERROR_RATE
    latency_multiplier = scenario.latency_multiplier if scenario else 1.0

    request_count = rng.randint(*BASELINE_REQUEST_COUNT_RANGE)
    # Small jitter so the line isn't perfectly flat, but stays close to the target.
    jittered_error_rate = max(0.0, min(1.0, error_rate + rng.uniform(-0.02, 0.02)))
    latency_p50_ms = BASELINE_LATENCY_P50_MS * latency_multiplier * rng.uniform(0.9, 1.1)

    service_state.metrics.append(
        MetricPoint(timestamp=timestamp, service=service_state.name, metric_name="request_count", value=request_count)
    )
    service_state.metrics.append(
        MetricPoint(
            timestamp=timestamp, service=service_state.name, metric_name="error_rate", value=jittered_error_rate
        )
    )
    service_state.metrics.append(
        MetricPoint(timestamp=timestamp, service=service_state.name, metric_name="latency_p50_ms", value=latency_p50_ms)
    )

    error_log_count = round(request_count * jittered_error_rate)
    info_log_count = max(1, round(request_count * 0.05))

    for _ in range(info_log_count):
        service_state.logs.append(
            LogEntry(
                timestamp=timestamp,
                service=service_state.name,
                level="INFO",
                message=_pick_message(INFO_MESSAGES, rng),
                trace_id=_trace_id(rng),
            )
        )

    error_templates = scenario.error_log_messages if scenario else BASELINE_ERROR_MESSAGES
    for _ in range(error_log_count):
        service_state.logs.append(
            LogEntry(
                timestamp=timestamp,
                service=service_state.name,
                level="ERROR",
                message=_pick_message(error_templates, rng),
                trace_id=_trace_id(rng),
            )
        )


def tick(store: Store, at: datetime | None = None) -> bool:
    """Generates one batch of logs and metrics for every service.

    Called on a timer by the background loop in main.py (no `at`), and
    directly with an explicit `at` for controlled ticks. Returns whether a
    batch was generated: a frozen store ignores timer ticks, so only
    explicit ones add data. The whole batch, including its timestamp, is
    produced under the store lock, so a tick can't interleave with an
    evaluation setup or an injection.
    """
    with store.lock:
        if at is None:
            if store.frozen:
                return False
            at = store.now()
        for service_state in store.services.values():
            _tick_service(service_state, at, store.rng)
        return True
