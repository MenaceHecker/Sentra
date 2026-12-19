"""The fixture engine, loader, validator and setup path inside the simulator.

Artifacts here are small and hand-written. Nothing refers to a real fixture or decision.
"""

import json
import random
import traceback
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app import fixture_engine as engine
from app import fixture_loader as loader
from app import fixture_validate
from app.config import get_settings
from app.state import store
from fastapi.testclient import TestClient

CANARY = "zq9canary-private-value"
TOKEN = "test-only-token-not-a-secret"
HEADERS = {"X-Eval-Setup-Token": TOKEN}
REF = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
REF_TEXT = "2026-12-20T12:00:00+00:00"
SERVICES = ["checkout-service", "payments-service", "inventory-service"]


def artifact(scenario_id: str = "sx-test", seed: int = 5, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema": "sentra-fixture/1",
        "scenario_id": scenario_id,
        "fixture_version": "v1",
        "seed": seed,
        "services": {
            "checkout-service": {
                "error_rate": {
                    "base": 0.01,
                    "jitter_abs": 0.02,
                    "minimum": 0,
                    "maximum": 1,
                    "ops": [{"kind": "level", "start": 0, "end": 30, "factor": 15}],
                },
                "extra_series": {"dependency_latency_ms": {"base": 40, "jitter_rel": 0.1}},
                "error_phases": [
                    {
                        "start": 0,
                        "end": 30,
                        "templates": [{"text": "call failed instance={inst} order {order_id}", "weight": 1}],
                        "dims": {"inst": [{"text": "a", "weight": 0.75}, {"text": "b", "weight": 0.25}]},
                    }
                ],
                "markers": [
                    {"level": "WARN", "text": "refresh slow", "per_tick": 2},
                    {"level": "INFO", "text": "scheduled run", "start": 0, "end": 30, "at": [0, 15]},
                ],
            }
        },
        "deploys": [
            {"service": "payments-service", "minute": -3, "message": "Adjust handling", "deployed_by": "ci-bot"}
        ],
    }
    data.update(overrides)
    return data


def write(directory: Path, data: dict[str, Any], name: str | None = None) -> Path:
    path = directory / f"{name or data['scenario_id']}.json"
    path.write_text(json.dumps(data))
    return path


def render(data: dict[str, Any]) -> engine.Rendered:
    return engine.render(engine.FixtureArtifact.model_validate_json(json.dumps(data)), REF)


@pytest.fixture
def fixtures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "fixtures-outside-the-repo"
    directory.mkdir()
    monkeypatch.setattr(get_settings(), "fixture_dir", str(directory))
    return directory


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


def test_rendering_is_deterministic_and_seed_dependent() -> None:
    first, second, other = render(artifact()), render(artifact()), render(artifact(seed=6))

    assert first.logs == second.logs and first.metrics == second.metrics and first.deploys == second.deploys
    assert first.logs != other.logs


def test_the_window_has_fine_ticks_and_coarse_history_for_every_service() -> None:
    rendered = render(artifact())

    for service in SERVICES:
        stamps = {t for t, name, _ in rendered.metrics[service] if name == "error_rate"}
        assert len(stamps) == 91 + 132
        assert min(stamps) == rendered.t0 - timedelta(minutes=720)
        assert max(stamps) == REF
        assert min(t for t, *_ in rendered.logs[service]) >= rendered.t0 - timedelta(minutes=60)  # fine ticks only


def test_error_lines_per_tick_equal_the_rounded_metric_product_exactly() -> None:
    rendered = render(artifact())

    for service in SERVICES:
        by_tick: dict[datetime, dict[str, float]] = {}
        for stamp, name, value in rendered.metrics[service]:
            by_tick.setdefault(stamp, {})[name] = value
        errors: dict[datetime, int] = {}
        for stamp, level, *_ in rendered.logs[service]:
            if level == "ERROR":
                errors[stamp] = errors.get(stamp, 0) + 1
        for stamp, values in by_tick.items():
            if stamp >= rendered.t0 - timedelta(minutes=60):
                assert errors.get(stamp, 0) == round(values["request_count"] * values["error_rate"])


def test_dimension_shares_are_exact_within_any_window() -> None:
    rendered = render(artifact())
    lines = [m for t, lvl, m, _ in rendered.logs["checkout-service"] if lvl == "ERROR" and t >= rendered.t0]

    window = lines[:40]
    assert abs(sum("instance=a" in m for m in window) - 30) <= 1  # 75% of 40, to within one line


