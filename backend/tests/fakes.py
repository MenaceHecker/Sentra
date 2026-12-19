from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class FakeSimSystemClient:
    """Stands in for SimSystemClient in ingestion tests, so they don't need
    a real simulated-system server running. Filters by `since` the same way
    the real one does, so pipeline code gets exercised the same way it
    would against the real thing."""

    logs_by_service: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    metrics_by_service: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    deploys_by_service: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    services_by_name: dict[str, dict[str, Any]] = field(default_factory=dict)
    scenarios: list[dict[str, Any]] = field(default_factory=list)
    inject_responses_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    reset_scenario_calls: list[str] = field(default_factory=list)
    inject_scenario_calls: list[str] = field(default_factory=list)
    # Evaluation support. eval_status is what the simulator "reports"; set it
    # to a dict, or give eval_status_hook to compute it per call (it gets the
    # call number, starting at 1). on_get_logs runs at the start of every
    # get_logs call, so a test can pause or fail a fetch part-way.
    eval_status: dict[str, Any] | None = None
    eval_status_hook: Callable[[int], dict[str, Any]] | None = None
    eval_status_calls: int = 0
    on_get_logs: Callable[[str], None] | None = None
    get_logs_calls: list[str] = field(default_factory=list)
    on_get_metrics: Callable[[str], None] | None = None

    def get_eval_status(self) -> dict[str, Any]:
        self.eval_status_calls += 1
        if self.eval_status_hook is not None:
            return self.eval_status_hook(self.eval_status_calls)
        if self.eval_status is None:
            raise RuntimeError("fake simulator has no eval status configured")
        return dict(self.eval_status)

    def get_logs(self, service: str, since: datetime | None = None) -> list[dict[str, Any]]:
        self.get_logs_calls.append(service)
        if self.on_get_logs is not None:
            self.on_get_logs(service)
        return self._filtered(self.logs_by_service.get(service, []), since)

    def get_metrics(self, service: str, since: datetime | None = None) -> list[dict[str, Any]]:
        if self.on_get_metrics is not None:
            self.on_get_metrics(service)
        return self._filtered(self.metrics_by_service.get(service, []), since)

    def get_deploys(self, service: str) -> list[dict[str, Any]]:
        return self.deploys_by_service.get(service, [])

    def get_service(self, service: str) -> dict[str, Any]:
        return self.services_by_name[service]

    def reset_scenario(self, scenario_id: str) -> None:
        self.reset_scenario_calls.append(scenario_id)

    def list_scenarios(self) -> list[dict[str, Any]]:
        return self.scenarios

    def inject_scenario(self, scenario_id: str) -> dict[str, Any]:
        self.inject_scenario_calls.append(scenario_id)
        return self.inject_responses_by_id[scenario_id]

    def close(self) -> None:
        pass

    @staticmethod
    def _filtered(entries: list[dict[str, Any]], since: datetime | None) -> list[dict[str, Any]]:
        if since is None:
            return entries
        return [entry for entry in entries if datetime.fromisoformat(entry["timestamp"]) >= since]
