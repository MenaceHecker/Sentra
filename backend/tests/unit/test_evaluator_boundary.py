"""The boundary around the evaluator-only artifacts.

Three layers, each with a positive control so a green result can't come from a
check that never looks:

  1. Import and reference boundary: no runtime module imports the evaluator
     package or names its environment variable or files.
  2. Access denial: while evaluation setup, runbook ingestion and a mocked
     investigation run, nothing opens or lists the evaluator directory.
  3. End-to-end canary: every private string in synthetic keys and decisions
     carries a marker; after the full flow, the marker is in no model request,
     tool result, evidence, audit entry, runbook, ingested row or receipt.

Synthetic artifacts only. Nothing here reads a real key or decision.
"""

import ast
import json
import os
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from app import runbooks as runbooks_module
from app.agent.orchestrator import ErrorEvent, run_investigation
from app.agent.provider import ProviderResponse, ToolCallRequest
from app.config import Settings, get_settings
from app.embeddings import FakeEmbeddingProvider
from app.ingestion.setup import prepare_evaluation_run
from app.models import (
    AuditLog,
    Deploy,
    EvaluationState,
    Evidence,
    Hypothesis,
    Incident,
    LogEntry,
    MetricPoint,
    RunbookChunk,
    RunbookDocument,
    ToolCall,
    User,
)
from app.runbooks import ingest_all_runbooks
from evaluator import loader
from sqlalchemy.orm import Session

from tests.fakes import FakeEvalSimulator
from tests.unit.test_evaluation_setup import _request, evaluation_env, make_session, seeded  # noqa: F401
from tests.unit.test_evaluator_keys import DECISIONS_FILE, KEYS_FILE, good_decisions, good_keyset

MARKER = "zq9canary"
BACKEND = loader.BACKEND_DIR
REPO = loader.REPO_ROOT
RUNTIME_ROOTS = [BACKEND / "app", BACKEND / "alembic", REPO / "simulated-system" / "app"]
FORBIDDEN_REFERENCES = (loader.ENV_VAR, KEYS_FILE, DECISIONS_FILE, "answer_keys", "development_decisions")


# ---------------------------------------------------------------------------
# 1. Import and reference boundary
# ---------------------------------------------------------------------------


def find_boundary_violations(roots: list[Path]) -> list[str]:
    """Every runtime file that imports the evaluator package or names its environment variable or files."""
    found: list[str] = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            text = path.read_text()
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, ast.Import) and any(a.name.split(".")[0] == "evaluator" for a in node.names):
                    found.append(f"{path}: imports the evaluator package")
                if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "evaluator":
                    found.append(f"{path}: imports from the evaluator package")
            found += [f"{path}: mentions {needle}" for needle in FORBIDDEN_REFERENCES if needle in text]
    return found


def test_no_runtime_module_imports_or_names_the_evaluator_artifacts() -> None:
    assert all(root.is_dir() for root in RUNTIME_ROOTS)

    assert find_boundary_violations(RUNTIME_ROOTS) == []


def test_the_boundary_scanner_finds_a_violation_when_there_is_one(tmp_path: Path) -> None:
    """Positive control: the same scanner, pointed at planted violations."""
    (tmp_path / "a.py").write_text("import evaluator.loader\n")
    (tmp_path / "b.py").write_text("from evaluator import loader\n")
    (tmp_path / "c.py").write_text(f"import os\nos.environ.get('{loader.ENV_VAR}')\n")
    (tmp_path / "d.py").write_text("PATH = 'somewhere/answer_keys.json'\n")
    (tmp_path / "clean.py").write_text("import os\nimport json\n")

    found = find_boundary_violations([tmp_path])

    assert {line.split(":")[0].rsplit("/", 1)[1] for line in found} == {"a.py", "b.py", "c.py", "d.py"}


def test_the_evaluator_package_is_not_shipped_in_a_runtime_image() -> None:
    for dockerfile in (BACKEND / "Dockerfile", REPO / "simulated-system" / "Dockerfile"):
        assert "evaluator" not in dockerfile.read_text()


def test_the_backend_image_ships_the_generic_evaluation_corpus() -> None:
    """Evaluation mode fails closed without it, so the image the runtime uses has to carry it."""
    copies = [
        line.split()[1:] for line in (BACKEND / "Dockerfile").read_text().splitlines() if line.startswith("COPY ")
    ]

    assert ["evaluation_runbooks", "./evaluation_runbooks"] in copies
    assert sorted(p.name for p in (BACKEND / "evaluation_runbooks").glob("*.md")) == [
        "checkout-service.md",
        "inventory-service.md",
        "payments-service.md",
    ]


