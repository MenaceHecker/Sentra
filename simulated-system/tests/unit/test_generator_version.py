"""The generated scenarios' declared version is only useful if it changes when their output does."""

import hashlib
import json

from app.generator import GENERATOR_VERSION
from app.scenarios import SCENARIOS
from fastapi.testclient import TestClient

from tests.unit.test_eval_setup import HEADERS, REFERENCE, eval_client  # noqa: F401

PINNED = ("g1", "dfed7a686a3f5a73793c610277c3e314fa3e08d80955f42cfbfa363409ec4256")


def test_a_generated_setup_reports_the_generator_version(eval_client: TestClient) -> None:  # noqa: F811
    body = eval_client.post("/eval/setup", json={"seed": 1, "reference_time": REFERENCE}, headers=HEADERS).json()

    assert (body["fixture_id"], body["fixture_version"]) == (None, GENERATOR_VERSION)


def test_the_seeded_output_of_every_generated_scenario_matches_the_pinned_version(
    eval_client: TestClient,  # noqa: F811
) -> None:
    seen: list[object] = []
    for scenario_id in sorted(SCENARIOS):
        setup = {"seed": 7, "reference_time": REFERENCE, "freeze_clock": True}
        assert eval_client.post("/eval/setup", json=setup, headers=HEADERS).status_code == 200
        assert eval_client.post(f"/scenarios/{scenario_id}/inject").status_code == 201
        assert eval_client.post("/eval/tick", json={"count": 20}, headers=HEADERS).status_code == 200
        for service in ("checkout-service", "payments-service", "inventory-service"):
            for kind in ("logs", "metrics", "deploys"):
                response = eval_client.get(f"/services/{service}/{kind}")
                assert response.status_code == 200
                seen.append(response.json())

    digest = hashlib.sha256(json.dumps(seen, sort_keys=True).encode()).hexdigest()

    # If this fails the generated evidence changed: raise GENERATOR_VERSION and pin the new pair.
    assert (GENERATOR_VERSION, digest) == PINNED
