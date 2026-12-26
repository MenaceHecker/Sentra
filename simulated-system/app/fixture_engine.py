"""Declarative fixtures for benchmark scenarios: the artifact format and its renderer.

A fixture artifact describes only what an investigator could observe: per-service
metric series, error and marker log lines, and deploys. It carries no candidate
label, no cause, no key and no decision, so loading one at runtime adds no answer
material. It is plain data, so a human can author one outside the repo.

The renderer is a pure function of the artifact and a reference time: the same
artifact and reference time always give the same data, from a random source of its
own (the artifact's seed), never the store's.

This module imports nothing from the rest of the simulator, so it can be loaded
on its own by tools and tests.

Timeline. Minutes are relative to T0, the injection time. The reference time is
the end of the observed window: T0 + 30 minutes. Fine ticks are one per minute
from T0-60 to T0+30. Older history is coarse: metric points only, every 5 minutes,
from T0-720 up to T0-65, so windows of 6 and 12 hours can be read.
"""

import random
import string
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

SCHEMA_ID = "sentra-fixture/1"
SERVICES = ("checkout-service", "payments-service", "inventory-service")

REFERENCE_MINUTES_AFTER_T0 = 30
FINE_START, FINE_END = -60, 30
COARSE_START, COARSE_END, COARSE_STEP = -720, -65, 5
FINE_TICK_SECONDS = 60.0

BASELINE_ERROR_MESSAGES = (
    "request to downstream dependency failed, retrying",
    "validation error on request body",
)
BASELINE_INFO_MESSAGES = (
    "request completed",
    "healthcheck ok",
    "processed order {order_id}",
    "cache hit for key order:{order_id}",
)
STANDARD_METRICS = ("request_count", "error_rate", "latency_p50_ms")

# Ingestion reads at most this much per service in one call, so a fixture must fit.
MAX_LOGS_PER_SERVICE = 2000
MAX_METRICS_PER_SERVICE = 5000


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Op(_Strict):
    """Scales a series over a stretch of the timeline. All ops on a series multiply."""

    kind: Literal["level", "ramp", "periodic"]
    start: float
    end: float
    factor: float = 1.0
    factor_end: float = 1.0
    power: float = Field(default=1.0, gt=0)
    interval: float = Field(default=0.0, ge=0)
    width: float = Field(default=0.0, ge=0)


class Series(_Strict):
    base: float | tuple[float, float]
    integer: bool = False
    jitter_abs: float = Field(default=0.0, ge=0)
    jitter_rel: float = Field(default=0.0, ge=0, lt=1)
    minimum: float | None = None
    maximum: float | None = None
    ops: tuple[Op, ...] = ()


def _check_template(text: str, allowed: set[str]) -> None:
    """Only plain `{name}` placeholders for names in `allowed`: no positional or numbered fields, attribute
    or index access, conversions or format specs, and no stray braces. Raises ValueError with a fixed
    message, never the text itself."""
    try:
        parsed = list(string.Formatter().parse(text))
    except ValueError:
        raise ValueError("malformed template") from None
    for _literal, name, spec, conversion in parsed:
        if name is None:
            continue
        if name not in allowed or spec or conversion:
            raise ValueError("a placeholder is not allowed")


class Weighted(_Strict):
    text: str = Field(min_length=1, max_length=300)
    weight: float = Field(gt=0)


