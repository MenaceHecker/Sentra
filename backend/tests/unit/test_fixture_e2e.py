# ruff: noqa: F811
"""Fixtures through the real simulator and the real ingestion path.

A simulator process runs with a fixture directory outside the repository. Artifacts come from
the offline builder, which reads synthetic decisions (a throwaway file in a temp directory, never
a real one). Setup, the verified ingestion of the whole window, A -> B -> A isolation and the
leakage boundaries are then checked from the backend's own tables.
"""

import json
import os
import re
import socket
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Generator
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from app.config import get_settings
from app.ingestion.setup import prepare_evaluation_run
from app.ingestion.sim_client import SimSystemClient
from app.models import Deploy, LogEntry, MetricPoint, RunbookChunk, Service
from evaluator import loader
from evaluator.build_fixtures import build_artifacts, write_artifacts
from evaluator.fixture_generators import ORIGINS
from sqlalchemy.orm import Session

from tests.unit.test_evaluation_setup import REF, _request, evaluation_env, make_session, seeded  # noqa: F401
from tests.unit.test_evaluator_keys import DECISIONS_FILE, good_decisions

SIM_DIR = loader.REPO_ROOT / "simulated-system"
TOKEN = "e2e-token"
BANNED = ("candidate", "forbidden", "answer key", "answer_key", "root cause", "realised", "benchmark", "held-back")


def decisions_dir(base: Path, choices: dict[str, str], version: str = "d1") -> Path:
    """A throwaway directory holding synthetic development decisions, as the human's file would be shaped."""
    directory = base / f"private-{version}"
    directory.mkdir(exist_ok=True)
    data = good_decisions()
    data["decisions_version"] = version
    for decision in data["decisions"]:
        letter = choices[decision["scenario_id"]]
        decision["realised_candidate"] = letter
        decision["forbidden_candidates"] = [c for c in "ABC" if c != letter][:1]
        if decision["scenario_id"] in loader.TWO_SERVICE_ORIGINS:
            decision["origin_service"] = ORIGINS[letter]
    (directory / DECISIONS_FILE).write_text(json.dumps(data))
    return directory


def build_into(fixtures: Path, base: Path, choices: dict[str, str], version: str = "d1") -> dict[str, dict]:
    decisions = loader.load_development_decisions(decisions_dir(base, choices, version))
    artifacts = build_artifacts(decisions)
    write_artifacts(artifacts, fixtures)
    return artifacts


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def fixtures_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("fixtures")


# Runs in a child process before anything else: records opens and listings that touch WATCH_DIR to WATCH_LOG.
# What it covers: open, os.listdir, os.scandir and os.chdir events, by absolute path, by a path relative to the
# working directory, through a symlink, and by directory descriptor (turned back into a path). A relative open
# made with dir_fd shows only the relative name, so it is matched on the artifact file names in WATCH_NAMES.
# What it cannot see: os.stat or os.lstat (CPython raises no audit event), reads by a C extension, another
# process the child starts, or a file reached by a name that is not in WATCH_NAMES through dir_fd.
CHILD_AUDIT = """
import os, sys
_watch = os.path.realpath(os.environ["WATCH_DIR"])
_log = os.environ["WATCH_LOG"]
_names = set(os.environ["WATCH_NAMES"].split(","))
def _path(value):
    if isinstance(value, int):
        if sys.platform == "darwin":
            import fcntl
            raw = fcntl.fcntl(value, fcntl.F_GETPATH, b"\\0" * 1024)
            return os.path.realpath(raw.split(b"\\0", 1)[0].decode())
        return os.path.realpath("/proc/self/fd/%d" % value)
    return os.path.realpath(os.fsdecode(value))
def _hook(event, args):
    if event not in ("open", "os.listdir", "os.scandir", "os.chdir") or not args:
        return
    try:
        path = _path(args[0])
        relative = event == "open" and not isinstance(args[0], int) and not os.path.isabs(os.fsdecode(args[0]))
    except Exception:
        return
    hit = path.startswith(_watch) or (relative and os.path.basename(path) in _names)
    if hit:
        with open(_log, "a") as handle:
            handle.write(event + " " + path + chr(10))
sys.addaudithook(_hook)
"""


