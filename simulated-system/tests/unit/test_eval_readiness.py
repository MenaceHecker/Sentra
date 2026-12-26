"""The preflight's read-only route: token protected, reports booleans only and changes nothing."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from app.config import get_settings
from app.main import app
from app.state import store
from fastapi.testclient import TestClient

TOKEN = "readiness-token"
HEADERS = {"X-Eval-Setup-Token": TOKEN}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    settings = get_settings()
    monkeypatch.setattr(settings, "evaluation_mode", True)
    monkeypatch.setattr(settings, "eval_setup_token", TOKEN)
    monkeypatch.setattr(settings, "fixture_dir", str(tmp_path))
    artifact = {
        "schema": "sentra-fixture/1",
        "scenario_id": "sx-n02",
        "fixture_version": "t1",
        "seed": 1,
        "services": {},
        "deploys": [],
    }
    (tmp_path / "sx-n02.json").write_text(json.dumps(artifact))
    (tmp_path / "sx-n04.json").write_text("{}")
    return TestClient(app)


def ask(client: TestClient, headers: dict[str, str] | None = None) -> object:
    params = {"fixture_id": ["sx-n02", "sx-n04", "sx-n07"], "generated_id": ["checkout-500s", "nope"]}
    return client.get("/eval/readiness", params=params, headers=HEADERS if headers is None else headers)


def test_it_reports_what_could_be_set_up_and_changes_nothing(client: TestClient) -> None:
    at = datetime(2026, 1, 1, tzinfo=UTC)
    before = (store.ready, store.generation, store.fixture_id, store.snapshot_hash(at))

    response = ask(client)

    assert response.status_code == 200
    assert response.json() == {
        "fixture_dir": True,
        "fixtures": {"sx-n02": True, "sx-n04": False, "sx-n07": False},
        "generated": {"checkout-500s": True, "nope": False},
    }
    assert (store.ready, store.generation, store.fixture_id, store.snapshot_hash(at)) == before


def test_an_unset_fixture_directory_is_reported(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "fixture_dir", "")

    body = ask(client).json()

    assert body["fixture_dir"] is False and not any(body["fixtures"].values())


@pytest.mark.parametrize(("headers", "status"), [({}, 401), ({"X-Eval-Setup-Token": "wrong"}, 401)])
def test_it_needs_the_token(client: TestClient, headers: dict[str, str], status: int) -> None:
    assert ask(client, headers).status_code == status


def test_it_does_not_exist_outside_evaluation_mode(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "evaluation_mode", False)

    assert ask(client).status_code == 404