def test_markers_extra_series_and_deploys_are_rendered() -> None:
    rendered = render(artifact())
    logs = rendered.logs["checkout-service"]

    assert sum(lvl == "WARN" for _, lvl, *_ in logs) == 2 * 91
    assert sorted(round((t - rendered.t0).total_seconds() / 60) for t, lvl, m, _ in logs if m == "scheduled run") == [
        0,
        15,
    ]
    assert {n for _, n, _ in rendered.metrics["checkout-service"]} == {
        *engine.STANDARD_METRICS,
        "dependency_latency_ms",
    }
    assert [(d[0], d[3]) for d in rendered.deploys] == [("payments-service", "Adjust handling")]


def test_a_fixture_never_reads_or_moves_the_global_random_source() -> None:
    random.seed(99)
    expected = random.random()
    random.seed(99)

    render(artifact())

    assert random.random() == expected


def test_the_schema_is_strict() -> None:
    bad_series = artifact()
    bad_series["services"]["checkout-service"]["error_rate"]["base"] = True
    for bad in (artifact(extra_field=1), artifact(seed="5"), artifact(scenario_id="Has Caps"), bad_series):
        with pytest.raises(ValueError):  # noqa: PT011
            engine.FixtureArtifact.model_validate_json(json.dumps(bad))


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


def test_with_nothing_configured_loading_fails_and_there_is_no_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "fixture_dir", "")

    with pytest.raises(loader.FixtureError, match="no fixture directory is configured"):
        loader.load_fixture("sx-test")


def test_a_valid_fixture_loads(fixtures: Path) -> None:
    write(fixtures, artifact())

    assert loader.load_fixture("sx-test").fixture_version == "v1"
    assert loader.list_fixture_ids() == ["sx-test"]


@pytest.mark.parametrize("raw", ["relative/path", "~/x"])
def test_a_relative_directory_is_refused(raw: str) -> None:
    with pytest.raises(loader.FixtureError, match="absolute"):
        loader.fixture_dir(raw)


def test_a_directory_inside_the_application_or_repository_is_refused(tmp_path: Path) -> None:
    link = tmp_path / "looks-external"
    link.symlink_to(loader.APP_ROOT, target_is_directory=True)

    for target in (loader.APP_ROOT, loader.APP_ROOT / "app", link):
        with pytest.raises(loader.FixtureError, match="inside the application or repository"):
            loader.fixture_dir(str(target))


