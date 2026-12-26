"""Checks that a Mode A collection could start, without calling any model or changing anything.

    cd backend && source .venv/bin/activate
    python -m evaluation.preflight

It reads the backend's settings, looks at the evaluation database and asks the running simulator whether
each development scenario could be set up. It runs no setup, injection, ingestion or investigation.
Held-back scenarios are refused before the database or the simulator is touched. Output is check names,
scenario ids and fixed messages only, never a token, path, database URL or fixture value.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from evaluation.selection import Scenario, SelectionError, select_attempts


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def selected_scenarios(requested: list[str] | None = None) -> list[Scenario]:
    """The development scenarios to check. Raises SelectionError for anything held back or unknown."""
    plan, _version = select_attempts(requested, repeats=1, phase=1)
    return [attempt.scenario for attempt in plan]


def check_settings(settings: Any) -> list[Check]:
    on = bool(settings.evaluation_mode)
    token = bool(settings.sim_eval_setup_token)
    return [
        Check("evaluation_mode", on, "on" if on else "EVALUATION_MODE is not true for the backend"),
        Check("setup_token", token, "configured" if token else "SIM_EVAL_SETUP_TOKEN is not set for the backend"),
    ]


def check_database(engine: Any, settings: Any) -> Check:
    import app.models  # noqa: F401 -- registers the tables on Base.metadata, or none would look missing
    from app.db import Base
    from sqlalchemy import inspect, text

    def result(ok: bool, detail: str) -> Check:
        return Check("database", ok, detail)

    dedicated = settings.evaluation_database_name
    if not dedicated:
        return result(False, "EVALUATION_DATABASE_NAME is not set")
    if engine.url.database != dedicated:
        return result(False, "DATABASE_URL does not point at the database named by EVALUATION_DATABASE_NAME")
    try:
        with engine.connect() as connection:
            current = connection.execute(text("SELECT current_database()")).scalar()
            tables = set(inspect(connection).get_table_names())
    except Exception:
        return result(False, "the database cannot be reached")  # the error could hold the URL and password
    if current != dedicated:
        return result(False, "the connection is to a different database")
    if set(Base.metadata.tables) - tables:
        return result(False, "tables are missing, run alembic upgrade head against this database")
    return result(True, "dedicated, reachable and has every table")


def check_simulator(sim: Any, settings: Any, scenarios: list[Scenario]) -> list[Check]:
    """One read-only request. Every selected scenario gets a line, whatever happens."""

    def unchecked(problem: str) -> list[Check]:
        rows = [Check(f"scenario {s.scenario_id}", False, "not checked") for s in scenarios]
        return [Check("simulator", False, problem), Check("fixture_dir", False, "not checked"), *rows]

    if not settings.sim_eval_setup_token:
        return unchecked("not asked, because there is no setup token to send")
    fixtures = [s.scenario_id for s in scenarios if s.kind == "fixture"]
    generated = [s.scenario_id for s in scenarios if s.kind == "generator"]
    try:
        answer = sim.get_eval_readiness(fixture_ids=fixtures, generated_ids=generated)
        found = {**answer["fixtures"], **answer["generated"]}
        directory = answer["fixture_dir"] is True
    except Exception:
        return unchecked(
            "no usable answer: check that it is running this version, has EVALUATION_MODE=true and has an "
            "EVAL_SETUP_TOKEN matching SIM_EVAL_SETUP_TOKEN"
        )
    rows = [Check("simulator", True, "evaluation mode on and token accepted")]
    usable = "usable" if directory else "FIXTURE_DIR is unset or unusable for the simulator"
    rows.append(Check("fixture_dir", directory or not fixtures, usable))
    for s in scenarios:
        ok = found.get(s.scenario_id) is True
        ready = "fixture loads and renders" if s.kind == "fixture" else "generator scenario exists"
        rows.append(Check(f"scenario {s.scenario_id}", ok, ready if ok else f"{s.kind} is not available"))
    return rows


def run_checks(*, engine: Any, sim: Any, settings: Any, scenarios: list[Scenario]) -> list[Check]:
    return [
        *check_settings(settings),
        check_database(engine, settings),
        *check_simulator(sim, settings, scenarios),
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluation.preflight", description=__doc__.splitlines()[0])
    parser.add_argument("--scenarios", nargs="*", default=None, help="default: the ten development scenarios")
    args = parser.parse_args(argv)
    try:
        scenarios = selected_scenarios(args.scenarios)
    except SelectionError as exc:
        print(f"REFUSED: {exc}")
        return 2

    # Imported only now, so a refused selection never loads the database or a client.
    try:
        from app.config import get_settings
        from app.db import engine
        from app.ingestion.sim_client import SimSystemClient

        settings = get_settings()
        sim = SimSystemClient()
    except Exception:
        print("FAIL configuration: the backend settings could not be loaded, check backend/.env")
        return 1
    try:
        checks = run_checks(engine=engine, sim=sim, settings=settings, scenarios=scenarios)
    finally:
        sim.close()
    for check in checks:
        print(f"{'PASS' if check.ok else 'FAIL'} {check.name}: {check.detail}")
    passed = all(check.ok for check in checks)
    print(f"PREFLIGHT {'PASSED' if passed else 'FAILED'}: {len(scenarios)} development scenarios, no model called")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