def test_runtime_settings_have_no_setting_for_the_evaluator_directory() -> None:
    names = " ".join(Settings.model_fields).lower()

    assert "evaluator" not in names and "answer" not in names and "decision" not in names


def test_the_evaluator_package_depends_on_nothing_in_the_runtime() -> None:
    for path in (BACKEND / "evaluator").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom | ast.Import):
                names = [node.module or ""] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
                assert not any(n.split(".")[0] in {"app", "tests"} for n in names), path


# ---------------------------------------------------------------------------
# Recording file access
# ---------------------------------------------------------------------------


class _AccessRecorder:
    def __init__(self) -> None:
        self.prefixes: tuple[str, ...] = ()
        self.hits: list[str] = []

    def arm(self, prefix: Path) -> None:
        # Both spellings, because a path can reach the directory through a symlink or a different case.
        self.prefixes = tuple({str(prefix), os.path.realpath(prefix)})
        self.hits = []

    def disarm(self) -> None:
        self.prefixes = ()


RECORDER = _AccessRecorder()
# Limits, stated plainly. The audit hook only sees what CPython raises events for: open, listdir, scandir,
# chdir, glob and a few more. It does NOT see os.stat or os.lstat (no event exists), reads by a C extension
# or another process, or a path built after a directory descriptor (open(name, dir_fd=fd) shows only the
# relative name, so those are matched by the artifact file names below). Treat a clean recorder as one layer;
# the canary scan and the OS permission test are the others, and a separate OS identity for the runtime is
# a deployment control that no in-process test can prove.
WATCHED_EVENTS = {"open", "os.listdir", "os.scandir", "os.chdir", "os.truncate", "glob.glob"}
WATCHED_NAMES = {KEYS_FILE, DECISIONS_FILE}


def _event_path(value: Any) -> str | None:
    """A path, made absolute and symlink-free; a file descriptor is turned back into its path where the OS can."""
    try:
        if isinstance(value, int):
            if sys.platform == "darwin":
                import fcntl

                raw = fcntl.fcntl(value, fcntl.F_GETPATH, b"\0" * 1024)
                return os.path.realpath(raw.split(b"\0", 1)[0].decode())
            return os.path.realpath(f"/proc/self/fd/{value}")
        return os.path.realpath(os.fsdecode(value))
    except Exception:
        return None


def _audit_hook(event: str, args: tuple[Any, ...]) -> None:
    prefixes = RECORDER.prefixes
    if not prefixes or event not in WATCHED_EVENTS or not args:
        return
    path = _event_path(args[0])
    if path is not None and path.startswith(prefixes):
        RECORDER.hits.append(f"{event} {path}")
    elif event == "open" and isinstance(args[0], str | bytes | os.PathLike) and not os.path.isabs(args[0]):
        # A relative open may be relative to a directory descriptor, which the event does not reveal.
        name = os.path.basename(os.fsdecode(args[0]))
        if name in WATCHED_NAMES:
            RECORDER.hits.append(f"{event} {name} (relative)")


sys.addaudithook(_audit_hook)  # hooks cannot be removed; it does nothing unless a test arms the recorder


def marked_keyset() -> dict[str, Any]:
    """Synthetic keys where every free-text value carries the marker."""
    data = good_keyset()
    for key in data["keys"]:
        tag = f"{MARKER}-{key['scenario_id']}"
        key["true_cause"] = {"label": f"{tag}-cause", "match": [f"{tag}-true"]}
        key["forbidden_causes"] = [{"label": f"{tag}-false", "match": [f"{tag}-forbidden"]}]
        key["area_terms"] = [f"{tag}-area"]
        key["unrelated_deploy_phrases"] = [f"{tag}-deploy"]
        key["rubric_requirements"] = [f"{tag}-requirement"]
    return data


def marked_decisions() -> dict[str, Any]:
    data = good_decisions()
    for decision in data["decisions"]:
        decision["unrelated_deploys"] = [f"{MARKER}-{decision['scenario_id']}-deploy"]
    return data


@pytest.fixture
def private_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "private-evaluator-files"
    directory.mkdir()
    (directory / KEYS_FILE).write_text(json.dumps(marked_keyset()))
    (directory / DECISIONS_FILE).write_text(json.dumps(marked_decisions()))
    monkeypatch.setenv(loader.ENV_VAR, str(directory))
    return directory