@pytest.fixture(scope="module")
def watched(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A directory standing in for the private evaluator directory; child processes are audited for it."""
    return tmp_path_factory.mktemp("watched-private")


@pytest.fixture(scope="module")
def child_log(tmp_path_factory: pytest.TempPathFactory) -> Path:
    log = tmp_path_factory.mktemp("child-log") / "accesses.log"
    log.write_text("")
    return log


def child_env(watched: Path, child_log: Path, **extra: str) -> dict[str, str]:
    names = f"{DECISIONS_FILE},answer_keys.json"
    return {**os.environ, "WATCH_DIR": str(watched), "WATCH_LOG": str(child_log), "WATCH_NAMES": names, **extra}


@pytest.fixture(scope="module")
def sim_url(fixtures_dir: Path, watched: Path, child_log: Path) -> Generator[str, None, None]:
    port = free_port()
    env = child_env(
        watched,
        child_log,
        EVALUATION_MODE="true",
        EVAL_SETUP_TOKEN=TOKEN,
        FIXTURE_DIR=str(fixtures_dir),
        TICK_INTERVAL_SECONDS="999",
    )
    argv = ["uvicorn", "app.main:app", "--port", str(port), "--log-level", "warning"]
    launch = CHILD_AUDIT + f"import runpy\nsys.argv = {argv!r}\nrunpy.run_module('uvicorn', run_name='__main__')\n"
    process = subprocess.Popen([sys.executable, "-c", launch], cwd=SIM_DIR, env=env)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(f"{url}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        else:
            raise RuntimeError("the simulator did not start")
        yield url
    finally:
        process.terminate()
        process.wait(timeout=10)


@pytest.fixture
def client(sim_url: str, monkeypatch: pytest.MonkeyPatch) -> Generator[SimSystemClient, None, None]:
    monkeypatch.setattr(get_settings(), "sim_eval_setup_token", TOKEN)
    sim = SimSystemClient(sim_url)
    yield sim
    sim.close()


def rows(engine: sa.Engine) -> dict[str, Counter]:
    """Everything an investigator could see, as offsets from the reference time."""

    def off(ts: Any) -> int:
        return round((ts - REF).total_seconds())

    with Session(bind=engine) as db:
        names = {sid: name for sid, name in db.execute(sa.select(Service.id, Service.name))}
        return {
            "logs": Counter(
                (names[r.service_id], r.level, r.message, off(r.timestamp)) for r in db.scalars(sa.select(LogEntry))
            ),
            "metrics": Counter(
                (names[r.service_id], r.metric_name, r.value, off(r.timestamp))
                for r in db.scalars(sa.select(MetricPoint))
            ),
            "deploys": Counter(
                (names[r.service_id], r.sha, r.message, off(r.deployed_at)) for r in db.scalars(sa.select(Deploy))
            ),
        }


def setup_for(engine: sa.Engine, client: SimSystemClient, scenario_id: str, seed: int = 7):
    return prepare_evaluation_run(engine, client, _request(seed=seed, fixture_id=scenario_id, deploys_per_service=6))


CHOICES = {"sx-n02": "A", "sx-n04": "B", "sx-n07": "C", "sx-n09": "B"}


@pytest.mark.parametrize("scenario_id", sorted(CHOICES))
def test_a_fixture_is_set_up_and_ingested_completely(
    scenario_id: str,
    evaluation_env: sa.Engine,  # noqa: F811
    seeded: Any,  # noqa: F811
    client: SimSystemClient,
    fixtures_dir: Path,
    tmp_path: Path,
) -> None:
    build_into(fixtures_dir, tmp_path, CHOICES)

    receipt = setup_for(evaluation_env, client, scenario_id)

    assert (receipt.fixture_id, receipt.fixture_version) == (scenario_id, "d1")
    assert receipt.baseline_ticks == 91 and receipt.tick_interval_seconds == 60.0
    stored = rows(evaluation_env)
    for count in receipt.counts:
        per = {
            "logs": sum(n for r, n in stored["logs"].items() if r[0] == count.service),
            "metrics": sum(n for r, n in stored["metrics"].items() if r[0] == count.service),
            "deploys": sum(n for r, n in stored["deploys"].items() if r[0] == count.service),
        }
        assert per == {"logs": count.logs, "metrics": count.metrics, "deploys": count.deploys}
        # Complete: what the simulator serves is exactly what was stored, and under the per-call caps.
        served_logs = client.get_logs(count.service)
        served_metrics = client.get_metrics(count.service)
        assert len(served_logs) == count.logs < 2000
        assert len(served_metrics) == count.metrics < 5000
    # The extra series a design needs are ingested, not dropped.
    names = {m[1] for m in stored["metrics"]}
    assert {"request_count", "error_rate", "latency_p50_ms"} <= names
    if scenario_id == "sx-n02":
        assert "dependency_latency_ms" in names
    if scenario_id == "sx-n07":
        assert "data_size" in names


def test_deploy_history_matches_the_design_through_the_real_simulator(
    evaluation_env: sa.Engine,  # noqa: F811
    seeded: Any,  # noqa: F811
    client: SimSystemClient,
    fixtures_dir: Path,
    tmp_path: Path,
) -> None:
    for letter in "ABC":
        build_into(fixtures_dir, tmp_path, dict.fromkeys(CHOICES, letter), version=f"d{letter}")
        setup_for(evaluation_env, client, "sx-n02")
        deploys = sorted(d for d in rows(evaluation_env)["deploys"] if d[0] == "checkout-service")
        t0 = -30 * 60
        assert len(deploys) >= 6
        latest = max(d[3] for d in deploys)
        if letter == "A":
            assert latest == t0 - 3 * 60  # one deploy at T0-3m
        else:
            assert latest <= t0 - 6 * 3600  # nothing newer than 6h before T0


def test_switching_a_to_b_to_a_leaves_nothing_behind_and_repeats_exactly(
    evaluation_env: sa.Engine,  # noqa: F811
    seeded: Any,  # noqa: F811
    client: SimSystemClient,
    fixtures_dir: Path,
    tmp_path: Path,
) -> None:
    a = dict.fromkeys(CHOICES, "A")
    b = dict.fromkeys(CHOICES, "B")
    build_into(fixtures_dir, tmp_path, a, version="dA")
    first = setup_for(evaluation_env, client, "sx-n09")
    first_rows = rows(evaluation_env)

    build_into(fixtures_dir, tmp_path, b, version="dB")
    middle = setup_for(evaluation_env, client, "sx-n09")
    middle_rows = rows(evaluation_env)

    build_into(fixtures_dir, tmp_path, a, version="dA")
    last = setup_for(evaluation_env, client, "sx-n09")
    last_rows = rows(evaluation_env)

    assert first.baseline_hash == last.baseline_hash != middle.baseline_hash
    assert last_rows == first_rows  # shas, traces aside, every line, point and deploy equal
    assert middle_rows != first_rows
    a_only = {r[2] for r in first_rows["logs"]} - {r[2] for r in middle_rows["logs"]}
    assert a_only  # something that only A had
    assert not a_only & {r[2] for r in middle_rows["logs"]}  # and none of it survived in B's run
    assert (first.fixture_version, middle.fixture_version, last.fixture_version) == ("dA", "dB", "dA")
    assert middle.generation > first.generation


def test_a_missing_or_unsafe_fixture_fails_setup_and_leaves_nothing_ready(
    evaluation_env: sa.Engine,  # noqa: F811
    seeded: Any,  # noqa: F811
    client: SimSystemClient,
    fixtures_dir: Path,
) -> None:
    from app.ingestion.setup import EvaluationSetupError

    (fixtures_dir / "sx-n02.json").unlink(missing_ok=True)

    with pytest.raises(EvaluationSetupError) as caught:
        setup_for(evaluation_env, client, "sx-n02")

    assert "422" in str(caught.value)
    assert client.get_eval_status()["ready"] is False


def test_controlled_ticks_are_refused_while_a_fixture_is_loaded(
    evaluation_env: sa.Engine,  # noqa: F811
    seeded: Any,  # noqa: F811
    client: SimSystemClient,
    fixtures_dir: Path,
    tmp_path: Path,
    sim_url: str,
) -> None:
    build_into(fixtures_dir, tmp_path, CHOICES)
    setup_for(evaluation_env, client, "sx-n04")

    response = httpx.post(f"{sim_url}/eval/tick", json={"count": 1}, headers={"X-Eval-Setup-Token": TOKEN})

    assert response.status_code == 409


# ---------------------------------------------------------------------------
# Leakage boundaries
# ---------------------------------------------------------------------------


def test_artifacts_carry_no_candidate_decision_or_key_material(fixtures_dir: Path, tmp_path: Path) -> None:
    artifacts = build_into(fixtures_dir, tmp_path, CHOICES)

    for scenario_id, data in artifacts.items():
        text = json.dumps(data).lower()
        assert not any(word in text for word in BANNED), scenario_id
        keys = {k for k in _all_keys(data)}
        assert not keys & {"realised_candidate", "forbidden_candidates", "candidate", "true_cause", "origin_service"}
        on_disk = (fixtures_dir / f"{scenario_id}.json").read_text()
        assert not re.search(r'"(candidate|realised|forbidden)', on_disk.lower())


def _all_keys(node: Any):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _all_keys(value)
    elif isinstance(node, list):
        for item in node:
            yield from _all_keys(item)


def test_nothing_ingested_carries_a_benchmark_word_or_design_document_text(
    evaluation_env: sa.Engine,  # noqa: F811
    seeded: Any,  # noqa: F811
    client: SimSystemClient,
    fixtures_dir: Path,
    tmp_path: Path,
) -> None:
    build_into(fixtures_dir, tmp_path, CHOICES)
    design = (loader.REPO_ROOT / "docs" / "scenario-design.md").read_text()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", design) if len(s.strip()) > 60][:200]
    assert len(sentences) > 50

    for scenario_id in sorted(CHOICES):
        setup_for(evaluation_env, client, scenario_id)
        stored = rows(evaluation_env)
        texts = [r[2] for r in stored["logs"]] + [r[2] for r in stored["deploys"]] + [r[1] for r in stored["metrics"]]
        with Session(bind=evaluation_env) as db:
            texts += [c for c in db.scalars(sa.select(RunbookChunk.content))]
        blob = "\n".join(texts).lower()
        assert not any(word in blob for word in BANNED), scenario_id
        assert not any(s.lower() in blob for s in sentences)


def test_the_leak_scan_is_live(
    evaluation_env: sa.Engine, seeded: Any, client: SimSystemClient, fixtures_dir: Path, tmp_path: Path
) -> None:  # noqa: F811
    """Positive control: a planted benchmark word in an artifact is found by the same scan."""
    artifacts = build_into(fixtures_dir, tmp_path, CHOICES)
    planted = artifacts["sx-n02"]
    planted["services"]["checkout-service"]["error_phases"][0]["templates"][0]["text"] += " candidate cause"
    (fixtures_dir / "sx-n02.json").write_text(json.dumps(planted))

    setup_for(evaluation_env, client, "sx-n02")

    blob = "\n".join(r[2] for r in rows(evaluation_env)["logs"]).lower()
    assert any(word in blob for word in BANNED)


def test_nothing_in_the_fixture_path_reads_the_evaluator_directory(
    evaluation_env: sa.Engine,
    seeded: Any,
    client: SimSystemClient,
    fixtures_dir: Path,
    watched: Path,
    child_log: Path,
    sim_url: str,
) -> None:
    """The backend process and the simulator process are both watched, on the directory the builder really read."""
    from tests.unit.test_evaluator_boundary import RECORDER

    private = decisions_dir(watched, CHOICES, "dX")
    decisions = loader.load_development_decisions(private)  # the human-run build step happens first, unwatched
    write_artifacts(build_artifacts(decisions), fixtures_dir)
    child_log.write_text("")

    RECORDER.arm(private)
    try:
        for scenario_id in sorted(CHOICES):
            setup_for(evaluation_env, client, scenario_id)
            client.get_logs("checkout-service")
    finally:
        RECORDER.disarm()

    assert RECORDER.hits == []  # this process
    assert child_log.read_text() == ""  # the simulator process
    assert (private / DECISIONS_FILE).exists()


def test_the_child_process_recorder_is_live(watched: Path, child_log: Path, tmp_path: Path) -> None:
    """Positive controls: each way a child can touch the directory is recorded."""
    private = decisions_dir(watched, CHOICES, "dY")
    alias = tmp_path / "alias"
    alias.symlink_to(private, target_is_directory=True)
    ways = {
        "absolute open": f"open({str(private / DECISIONS_FILE)!r}).read()",
        "listing": f"os.listdir({str(private)!r})",
        "symlink": f"open({str(alias / DECISIONS_FILE)!r}).read()",
        "relative to cwd": f"os.chdir({str(private)!r}); open({DECISIONS_FILE!r}).read()",
        "descriptor listing": f"fd = os.open({str(private)!r}, os.O_RDONLY); os.scandir(fd).close()",
        "dir_fd open": (
            f"fd = os.open({str(private)!r}, os.O_RDONLY); "
            f"os.close(os.open({DECISIONS_FILE!r}, os.O_RDONLY, dir_fd=fd))"
        ),
    }
    # What each control must produce, so a way that is only caught because the directory itself was opened
    # by an absolute path does not count.
    expected = {
        "absolute open": lambda lines: any(
            line.startswith("open ") and line.endswith(DECISIONS_FILE) and str(private) in line for line in lines
        ),
        "listing": lambda lines: any(line.startswith("os.listdir ") for line in lines),
        "symlink": lambda lines: any(line.startswith("open ") and line.endswith(DECISIONS_FILE) for line in lines),
        # the chdir alone is not enough: the relative open of the file must be recorded too
        "relative to cwd": lambda lines: any(line.startswith("os.chdir ") for line in lines)
        and any(line.startswith("open ") and line.endswith(DECISIONS_FILE) and str(private) in line for line in lines),
        "descriptor listing": lambda lines: any(
            line.startswith("os.scandir ") and str(private) in line for line in lines
        ),
        # resolved against the working directory, not the descriptor, so it is the file name that matches
        "dir_fd open": lambda lines: any(
            line.startswith("open ") and line.endswith(DECISIONS_FILE) and str(private) not in line for line in lines
        ),
    }
    for name, statement in ways.items():
        child_log.write_text("")

        subprocess.run(
            [sys.executable, "-c", CHILD_AUDIT + "\n" + statement], env=child_env(watched, child_log), check=True
        )

        assert expected[name](child_log.read_text().splitlines()), name
    child_log.write_text("")


def test_the_simulator_runtime_names_no_evaluator_artifact() -> None:
    from tests.unit.test_evaluator_boundary import FORBIDDEN_REFERENCES

    for path in (SIM_DIR / "app").rglob("*.py"):
        text = path.read_text()
        assert not any(ref in text for ref in FORBIDDEN_REFERENCES), path
        assert "evaluator" not in text.replace("evaluation", ""), path


# ---------------------------------------------------------------------------
# The backend's receipt checks for a fixture, against a fake simulator
# ---------------------------------------------------------------------------


def test_the_receipt_must_echo_the_requested_fixture(evaluation_env: sa.Engine, seeded: Any) -> None:
    from app.ingestion.setup import EvaluationSetupError

    from tests.fakes import FakeEvalSimulator

    with pytest.raises(EvaluationSetupError, match="fixture_id does not match"):
        prepare_evaluation_run(evaluation_env, FakeEvalSimulator(), _request(fixture_id="sx-n02"))
    with pytest.raises(EvaluationSetupError, match="fixture_id does not match"):
        simulator = FakeEvalSimulator(response_overrides={"fixture_id": "sx-n04", "fixture_version": "d1"})
        prepare_evaluation_run(evaluation_env, simulator, _request(fixture_id="sx-n02"))
    with pytest.raises(EvaluationSetupError, match="fixture_version is missing"):
        simulator = FakeEvalSimulator(response_overrides={"fixture_id": "sx-n02"})
        prepare_evaluation_run(evaluation_env, simulator, _request(fixture_id="sx-n02"))


def test_a_fixture_reported_when_none_was_requested_is_refused(evaluation_env: sa.Engine, seeded: Any) -> None:
    from app.ingestion.setup import EvaluationSetupError

    from tests.fakes import FakeEvalSimulator

    simulator = FakeEvalSimulator(response_overrides={"fixture_id": "sx-n02", "fixture_version": "d1"})

    with pytest.raises(EvaluationSetupError, match="not requested"):
        prepare_evaluation_run(evaluation_env, simulator, _request())


def test_the_fixture_id_reaches_the_simulator_only_when_one_is_requested(
    evaluation_env: sa.Engine, seeded: Any
) -> None:
    from tests.fakes import FakeEvalSimulator

    plain = FakeEvalSimulator()
    prepare_evaluation_run(evaluation_env, plain, _request())
    with_fixture = FakeEvalSimulator(response_overrides={"fixture_id": "sx-n02", "fixture_version": "d1"})
    prepare_evaluation_run(evaluation_env, with_fixture, _request(fixture_id="sx-n02"))

    assert "fixture_id" not in plain.setup_calls[0]
    assert with_fixture.setup_calls[0]["fixture_id"] == "sx-n02"
