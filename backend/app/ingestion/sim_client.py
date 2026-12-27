from datetime import datetime
from typing import Any, Protocol

import httpx

from app.config import get_settings


class SimSystemClientProtocol(Protocol):
    """What the ingestion pipeline actually needs from a sim-system client.
    Tests implement this with an in-memory fake instead of hitting a real
    HTTP server."""

    def get_logs(self, service: str, since: datetime | None = None) -> list[dict[str, Any]]: ...
    def get_metrics(self, service: str, since: datetime | None = None) -> list[dict[str, Any]]: ...
    def get_deploys(self, service: str) -> list[dict[str, Any]]: ...


class SimulatorSetupError(RuntimeError):
    """The simulator did not confirm an evaluation setup or status request.

    Raised for anything but an exact HTTP 200, including other 2xx codes, so a
    proxy or a changed contract can't pass for a completed setup.
    """


class SimEvalClientProtocol(SimSystemClientProtocol, Protocol):
    """What evaluation ingestion needs on top of the ordinary client: the
    simulator's generation and readiness, so ingestion can refuse to run
    against a setup it did not expect."""

    def get_eval_status(self) -> dict[str, Any]: ...


class SimSetupClientProtocol(SimEvalClientProtocol, Protocol):
    """What the setup orchestration needs: everything evaluation ingestion
    needs, plus the simulator's setup call. The real client raises
    SimulatorSetupError for anything but an exact 200 with ready true."""

    def eval_setup(
        self,
        *,
        seed: int,
        reference_time: datetime,
        baseline_ticks: int = ...,
        tick_interval_seconds: float = ...,
        deploys_per_service: int = ...,
        freeze_clock: bool = ...,
        fixture_id: str | None = ...,
    ) -> dict[str, Any]: ...


class SimSystemClient:
    """Thin sync HTTP client over the simulated system's API. Kept
    deliberately simple and synchronous so the ingestion pipeline is easy
    to unit test with a fake in place of this, no async test machinery
    needed. The background loop that uses this in main.py runs it in a
    thread so it doesn't block the event loop."""

    def __init__(self, base_url: str | None = None) -> None:
        settings = get_settings()
        self._client = httpx.Client(base_url=(base_url or settings.sim_system_base_url).rstrip("/"), timeout=10.0)

    def close(self) -> None:
        self._client.close()

    def list_services(self) -> list[dict[str, Any]]:
        return self._get("/services")

    def get_logs(self, service: str, since: datetime | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": 2000}
        if since is not None:
            params["start_time"] = since.isoformat()
        return self._get(f"/services/{service}/logs", params=params)

    def get_metrics(self, service: str, since: datetime | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": 5000}
        if since is not None:
            params["start_time"] = since.isoformat()
        return self._get(f"/services/{service}/metrics", params=params)

    def get_deploys(self, service: str) -> list[dict[str, Any]]:
        return self._get(f"/services/{service}/deploys")

    def get_service(self, service: str) -> dict[str, Any]:
        """Single-service detail, including active_scenario_id. Used by the
        approval workflow to find what's actually degrading a service
        before trying to clear it (see app/tools/side_effecting.py)."""
        response = self._client.get(f"/services/{service}")
        response.raise_for_status()
        return response.json()

    def reset_scenario(self, scenario_id: str) -> None:
        """Clears whatever failure scenario is active, the only real lever
        the simulated system exposes for an approved action to pull."""
        response = self._client.post(f"/scenarios/{scenario_id}/reset")
        response.raise_for_status()

    def list_scenarios(self) -> list[dict[str, Any]]:
        return self._get("/scenarios")

    def inject_scenario(self, scenario_id: str) -> dict[str, Any]:
        """Used by the dashboard's "trigger incident" flow, so a reviewer
        can start a seeded failure themselves instead of needing to curl
        the simulated system directly."""
        response = self._client.post(f"/scenarios/{scenario_id}/inject")
        response.raise_for_status()
        return response.json()

    def eval_setup(
        self,
        *,
        seed: int,
        reference_time: datetime,
        baseline_ticks: int = 30,
        tick_interval_seconds: float = 2.0,
        deploys_per_service: int = 6,
        freeze_clock: bool = False,
        fixture_id: str | None = None,
        token: str | None = None,
    ) -> dict[str, Any]:
        """Asks the simulator to restore a seeded baseline (harness only).

        Success is exactly HTTP 200 with ready true. Any other status, or a
        200 that does not say ready, raises SimulatorSetupError, and the
        caller must stop.
        """
        body = {
            "seed": seed,
            "reference_time": reference_time.isoformat(),
            "baseline_ticks": baseline_ticks,
            "tick_interval_seconds": tick_interval_seconds,
            "deploys_per_service": deploys_per_service,
            "freeze_clock": freeze_clock,
        }
        if fixture_id is not None:
            body["fixture_id"] = fixture_id
        response = self._client.post("/eval/setup", json=body, headers=self._eval_headers(token))
        payload = self._exact_200(response, "setup")
        if payload.get("ready") is not True:
            raise SimulatorSetupError("simulator setup answered 200 but did not report ready")
        return payload

    def get_eval_status(self, token: str | None = None) -> dict[str, Any]:
        response = self._client.get("/eval/status", headers=self._eval_headers(token))
        return self._exact_200(response, "status")

    def get_eval_readiness(self, *, fixture_ids: list[str], generated_ids: list[str]) -> dict[str, Any]:
        """Read only: whether the simulator could set up each of these scenarios (harness preflight)."""
        params = {"fixture_id": fixture_ids, "generated_id": generated_ids}
        response = self._client.get("/eval/readiness", params=params, headers=self._eval_headers(None))
        return self._exact_200(response, "readiness")

    def eval_tick(self, count: int = 1, token: str | None = None) -> dict[str, Any]:
        response = self._client.post("/eval/tick", json={"count": count}, headers=self._eval_headers(token))
        return self._exact_200(response, "tick")

    @staticmethod
    def _eval_headers(token: str | None) -> dict[str, str]:
        credential = token if token is not None else get_settings().sim_eval_setup_token
        return {"X-Eval-Setup-Token": credential}

    @staticmethod
    def _exact_200(response: httpx.Response, what: str) -> dict[str, Any]:
        if response.status_code != 200:
            raise SimulatorSetupError(f"simulator {what} returned HTTP {response.status_code}, expected exactly 200")
        return response.json()

    def _get(self, path: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        response = self._client.get(path, params=params)
        response.raise_for_status()
        return response.json()