def test_the_access_recorder_sees_the_evaluator_reading_the_files(private_dir: Path) -> None:
    """Positive control: the recorder is live, and the synthetic files really carry the marker."""
    RECORDER.arm(private_dir)
    try:
        keyset = loader.load_answer_keys()
        loader.load_development_decisions()
    finally:
        RECORDER.disarm()

    assert any(KEYS_FILE in hit for hit in RECORDER.hits) and any(DECISIONS_FILE in hit for hit in RECORDER.hits)
    assert MARKER in keyset.keys[0].true_cause.label


# ---------------------------------------------------------------------------
# 2 and 3. The full flow: setup, runbooks, a mocked investigation
# ---------------------------------------------------------------------------


@pytest.fixture
def world(request: pytest.FixtureRequest) -> SimpleNamespace:
    return SimpleNamespace(engine=request.getfixturevalue("evaluation_env"), seeded=request.getfixturevalue("seeded"))


def _investigate(session_factory: Any, monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, Any]]]:
    """A mocked investigation that reads logs, deploys, status and runbooks, and records what the model is sent."""
    steps = [
        ProviderResponse(
            content=None,
            tool_calls=[
                ToolCallRequest(
                    id=str(uuid.uuid4()),
                    name="query_logs",
                    arguments={"service": "checkout-service", "level": "ERROR", "limit": 50},
                ),
                ToolCallRequest(
                    id=str(uuid.uuid4()), name="get_recent_deploys", arguments={"service": "checkout-service"}
                ),
                ToolCallRequest(
                    id=str(uuid.uuid4()), name="get_service_status", arguments={"service": "checkout-service"}
                ),
                ToolCallRequest(
                    id=str(uuid.uuid4()),
                    name="search_runbooks",
                    arguments={"query": "checkout triage approach", "top_k": 20},
                ),
            ],
        ),
        ProviderResponse(
            content="HYPOTHESIS:\nA synthetic finding.\n\nCONFIDENCE: low\nREASONING: Mocked.", tool_calls=[]
        ),
    ]
    requests: list[list[dict[str, Any]]] = []

    def mocked_model(messages: list[dict[str, Any]], schemas: list[dict], **kwargs: Any) -> ProviderResponse:
        requests.append(json.loads(json.dumps(messages, default=str)))
        return steps.pop(0)

    monkeypatch.setattr("app.agent.orchestrator.call_llm", mocked_model)
    with session_factory() as db:
        user = User(email=f"canary+{uuid.uuid4()}@example.com", hashed_password="x")
        db.add(user)
        db.flush()
        incident = Incident(user_id=user.id, title="synthetic investigation")
        db.add(incident)
        db.commit()
        events = list(run_investigation(db, incident))
        assert not [e for e in events if isinstance(e, ErrorEvent)]
    return requests


def run_flow(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, evaluator_dir: Path) -> dict[str, str]:
    """Runbook ingestion, evaluation setup and a mocked investigation, in evaluation mode, with the
    evaluator directory configured in the environment. Returns everything a model could have seen or
    read, as text, keyed by where it came from."""
    RECORDER.arm(evaluator_dir)
    try:
        with world.seeded() as db:
            ingest_all_runbooks(db, FakeEmbeddingProvider())
        receipt = prepare_evaluation_run(world.engine, FakeEvalSimulator(), _request(seed=1))
        requests = _investigate(world.seeded, monkeypatch)
    finally:
        RECORDER.disarm()

    def column(db: Session, *columns: Any) -> str:
        return json.dumps([[str(v) for v in row] for row in db.execute(sa.select(*columns)).all()])

    with world.seeded() as db:
        return {
            "model_requests": json.dumps(requests),
            "tool_calls": column(db, ToolCall.tool_name, ToolCall.tool_input_json, ToolCall.tool_output_json),
            "evidence": column(db, Evidence.summary, Evidence.raw_ref, Evidence.evidence_type),
            "audit": column(db, AuditLog.action, AuditLog.detail_json),
            "hypotheses": column(db, Hypothesis.summary, Hypothesis.reasoning),
            "logs": column(db, LogEntry.message, LogEntry.level, LogEntry.trace_id),
            "metrics": column(db, MetricPoint.metric_name, MetricPoint.value),
            "deploys": column(db, Deploy.sha, Deploy.message, Deploy.deployed_by),
            "runbook_documents": column(db, RunbookDocument.title, RunbookDocument.content),
            "runbook_chunks": column(db, RunbookChunk.content),
            "evaluation_state": column(db, EvaluationState.baseline_hash, EvaluationState.invalidated_reason),
            "receipt": repr(receipt),
        }


