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


EVAL_SERVICES = ["checkout-service", "payments-service", "inventory-service"]


@dataclass
class FakeEvalSimulator(FakeSimSystemClient):
    """An in-memory stand-in for the simulator's evaluation setup.

    eval_setup() replaces the simulator's data with a deterministic baseline
    built from the seed, bumps the generation, and answers the way the real
    one does. The same seed always gives the same baseline, so two setups
    with one seed are equivalent, and different seeds carry different
    signatures (every message names its seed). Tests can break any field of
    the response or the status, or hook a call, to exercise a failure stage.
    """

    generation: int = 0
    ready: bool = True
    setup_calls: list[dict[str, Any]] = field(default_factory=list)
    # field -> replacement value for the setup response; _DROP removes the field
    response_overrides: dict[str, Any] = field(default_factory=dict)
    status_overrides: dict[str, Any] = field(default_factory=dict)
    on_setup: Callable[[dict[str, Any]], None] | None = None
    setup_error: Exception | None = None
    current_hash: str = ""

    DROP = object()

    def eval_setup(self, **kwargs: Any) -> dict[str, Any]:
        self.setup_calls.append(kwargs)
        if self.on_setup is not None:
            self.on_setup(kwargs)
        if self.setup_error is not None:
            raise self.setup_error
        self.generation += 1
        self._build(kwargs)
        response: dict[str, Any] = {
            "ready": True,
            "generation": self.generation,
            "seed": kwargs["seed"],
            "reference_time": kwargs["reference_time"].isoformat(),
            "baseline_ticks": kwargs.get("baseline_ticks", 30),
            "tick_interval_seconds": kwargs.get("tick_interval_seconds", 2.0),
            "freeze_clock": kwargs.get("freeze_clock", False),
            "snapshot_hash": self.current_hash,
            "services": {
                name: {
                    "logs": len(self.logs_by_service[name]),
                    "metrics": len(self.metrics_by_service[name]),
                    "deploys": len(self.deploys_by_service[name]),
                }
                for name in EVAL_SERVICES
            },
        }
        for key, value in self.response_overrides.items():
            if value is self.DROP:
                response.pop(key, None)
            else:
                response[key] = value
        return response

    def get_eval_status(self) -> dict[str, Any]:
        self.eval_status_calls += 1
        if self.eval_status_hook is not None:
            return self.eval_status_hook(self.eval_status_calls)
        status = {"ready": self.ready, "generation": self.generation, "snapshot_hash": self.current_hash}
        for key, value in self.status_overrides.items():
            if value is self.DROP:
                status.pop(key, None)
            else:
                status[key] = value
        return status

    def _build(self, kwargs: dict[str, Any]) -> None:
        import hashlib
        import json
        from datetime import timedelta

        seed = kwargs["seed"]
        reference: datetime = kwargs["reference_time"]
        ticks = kwargs.get("baseline_ticks", 30)
        interval = timedelta(seconds=kwargs.get("tick_interval_seconds", 2.0))
        deploys = kwargs.get("deploys_per_service", 6)
        self.logs_by_service, self.metrics_by_service, self.deploys_by_service = {}, {}, {}
        for service in EVAL_SERVICES:
            logs, metrics, deploy_list = [], [], []
            for index in range(ticks):
                stamp = reference - interval * (ticks - 1 - index)
                for level in ("INFO", "ERROR"):
                    logs.append(
                        {
                            "timestamp": stamp.isoformat(),
                            "level": level,
                            "message": f"sig-{seed} {service} {level} tick {index}",
                            "trace_id": f"{seed}-{service}-{level}-{index}",
                        }
                    )
                for name, value in (
                    ("request_count", 50.0),
                    ("error_rate", 0.01 * (seed % 7)),
                    ("latency_p50_ms", 110.0),
                ):
                    metrics.append({"timestamp": stamp.isoformat(), "metric_name": name, "value": value})
            for index in range(deploys):
                sha = hashlib.sha1(f"{seed}-{service}-{index}".encode()).hexdigest()[:7]
                deploy_list.append(
                    {
                        "sha": sha,
                        "message": f"sig-{seed} deploy {index}",
                        "deployed_at": (reference - timedelta(hours=7 * (index + 1))).isoformat(),
                        "deployed_by": "alice",
                    }
                )
            self.logs_by_service[service] = logs
            self.metrics_by_service[service] = metrics
            self.deploys_by_service[service] = deploy_list
        payload = json.dumps(
            [self.logs_by_service, self.metrics_by_service, self.deploys_by_service, kwargs["seed"]],
            sort_keys=True,
            default=str,
        )
        self.current_hash = hashlib.sha256(payload.encode()).hexdigest()