def test_an_artifact_that_is_a_symlink_out_of_the_directory_is_refused_unread(
    fixtures: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(json.dumps(artifact()))
    (fixtures / "sx-test.json").symlink_to(elsewhere)
    (fixtures / "sx-repo.json").symlink_to(loader.APP_ROOT / "pyproject.toml")
    original = Path.read_bytes
    monkeypatch.setattr(
        Path, "read_bytes", lambda self: pytest.fail("read") if "pyproject" in str(self) else original(self)
    )

    with pytest.raises(loader.FixtureError, match="outside the fixture directory"):
        loader.load_fixture("sx-test")
    with pytest.raises(loader.FixtureError, match="inside the application or repository"):
        loader.load_fixture("sx-repo")


@pytest.mark.parametrize("fixture_id", ["../x", "A", "x/y", "", "x" * 80])
def test_an_invalid_id_is_refused(fixtures: Path, fixture_id: str) -> None:
    with pytest.raises(loader.FixtureError, match="valid identifier"):
        loader.load_fixture(fixture_id)


def test_a_file_name_that_disagrees_with_its_scenario_id_is_refused(fixtures: Path) -> None:
    write(fixtures, artifact("sx-other"), name="sx-test")

    with pytest.raises(loader.FixtureError, match="does not match the file name"):
        loader.load_fixture("sx-test")


def _bad_files() -> dict[str, str | bytes]:
    wrong = artifact()
    wrong["seed"] = CANARY
    wrong["services"]["checkout-service"][f"extra-{CANARY}"] = CANARY
    return {
        "schema": json.dumps(wrong),
        "syntax": '{"a": "' + CANARY + '", }',
        "duplicate": '{"a": "' + CANARY + '", "a": 1}',
        "nan": '{"a": NaN, "b": "' + CANARY + '"}',
        "bytes": b'{"a": "' + CANARY.encode() + b'\xff"}',
        "list": f'["{CANARY}"]',
    }


@pytest.mark.parametrize("case", ["schema", "syntax", "duplicate", "nan", "bytes", "list"])
def test_a_bad_file_is_refused_with_no_private_value_anywhere_in_the_error(fixtures: Path, case: str) -> None:
    content = _bad_files()[case]
    path = fixtures / "sx-test.json"
    path.write_bytes(content) if isinstance(content, bytes) else path.write_text(content)

    with pytest.raises(loader.FixtureError) as caught:
        loader.load_fixture("sx-test")

    error = caught.value
    assert error.__cause__ is None and error.__context__ is None
    assert CANARY not in str(error) and CANARY not in "".join(traceback.format_exception(error))


def test_an_oversized_file_is_refused_before_it_is_parsed(fixtures: Path) -> None:
    (fixtures / "sx-test.json").write_text(" " * (loader.MAX_FILE_BYTES + 1))

    with pytest.raises(loader.FixtureError, match="larger than"):
        loader.load_fixture("sx-test")


# ---------------------------------------------------------------------------
# Setup through the API
# ---------------------------------------------------------------------------


@pytest.fixture
def eval_client(
    client: TestClient, fixtures: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[TestClient, None, None]:
    settings = get_settings()
    monkeypatch.setattr(settings, "evaluation_mode", True)
    monkeypatch.setattr(settings, "eval_setup_token", TOKEN)
    yield client


def setup(client: TestClient, **extra: Any):
    body = {"seed": 1, "reference_time": REF_TEXT, "freeze_clock": True, **extra}
    return client.post("/eval/setup", json=body, headers=HEADERS)


def test_setup_with_a_fixture_replaces_everything_and_reports_the_fixture(
    eval_client: TestClient, fixtures: Path
) -> None:
    write(fixtures, artifact())

    response = setup(eval_client, fixture_id="sx-test")

    assert response.status_code == 200
    body = response.json()
    assert (body["fixture_id"], body["fixture_version"], body["baseline_ticks"]) == ("sx-test", "v1", 91)
    assert body["tick_interval_seconds"] == 60.0 and body["ready"] is True
    assert store.fixture_id == "sx-test" and all(s.active_scenario is None for s in store.services.values())
    served = eval_client.get("/services/checkout-service/metrics", params={"metric_name": "error_rate", "limit": 5000})
    assert len(served.json()) == 91 + 132
    assert eval_client.get("/services").json()[0]["active_scenario_id"] is None


def test_a_fixture_setup_is_repeatable_and_a_to_b_to_a_leaves_nothing_behind(
    eval_client: TestClient, fixtures: Path
) -> None:
    write(fixtures, artifact())
    first = setup(eval_client, fixture_id="sx-test").json()
    first_state = store.normalized_snapshot(REF)

    write(fixtures, artifact(seed=6))
    middle = setup(eval_client, fixture_id="sx-test").json()
    middle_state = store.normalized_snapshot(REF)

    write(fixtures, artifact())
    last = setup(eval_client, fixture_id="sx-test").json()

    assert first["snapshot_hash"] == last["snapshot_hash"] != middle["snapshot_hash"]
    assert store.normalized_snapshot(REF) == first_state != middle_state
    assert last["generation"] == first["generation"] + 2


def test_a_plain_setup_after_a_fixture_clears_the_fixture(eval_client: TestClient, fixtures: Path) -> None:
    write(fixtures, artifact())
    setup(eval_client, fixture_id="sx-test")

    body = setup(eval_client).json()

    assert body["fixture_id"] is None and body["baseline_ticks"] == 30 and store.fixture_id is None
    assert eval_client.post("/eval/tick", json={"count": 1}, headers=HEADERS).status_code == 200


def test_ticks_are_refused_while_a_fixture_is_loaded(eval_client: TestClient, fixtures: Path) -> None:
    write(fixtures, artifact())
    setup(eval_client, fixture_id="sx-test")

    assert eval_client.post("/eval/tick", json={"count": 1}, headers=HEADERS).status_code == 409


def test_a_failed_fixture_setup_leaves_nothing_ready_and_the_old_data_untouched(
    eval_client: TestClient, fixtures: Path
) -> None:
    write(fixtures, artifact())
    setup(eval_client, fixture_id="sx-test")
    before = store.normalized_snapshot(REF)

    missing = setup(eval_client, fixture_id="sx-missing")
    unfrozen = setup(eval_client, fixture_id="sx-test", freeze_clock=False)
    (fixtures / "sx-test.json").write_text('{"schema": "wrong"}')
    broken = setup(eval_client, fixture_id="sx-test")

    assert (missing.status_code, unfrozen.status_code, broken.status_code) == (422, 422, 422)
    assert store.normalized_snapshot(REF) == before
    assert eval_client.get("/eval/status", headers=HEADERS).json()["ready"] is False
    assert "wrong" not in broken.text


def test_the_existing_generator_path_is_unchanged_without_a_fixture(eval_client: TestClient) -> None:
    body = setup(eval_client, baseline_ticks=10).json()

    assert body["fixture_id"] is None and body["baseline_ticks"] == 10 and body["tick_interval_seconds"] == 2.0
    assert all(s["metrics"] == 30 for s in body["services"].values())


# ---------------------------------------------------------------------------
# Validator
# ---------------------------------------------------------------------------


def test_the_validator_accepts_a_good_artifact(fixtures: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write(fixtures, artifact())

    assert fixture_validate.main(["--dir", str(fixtures), "--expect", "sx-test"]) == 0

    assert capsys.readouterr().out.startswith("OK: 1 fixture")


def test_the_validator_reports_a_missing_expected_fixture_by_id(
    fixtures: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(fixtures, artifact())

    assert fixture_validate.main(["--dir", str(fixtures), "--expect", "sx-test,sx-gone"]) == 1

    assert "sx-gone: no fixture file" in capsys.readouterr().out


def test_the_validator_checks_the_manifest_split(
    fixtures: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"scenarios": [{"id": "sx-test", "split": "held_back"}, {"id": "sx-no", "split": "held_back"}]})
    )
    write(fixtures, artifact())

    code = fixture_validate.main(["--dir", str(fixtures), "--manifest", str(manifest), "--split", "held_back"])

    assert code == 1 and "sx-no: no fixture file" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        (
            lambda d: d["services"]["checkout-service"]["error_phases"][0]["templates"][0].update(
                text="root cause: " + CANARY
            ),
            "labels",
        ),
        (lambda d: d["deploys"][0].update(message="benchmark change " + CANARY), "labels"),
        (
            lambda d: d["services"]["checkout-service"]["markers"].append(
                {"level": "ERROR", "text": "extra " + CANARY, "per_tick": 1}
            ),
            "structure",
        ),
        (
            lambda d: d["services"]["checkout-service"]["markers"].append(
                {"level": "WARN", "text": "many", "per_tick": 20, "start": -60, "end": 30}
            ),
            "limits",
        ),
    ],
)
def test_the_validator_catches_each_kind_of_problem_without_printing_the_content(
    fixtures: Path, capsys: pytest.CaptureFixture[str], edit: Any, expected: str
) -> None:
    data = artifact()
    edit(data)
    write(fixtures, data)

    assert fixture_validate.main(["--dir", str(fixtures)]) == 1

    out = capsys.readouterr().out
    assert expected in out and CANARY not in out and "root cause" not in out