class Phase(_Strict):
    """Which error messages a service logs between two minutes. `dims` fill {name} placeholders,
    each dimension with its own exact proportions, so a token's share holds within every window."""

    start: float
    end: float
    templates: tuple[Weighted, ...] = Field(min_length=1)
    dims: dict[str, tuple[Weighted, ...]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _placeholders(self) -> "Phase":
        allowed = {"order_id", *self.dims}
        for template in self.templates:
            _check_template(template.text, allowed)
        return self


class Marker(_Strict):
    """Extra log lines: `per_tick` on every fine tick in [start, end], and one at each minute in `at`."""

    level: Literal["INFO", "WARN", "ERROR"]
    text: str = Field(min_length=1, max_length=300)
    start: float = FINE_START
    end: float = FINE_END
    per_tick: int = Field(default=0, ge=0, le=20)
    at: tuple[int, ...] = ()

    @model_validator(mode="after")
    def _placeholders(self) -> "Marker":
        _check_template(self.text, {"order_id"})
        return self


def _default_requests() -> Series:
    return Series(base=(30, 70), integer=True)


def _default_errors() -> Series:
    return Series(base=0.01, jitter_abs=0.02, minimum=0.0, maximum=1.0)


def _default_latency() -> Series:
    return Series(base=110.0, jitter_rel=0.1)


class ServiceSpec(_Strict):
    request_count: Series = Field(default_factory=_default_requests)
    error_rate: Series = Field(default_factory=_default_errors)
    latency_p50_ms: Series = Field(default_factory=_default_latency)
    extra_series: dict[str, Series] = Field(default_factory=dict)
    error_phases: tuple[Phase, ...] = ()
    markers: tuple[Marker, ...] = ()


class DeploySpec(_Strict):
    service: Literal["checkout-service", "payments-service", "inventory-service"]
    minute: float
    message: str = Field(min_length=1, max_length=200)
    deployed_by: str = Field(min_length=1, max_length=40)


class FixtureArtifact(_Strict):
    schema_id: Literal["sentra-fixture/1"] = Field(alias="schema")
    scenario_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    fixture_version: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    seed: int
    services: dict[Literal["checkout-service", "payments-service", "inventory-service"], ServiceSpec]
    deploys: tuple[DeploySpec, ...] = ()


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


@dataclass
class Rendered:
    t0: datetime
    reference_time: datetime
    logs: dict[str, list[tuple[datetime, str, str, str]]] = field(default_factory=dict)  # ts, level, message, trace
    metrics: dict[str, list[tuple[datetime, str, float]]] = field(default_factory=dict)  # ts, name, value
    deploys: list[tuple[str, datetime, str, str, str]] = field(default_factory=list)  # service, ts, sha, msg, by


def _factor(op: Op, minute: float) -> float:
    if op.kind == "level":
        return op.factor if op.start <= minute <= op.end else 1.0
    if op.kind == "ramp":
        if minute < op.start:
            return 1.0
        span = op.end - op.start
        progress = 1.0 if span <= 0 else min(1.0, (minute - op.start) / span)
        return op.factor + (op.factor_end - op.factor) * progress**op.power
    if op.start <= minute <= op.end and op.interval > 0 and (minute - op.start) % op.interval < op.width:
        return op.factor
    return 1.0


def _sample(series: Series, minute: float, rng: random.Random) -> float:
    if isinstance(series.base, tuple):
        low, high = series.base
        value = float(rng.randint(int(low), int(high))) if series.integer else rng.uniform(low, high)
    else:
        value = series.base
    for op in series.ops:
        value *= _factor(op, minute)
    if series.jitter_abs:
        value += rng.uniform(-series.jitter_abs, series.jitter_abs)
    if series.jitter_rel:
        value *= rng.uniform(1 - series.jitter_rel, 1 + series.jitter_rel)
    if series.minimum is not None:
        value = max(series.minimum, value)
    if series.maximum is not None:
        value = min(series.maximum, value)
    return float(round(value)) if series.integer else value


class _Diffuser:
    """Picks among weighted options so each option's count tracks its exact share over any run of picks."""

    def __init__(self, weights: list[float]) -> None:
        total = sum(weights)
        self.shares = [w / total for w in weights]
        self.counts = [0] * len(weights)
        self.picks = 0

    def pick(self) -> int:
        self.picks += 1
        deficits = [share * self.picks - count for share, count in zip(self.shares, self.counts, strict=True)]
        index = max(range(len(deficits)), key=lambda i: (deficits[i], -i))
        self.counts[index] += 1
        return index


class _PhaseState:
    def __init__(self, phase: Phase) -> None:
        self.phase = phase
        self.templates = _Diffuser([t.weight for t in phase.templates])
        self.dims = {name: _Diffuser([o.weight for o in options]) for name, options in phase.dims.items()}

    def message(self, order_id: str) -> str:
        text = self.phase.templates[self.templates.pick()].text
        values = {name: self.phase.dims[name][diff.pick()].text for name, diff in self.dims.items()}
        return text.format(order_id=order_id, **values)


def _order_id(rng: random.Random) -> str:
    return str(rng.randint(10000, 99999))


def _trace(rng: random.Random) -> str:
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def render(artifact: FixtureArtifact, reference_time: datetime) -> Rendered:
    """The whole observable timeline for an artifact, ending at `reference_time`."""
    rng = random.Random(artifact.seed)
    t0 = reference_time - timedelta(minutes=REFERENCE_MINUTES_AFTER_T0)
    out = Rendered(t0=t0, reference_time=reference_time)
    default = ServiceSpec()

    for name in SERVICES:
        spec = artifact.services.get(name, default)
        logs: list[tuple[datetime, str, str, str]] = []
        metrics: list[tuple[datetime, str, float]] = []
        phase_states = [_PhaseState(p) for p in spec.error_phases]

        coarse = range(COARSE_START, COARSE_END + 1, COARSE_STEP)
        for minute in coarse:
            stamp = t0 + timedelta(minutes=minute)
            _emit_metrics(spec, minute, stamp, rng, metrics)

        for minute in range(FINE_START, FINE_END + 1):
            stamp = t0 + timedelta(minutes=minute)
            values = _emit_metrics(spec, minute, stamp, rng, metrics)
            requests, error_rate = values["request_count"], values["error_rate"]

            for _ in range(max(1, round(requests * 0.05))):
                text = BASELINE_INFO_MESSAGES[rng.randrange(len(BASELINE_INFO_MESSAGES))]
                logs.append((stamp, "INFO", text.format(order_id=_order_id(rng)), _trace(rng)))

            active = [s for s in phase_states if s.phase.start <= minute <= s.phase.end]
            for _ in range(round(requests * error_rate)):
                if active:
                    text = active[-1].message(_order_id(rng))
                else:
                    text = BASELINE_ERROR_MESSAGES[rng.randrange(len(BASELINE_ERROR_MESSAGES))]
                logs.append((stamp, "ERROR", text, _trace(rng)))

            for marker in spec.markers:
                count = marker.per_tick if marker.start <= minute <= marker.end else 0
                count += marker.at.count(minute)
                for _ in range(count):
                    logs.append((stamp, marker.level, marker.text.format(order_id=_order_id(rng)), _trace(rng)))

        out.logs[name] = logs
        out.metrics[name] = metrics

    for deploy in artifact.deploys:
        sha = "".join(rng.choices("0123456789abcdef", k=7))
        stamp = t0 + timedelta(minutes=deploy.minute)
        out.deploys.append((deploy.service, stamp, sha, deploy.message, deploy.deployed_by))
    return out


def _emit_metrics(
    spec: ServiceSpec, minute: float, stamp: datetime, rng: random.Random, metrics: list[tuple[datetime, str, float]]
) -> dict[str, float]:
    values = {
        "request_count": _sample(spec.request_count, minute, rng),
        "error_rate": _sample(spec.error_rate, minute, rng),
        "latency_p50_ms": _sample(spec.latency_p50_ms, minute, rng),
    }
    for name, value in values.items():
        metrics.append((stamp, name, value))
    for name in sorted(spec.extra_series):
        metrics.append((stamp, name, _sample(spec.extra_series[name], minute, rng)))
    return values