def leaks(blobs: dict[str, str]) -> list[str]:
    """Where the marker appears."""
    return sorted(name for name, text in blobs.items() if MARKER in text)


def test_no_private_value_reaches_the_model_or_anything_it_can_read(
    world: SimpleNamespace, private_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blobs = run_flow(world, monkeypatch, private_dir)

    # The scan covers real content, so an empty result means something.
    assert "sig-1" in blobs["model_requests"] and "Triage approach" in blobs["model_requests"]
    assert "sig-1" in blobs["tool_calls"] and "sig-1" in blobs["logs"] and "Triage approach" in blobs["runbook_chunks"]
    assert all(len(text) > 20 for text in blobs.values())

    assert leaks(blobs) == []
    assert RECORDER.hits == [], "something opened or listed the evaluator directory"


def test_the_recorder_sees_relative_aliased_and_descriptor_access(private_dir: Path, tmp_path: Path) -> None:
    """Positive controls for the paths a plain prefix match would miss."""
    alias = tmp_path / "alias-of-private"
    alias.symlink_to(private_dir, target_is_directory=True)
    previous = Path.cwd()
    RECORDER.arm(private_dir)
    try:
        (alias / KEYS_FILE).read_bytes()  # through a symlink
        os.chdir(tmp_path)
        try:
            os.listdir("private-evaluator-files")  # relative to the working directory
        finally:
            os.chdir(previous)
        descriptor = os.open(private_dir, os.O_RDONLY)
        try:
            os.scandir(descriptor).close()  # a directory descriptor, no path in the call
            os.close(os.open(KEYS_FILE, os.O_RDONLY, dir_fd=descriptor))  # relative to the descriptor
        finally:
            os.close(descriptor)
    finally:
        RECORDER.disarm()

    assert any(hit.startswith("open") and KEYS_FILE in hit for hit in RECORDER.hits)
    assert any(hit.startswith("os.listdir") for hit in RECORDER.hits)
    assert any(hit.startswith("os.scandir") for hit in RECORDER.hits)
    assert any(hit.endswith("(relative)") for hit in RECORDER.hits)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_a_runtime_without_access_to_the_directory_cannot_read_it(private_dir: Path) -> None:
    """What denial looks like at the operating-system level: a process without the permission fails to read.

    The deployment control (a separate user or mount for the evaluator) is a human-owned step; this shows
    the code does not depend on the files being readable, and that a read really fails when they are not.
    """
    private_dir.chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            (private_dir / KEYS_FILE).read_bytes()
        with pytest.raises(PermissionError):
            os.listdir(private_dir)
        with pytest.raises(loader.EvaluatorError):
            loader.load_answer_keys()
    finally:
        private_dir.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_the_whole_flow_runs_with_the_evaluator_directory_unreadable(
    world: SimpleNamespace, private_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runtime never needs the directory: with every permission removed, setup, ingestion and a mocked
    investigation still complete and the marker is still absent."""
    private_dir.chmod(0o000)
    try:
        blobs = run_flow(world, monkeypatch, private_dir)
    finally:
        private_dir.chmod(0o700)

    assert leaks(blobs) == []
    assert RECORDER.hits == []


def test_the_environment_variable_does_not_reach_runtime_settings(private_dir: Path) -> None:
    dumped = json.dumps(get_settings().model_dump(), default=str)

    assert str(private_dir) not in dumped and MARKER not in dumped


def test_the_scan_finds_a_planted_marker(
    world: SimpleNamespace, private_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Positive control: plant the marker where a model request would carry it."""
    blobs = run_flow(world, monkeypatch, private_dir)
    blobs["model_requests"] += f' {{"role": "user", "content": "{MARKER}-planted"}}'

    assert leaks(blobs) == ["model_requests"]


def test_a_runbook_that_carries_the_marker_is_found_in_what_the_model_is_sent(
    world: SimpleNamespace, private_dir: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Positive control through the real path: a leaky corpus is retrieved, handed to the model, and caught."""
    corpus = tmp_path / "leaky-corpus"
    corpus.mkdir()
    (corpus / "checkout-service.md").write_text(
        f"# Checkout Service\n\n## Triage approach\n\nA line that carries {MARKER}-leak into retrieval.\n"
    )
    monkeypatch.setattr(runbooks_module, "EVALUATION_RUNBOOKS_DIR", corpus)

    blobs = run_flow(world, monkeypatch, private_dir)

    found = leaks(blobs)
    assert {"model_requests", "tool_calls", "runbook_documents", "runbook_chunks"} <= set(found)
    assert RECORDER.hits == []  # nothing was read from the evaluator directory; the leak was in the corpus
