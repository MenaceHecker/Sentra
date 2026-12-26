"""Test support for fixtures: loads the simulator's fixture engine on its own, builds synthetic
artifacts, and reads a rendered world the way the diagnostic tools do (minutes relative to T0)."""

import importlib.util
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean
from typing import Any

from evaluator.fixture_generators import GENERATORS

ENGINE_PATH = Path(__file__).resolve().parents[2] / "simulated-system" / "app" / "fixture_engine.py"
REFERENCE = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


def _load_engine() -> Any:
    name = "sim_fixture_engine"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ENGINE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


engine = _load_engine()

PRE, ONSET = (-60, -5), (0, 30)
BUCKETS = {"S1": (5, 10), "S2": (15, 20), "S3": (25, 30)}


class World:
    """A rendered fixture, read by minute relative to T0."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.artifact = engine.FixtureArtifact.model_validate_json(__import__("json").dumps(data))
        self.rendered = engine.render(self.artifact, REFERENCE)
        self.t0 = self.rendered.t0

    def minute(self, stamp: datetime) -> float:
        return (stamp - self.t0).total_seconds() / 60

    def metric(self, service: str, name: str, start: float, end: float) -> list[tuple[float, float]]:
        """Points with start <= minute <= end, oldest first."""
        return [
            (self.minute(t), v)
            for t, n, v in self.rendered.metrics[service]
            if n == name and start <= self.minute(t) <= end
        ]

    def values(self, service: str, name: str, start: float, end: float) -> list[float]:
        return [v for _, v in self.metric(service, name, start, end)]

    def mean(self, service: str, name: str, window: tuple[float, float]) -> float:
        return mean(self.values(service, name, *window))

    def logs(
        self, service: str, level: str | None, start: float, end: float, *, closed: bool = False
    ) -> list[tuple[float, str]]:
        """Lines with start <= minute < end (a bucket), or <= end when closed."""
        found = []
        for stamp, lvl, message, _ in self.rendered.logs[service]:
            minute = self.minute(stamp)
            inside = start <= minute <= end if closed else start <= minute < end
            if inside and (level is None or lvl == level):
                found.append((minute, message))
        return found

    def deploys(self, service: str) -> list[tuple[float, str]]:
        return sorted((self.minute(t), msg) for s, t, _sha, msg, _by in self.rendered.deploys if s == service)

    def expected_error_lines(self, service: str, start: float, end: float) -> int:
        """Sum over ticks in a bucket of round(request_count x error_rate)."""
        reqs = dict(self.metric(service, "request_count", start, end - 1e-9))
        errs = dict(self.metric(service, "error_rate", start, end - 1e-9))
        return sum(round(reqs[m] * errs[m]) for m in reqs)

    def onset(self, service: str, name: str = "error_rate") -> int | None:
        """First minute whose trailing 3-point mean is at least 0.04 above (error_rate) or 2x (other) the PRE
        mean, and stays there for the rest of ONSET."""
        pre = self.mean(service, name, PRE)
        threshold = pre + 0.04 if name == "error_rate" else 2 * pre
        points = dict(self.metric(service, name, -5, 30))
        trailing = {m: mean(points[k] for k in (m - 2, m - 1, m)) for m in range(-3, 31)}
        for minute in range(-3, 31):
            if all(trailing[m] >= threshold for m in range(minute, 31)):
                return minute
        return None


def build(scenario_id: str, candidate: str, version: str = "d1") -> World:
    generator = GENERATORS[scenario_id]
    return World(generator(candidate, version))


def norm(message: str) -> str:
    """A message with its digits collapsed, so order ids do not make every line unique."""
    return re.sub(r"\d+", "#", message)


def share(lines: list[tuple[float, str]], needle: str) -> float:
    return sum(needle in message for _, message in lines) / len(lines) if lines else 0.0


def top_share(lines: list[tuple[float, str]]) -> float:
    counts: dict[str, int] = {}
    for _, message in lines:
        counts[norm(message)] = counts.get(norm(message), 0) + 1
    return max(counts.values()) / len(lines) if lines else 0.0


def token_shares(lines: list[tuple[float, str]], token: str) -> dict[str, float]:
    """Share of lines by the value after `token=`; lines without the token are counted under ''."""
    counts: dict[str, int] = {}
    for _, message in lines:
        value = ""
        for part in message.replace(",", " ").split():
            if part.startswith(token + "="):
                value = part.split("=", 1)[1]
        counts[value] = counts.get(value, 0) + 1
    return {v: c / len(lines) for v, c in counts.items()}