def test_the_validator_is_deterministic(fixtures: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write(fixtures, artifact())
    runs = []
    for _ in range(2):
        fixture_validate.main(["--dir", str(fixtures)])
        runs.append(capsys.readouterr().out)

    assert runs[0] == runs[1]


def test_the_validator_fails_with_nothing_configured(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(get_settings(), "fixture_dir", "")

    assert fixture_validate.main([]) == 1
    assert "no fixture directory is configured" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Review round 1: redacted locations, placeholders, service names
# ---------------------------------------------------------------------------


def _private_key_artifacts() -> dict[str, dict[str, Any]]:
    keyed = artifact()
    keyed["services"][f"svc-{CANARY}"] = {}
    dims = artifact()
    dims["services"]["checkout-service"]["error_phases"][0]["dims"][f"dim-{CANARY}"] = [{"text": "x", "weight": -1}]
    series = artifact()
    series["services"]["checkout-service"]["extra_series"][f"series-{CANARY}"] = {"base": "x"}
    return {"service": keyed, "dim": dims, "series": series}


@pytest.mark.parametrize("case", ["service", "dim", "series"])
def test_an_author_chosen_key_is_never_repeated_in_an_error_or_the_setup_response(
    eval_client: TestClient, fixtures: Path, case: str
) -> None:
    write(fixtures, _private_key_artifacts()[case])

    with pytest.raises(loader.FixtureError) as caught:
        loader.load_fixture("sx-test")
    response = setup(eval_client, fixture_id="sx-test")

    assert CANARY not in str(caught.value) and CANARY not in response.text
    assert response.status_code == 422 and "<key>" in response.text


def _placeholder_artifacts() -> dict[str, dict[str, Any]]:
    cases = {}
    for name, text in {
        "undefined": f"call failed {{{CANARY}}}",
        "numbered": "call failed {0}",
        "attribute": "call failed {order_id.__class__}",
        "index": "call failed {order_id[0]}",
        "spec": "call failed {order_id:>{order_id}}",
        "conversion": "call failed {order_id!r}",
        "stray": "call failed } " + CANARY,
    }.items():
        data = artifact()
        data["services"]["checkout-service"]["error_phases"][0]["templates"][0]["text"] = text
        cases[name] = data
    marker = artifact()
    marker["services"]["checkout-service"]["markers"][0]["text"] = f"slow {{{CANARY}}}"
    cases["marker"] = marker
    return cases


@pytest.mark.parametrize(
    "case", ["undefined", "numbered", "attribute", "index", "spec", "conversion", "stray", "marker"]
)
def test_a_template_with_a_placeholder_that_is_not_allowed_is_refused_without_its_text(
    eval_client: TestClient, fixtures: Path, case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    write(fixtures, _placeholder_artifacts()[case])

    response = setup(eval_client, fixture_id="sx-test")
    code = fixture_validate.main(["--dir", str(fixtures)])

    assert response.status_code == 422 and CANARY not in response.text
    out = capsys.readouterr().out
    assert code == 1 and CANARY not in out and "Traceback" not in out


def test_a_render_failure_is_a_fixed_message_in_the_response_and_the_validator(
    eval_client: TestClient, fixtures: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.routers import eval_setup as module

    def explode(*_a: Any, **_k: Any) -> None:
        raise KeyError(CANARY)

    write(fixtures, artifact())
    monkeypatch.setattr(module, "render", explode)
    monkeypatch.setattr(fixture_validate, "render", explode)

    response = setup(eval_client, fixture_id="sx-test")
    code = fixture_validate.main(["--dir", str(fixtures)])

    assert response.status_code == 422 and CANARY not in response.text
    out = capsys.readouterr().out
    assert code == 1 and CANARY not in out and "could not be rendered" in out
    assert eval_client.get("/eval/status", headers=HEADERS).json()["ready"] is False


def test_an_unexpected_failure_while_building_a_fixture_is_not_echoed(
    eval_client: TestClient, fixtures: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.routers import eval_setup as module

    def explode(*_a: Any, **_k: Any) -> None:
        raise RuntimeError(CANARY)

    write(fixtures, artifact())
    monkeypatch.setattr(module, "seed_deploy_history", explode)

    response = setup(eval_client, fixture_id="sx-test")

    assert response.status_code == 500 and CANARY not in response.text


def test_a_misspelled_service_name_is_refused_not_silently_ignored(eval_client: TestClient, fixtures: Path) -> None:
    data = artifact()
    data["services"]["checkout-servcie"] = data["services"].pop("checkout-service")
    write(fixtures, data)

    assert setup(eval_client, fixture_id="sx-test").status_code == 422
    assert fixture_validate.main(["--dir", str(fixtures)]) == 1


def _chain(error: BaseException | None) -> list[BaseException]:
    seen: list[BaseException] = []
    while error is not None and error not in seen:
        seen.append(error)
        error = error.__cause__ or error.__context__
    return seen


def test_the_setup_failure_responses_keep_no_underlying_exception(
    fixtures: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Called directly, so the raised HTTPException itself can be inspected: nothing is chained to it."""
    from app.routers import eval_setup as module
    from fastapi import HTTPException

    request = module.SetupRequest(seed=1, reference_time=REF, freeze_clock=True, fixture_id="sx-test")

    def explode(*_a: Any, **_k: Any) -> None:
        raise KeyError(CANARY)

    def failure() -> HTTPException:
        with pytest.raises(HTTPException) as caught:
            module.setup(request)
        return caught.value

    write(fixtures, artifact())
    with monkeypatch.context() as patched:
        patched.setattr(module, "seed_deploy_history", explode)
        unexpected = failure()
    (fixtures / "sx-test.json").write_text(f'{{"schema": "{CANARY}"}}')
    invalid = failure()

    assert (unexpected.status_code, invalid.status_code) == (500, 422)
    for error in (unexpected, invalid):
        assert error.__cause__ is None and error.__context__ is None
        assert CANARY not in str(error.detail) and all(CANARY not in repr(link) for link in _chain(error))
