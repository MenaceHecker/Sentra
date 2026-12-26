"""The Mode A preflight: covers every development scenario, calls no model, changes nothing and prints no
secret (TASKS.md item 10). The simulator is a fake and the database is the test one."""

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from app.agent import provider
from app.config import get_settings
from app.ingestion import sim_client
from evaluation import preflight
from evaluation.selection import load_manifest

BACKEND = Path(__file__).resolve().parents[2]
TOKEN = "preflight-secret-token"
DEVELOPMENT = [e["id"] for e in load_manifest()["scenarios"] if e["split"] == "development"]
HELD_BACK = [e["id"] for e in load_manifest()["scenarios"] if e["split"] == "held_back"]


class Sim:
    def __init__(self, *, missing: tuple[str, ...] = (), directory: bool = True, error: bool = False) -> None:
        self.asked: list[tuple[list[str], list[str]]] = []
        self.missing, self.directory, self.error = missing, directory, error

    def get_eval_readiness(self, *, fixture_ids: list[str], generated_ids: list[str]) -> dict[str, Any]:
        self.asked.append((fixture_ids, generated_ids))
        if self.error:
            raise RuntimeError(f"401 for {TOKEN}")
        return {
            "fixture_dir": self.directory,
            "fixtures": {i: i not in self.missing for i in fixture_ids},
            "generated": {i: i not in self.missing for i in generated_ids},
        }

    def close(self) -> None:
        pass


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch, engine: sa.Engine) -> Any:
    settings = get_settings()
    monkeypatch.setattr(settings, "evaluation_mode", True)
    monkeypatch.setattr(settings, "sim_eval_setup_token", TOKEN)
    monkeypatch.setattr(settings, "evaluation_database_name", engine.url.database)

    def no_model(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the preflight called a model")

    for name in ("call_llm", "call_gemini", "call_openai", "call_claude"):
        monkeypatch.setattr(provider, name, no_model)
    return settings


def run(sim: Sim, engine: sa.Engine, settings: Any) -> dict[str, preflight.Check]:
    scenarios = preflight.selected_scenarios()
    return {c.name: c for c in preflight.run_checks(engine=engine, sim=sim, settings=settings, scenarios=scenarios)}


def test_all_ten_development_scenarios_are_checked_and_pass(configured: Any, engine: sa.Engine) -> None:
    sim = Sim()

    checks = run(sim, engine, configured)

    assert len(DEVELOPMENT) == 10 and all(checks[f"scenario {i}"].ok for i in DEVELOPMENT)
    assert all(c.ok for c in checks.values())
    ((fixtures, generated),) = sim.asked
    assert sorted(fixtures + generated) == sorted(DEVELOPMENT)
    assert not set(fixtures + generated) & set(HELD_BACK)


def test_the_command_passes_and_prints_no_secret(
    configured: Any, engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("app.db.engine", engine)
    monkeypatch.setattr(sim_client, "SimSystemClient", Sim)

    assert preflight.main([]) == 0

    out = capsys.readouterr().out
    assert "PREFLIGHT PASSED: 10 development scenarios, no model called" in out
    assert out.count("PASS scenario ") == 10
    assert TOKEN not in out and str(engine.url) not in out


@pytest.mark.parametrize("requested", [[HELD_BACK[0]], [DEVELOPMENT[0], HELD_BACK[-1]], ["sx-unknown"]])
def test_a_held_back_or_unknown_id_is_refused_before_anything_is_touched(
    requested: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Importing any of these would now fail, so a refusal proves none was reached.
    for module in ("app.db", "app.config", "app.ingestion.sim_client"):
        monkeypatch.setitem(sys.modules, module, None)

    assert preflight.main(["--scenarios", *requested]) == 2
    assert capsys.readouterr().out.startswith("REFUSED: ")


@pytest.mark.parametrize(
    ("setting", "value", "failing"),
    [
        ("evaluation_mode", False, "evaluation_mode"),
        ("sim_eval_setup_token", "", "setup_token"),
        ("evaluation_database_name", "", "database"),
        ("evaluation_database_name", "another_database", "database"),
    ],
)
def test_each_missing_setting_fails_its_own_check(
    configured: Any, engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, setting: str, value: Any, failing: str
) -> None:
    monkeypatch.setattr(configured, setting, value)

    checks = run(Sim(), engine, configured)

    assert checks[failing].ok is False
    assert [i for i in DEVELOPMENT if f"scenario {i}" not in checks] == []


def test_no_token_means_the_simulator_is_not_asked(
    configured: Any, engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(configured, "sim_eval_setup_token", "")
    sim = Sim()

    checks = run(sim, engine, configured)

    assert sim.asked == [] and checks["simulator"].ok is False


def test_a_simulator_problem_fails_every_scenario_without_repeating_the_error(
    configured: Any, engine: sa.Engine
) -> None:
    checks = run(Sim(error=True), engine, configured)

    assert checks["simulator"].ok is False and TOKEN not in " ".join(c.detail for c in checks.values())
    assert all(checks[f"scenario {i}"].ok is False for i in DEVELOPMENT)


def test_an_unusable_fixture_directory_and_a_missing_fixture_are_reported(configured: Any, engine: sa.Engine) -> None:
    checks = run(Sim(missing=("sx-n04",), directory=False), engine, configured)

    assert checks["fixture_dir"].ok is False
    assert checks["scenario sx-n04"].ok is False and checks["scenario sx-n02"].ok is True


def test_an_unreachable_database_does_not_leak_its_address(configured: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    broken = sa.create_engine("postgresql+psycopg://user:hunter2@127.0.0.1:1/eval_db?connect_timeout=2")
    monkeypatch.setattr(configured, "evaluation_database_name", "eval_db")

    check = preflight.check_database(broken, configured)

    assert check.ok is False and check.detail == "the database cannot be reached"


def test_an_empty_database_fails_even_when_nothing_else_has_loaded_the_models(engine: sa.Engine) -> None:
    """Run as the real command does, in a fresh interpreter, against a database with no tables."""
    admin = engine.url.render_as_string(hide_password=False)
    with sa.create_engine(admin, isolation_level="AUTOCOMMIT").connect() as connection:
        connection.execute(sa.text("DROP DATABASE IF EXISTS sentra_preflight_empty"))
        connection.execute(sa.text("CREATE DATABASE sentra_preflight_empty"))
    url = engine.url.set(database="sentra_preflight_empty").render_as_string(hide_password=False)
    script = (
        "import types, sqlalchemy as sa\n"
        "from evaluation import preflight\n"
        f"settings = types.SimpleNamespace(evaluation_database_name='sentra_preflight_empty')\n"
        f"check = preflight.check_database(sa.create_engine({url!r}), settings)\n"
        "print(check.ok, check.detail)\n"
    )
    try:
        done = subprocess.run(
            [sys.executable, "-c", script], cwd=BACKEND, capture_output=True, text=True, timeout=60, check=True
        )
    finally:
        with sa.create_engine(admin, isolation_level="AUTOCOMMIT").connect() as connection:
            connection.execute(sa.text("DROP DATABASE sentra_preflight_empty WITH (FORCE)"))

    assert done.stdout.startswith("False tables are missing")
