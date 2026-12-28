"""Selection, intake, external records and the guarded HTTP surface of the collection harness."""

import importlib.util
import json
import os
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from evaluation import run_eval
from evaluation.collection import (
    GuardedHttp,
    run_config,
)
from evaluation.intake import INTAKE
from evaluation.records import REPO_ROOT, RecordError, RecordWriter, read_records, resolve_records_dir
from evaluation.selection import SelectionError, load_manifest, select_attempts

MANIFEST = load_manifest()
DEVELOPMENT = [e["id"] for e in MANIFEST["scenarios"] if e["split"] == "development"]
HELD_BACK = [e["id"] for e in MANIFEST["scenarios"] if e["split"] == "held_back"]


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def test_the_default_is_exactly_the_ten_development_scenarios_three_times_each() -> None:
    plan, version = select_attempts()

    assert version == MANIFEST["manifest_version"]
    assert len(DEVELOPMENT) == 10 and len(plan) == 30
    assert [a.scenario.scenario_id for a in plan[::3]] == DEVELOPMENT
    assert [a.repeat for a in plan[:3]] == [1, 2, 3]
    assert {a.scenario.scenario_id for a in plan}.isdisjoint(HELD_BACK)
    kinds = {a.scenario.scenario_id: a.scenario.kind for a in plan}
    assert sorted(i for i, k in kinds.items() if k == "fixture") == ["sx-n02", "sx-n04", "sx-n07", "sx-n09"]
    assert sum(1 for k in kinds.values() if k == "generator") == 6


@pytest.mark.parametrize("held_back", HELD_BACK)
def test_phase_one_refuses_a_held_back_scenario_alone_or_mixed_in(held_back: str) -> None:
    for requested in ([held_back], [DEVELOPMENT[0], held_back]):
        with pytest.raises(SelectionError, match="held-back"):
            select_attempts(requested)


def test_refusal_needs_nothing_but_the_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the manifest handed in, a refusal reads no file at all."""
    monkeypatch.setattr(Path, "read_text", lambda *_a, **_k: pytest.fail("a file was read"))
    monkeypatch.setattr(Path, "read_bytes", lambda *_a, **_k: pytest.fail("a file was read"))

    with pytest.raises(SelectionError, match="held-back"):
        select_attempts([HELD_BACK[0]], manifest=MANIFEST)


def test_the_command_line_refuses_before_it_opens_anything(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        pytest.fail("something was set up or opened after a refused selection")

    monkeypatch.setattr("evaluation.records.resolve_records_dir", boom)
    monkeypatch.setattr("evaluation.records.RecordWriter", boom)
    monkeypatch.setattr(httpx, "Client", boom)
    monkeypatch.setattr("app.ingestion.sim_client.SimSystemClient", boom)
    monkeypatch.setattr("app.ingestion.setup.prepare_evaluation_run", boom)

    assert run_eval.main(["--scenarios", HELD_BACK[0]]) == 2
    assert "held-back" in capsys.readouterr().out


def test_other_bad_selections_are_refused() -> None:
    for bad in ([], ["not-a-scenario"], [DEVELOPMENT[0], DEVELOPMENT[0]]):
        with pytest.raises(SelectionError):
            select_attempts(bad)
    with pytest.raises(SelectionError):
        select_attempts(repeats=0)


def test_a_manifest_with_the_wrong_number_of_development_scenarios_is_refused() -> None:
    trimmed = {**MANIFEST, "scenarios": [e for e in MANIFEST["scenarios"] if e["id"] != DEVELOPMENT[0]]}

    with pytest.raises(SelectionError, match="expected exactly 10"):
        select_attempts(manifest=trimmed)


def test_a_dry_run_prints_the_plan_and_touches_nothing(capsys: Any) -> None:
    assert run_eval.main(["--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "30 attempts" in out and "sx-n02 (fixture)" in out and "checkout-500s (generator)" in out


# ---------------------------------------------------------------------------
# Intake
# ---------------------------------------------------------------------------


def simulator_scenarios() -> dict:
    path = REPO_ROOT / "simulated-system" / "app" / "scenarios.py"
    spec = importlib.util.spec_from_file_location("simulator_scenarios_for_intake", path)
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.SCENARIOS


CAUSE_WORDS = (
    "shipping_method", "shipping method", "carrier", "credential", "api key", "unauthorized", "401",
    "connection pool", "pool", "memory", "oom", "leak", "lock", "deadlock", "cache", "deploy", "rollback",
    "restart", "schema", "provider",
)  # fmt: skip


def intake_leaks(title: str, description: str) -> list[str]:
    text = f"{title} {description}".lower()
    found = [w for w in CAUSE_WORDS if re.search(rf"\b{re.escape(w)}", text)]
    found += [i for i in [*DEVELOPMENT, *HELD_BACK] if i in text]
    found += [e["title"] for e in MANIFEST["scenarios"] if e["title"] and e["title"].lower() in text]
    return found


def test_there_is_one_intake_per_development_scenario_and_none_leaks() -> None:
    assert sorted(INTAKE) == sorted(DEVELOPMENT)
    for scenario_id, (title, description) in INTAKE.items():
        assert title and description, scenario_id
        assert intake_leaks(title, description) == [], scenario_id


def test_the_intake_check_is_live() -> None:
    """Positive control: the simulator's own scenario text is caught by the same check."""
    for scenario in simulator_scenarios().values():
        assert intake_leaks(scenario.title, scenario.description), scenario.id
    assert intake_leaks("Scenario sx-n02", "x") and intake_leaks("Incident report 2", "x")


def test_no_intake_repeats_a_simulator_description() -> None:
    descriptions = [s.description.lower() for s in simulator_scenarios().values()]
    for _title, description in INTAKE.values():
        assert not any(d in description.lower() or description.lower() in d for d in descriptions)


# ---------------------------------------------------------------------------
# External, append-only records
# ---------------------------------------------------------------------------


def test_the_records_directory_must_be_absolute_existing_and_outside_the_repository(tmp_path: Path) -> None:
    link = tmp_path / "into-the-repo"
    link.symlink_to(REPO_ROOT / "docs", target_is_directory=True)
    plain_file = tmp_path / "file"
    plain_file.write_text("x")

    for bad in (None, "relative/dir", tmp_path / "missing", REPO_ROOT / "docs", link, plain_file):
        with pytest.raises(RecordError):
            resolve_records_dir(bad)
    assert resolve_records_dir(tmp_path) == tmp_path.resolve()


def test_the_environment_variable_is_used_when_nothing_is_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTRA_RUN_RECORDS_DIR", str(tmp_path))

    assert resolve_records_dir() == tmp_path.resolve()


def test_records_are_appended_one_complete_line_at_a_time_and_never_rewritten(tmp_path: Path) -> None:
    writer = RecordWriter(tmp_path, "s1")
    writer.append("one", {"a": 1})
    first = writer.path.read_bytes()
    writer.append("two", {"b": float(1)})
    writer.close()

    assert writer.path.read_bytes().startswith(first)  # earlier bytes untouched
    records = read_records(writer.path)
    assert [(r["seq"], r["type"]) for r in records] == [(1, "one"), (2, "two")]
    assert writer.path.read_text().count("\n") == 2


def test_a_sweep_file_is_never_reopened_or_replaced(tmp_path: Path) -> None:
    RecordWriter(tmp_path, "s1").append("one", {})

    with pytest.raises(RecordError):
        RecordWriter(tmp_path, "s1")
    assert len(read_records(tmp_path / "sweep-s1.jsonl")) == 1


def test_a_pre_placed_link_at_the_sweep_path_is_not_written_through(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched")
    (tmp_path / "sweep-s2.jsonl").symlink_to(outside)

    with pytest.raises(RecordError):
        RecordWriter(tmp_path, "s2")
    assert outside.read_text() == "untouched"


def test_a_torn_last_line_is_skipped_not_guessed_at(tmp_path: Path) -> None:
    writer = RecordWriter(tmp_path, "s3")
    writer.append("one", {})
    with open(writer.path, "ab") as handle:
        handle.write(b'{"seq": 2, "type": "tor')

    assert [r["type"] for r in read_records(writer.path)] == ["one"]


def test_a_short_write_is_finished_before_the_record_is_acknowledged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.write
    sizes: list[int] = []

    def trickle(fd: int, data: Any) -> int:
        sizes.append(len(data))
        return real(fd, bytes(data)[:7])

    writer = RecordWriter(tmp_path, "s5")
    monkeypatch.setattr(os, "write", trickle)
    writer.append("one", {"long": "x" * 100})
    monkeypatch.undo()
    writer.append("two", {})

    assert len(sizes) > 1  # it really was written in pieces
    assert [r["type"] for r in read_records(writer.path)] == ["one", "two"]  # and nothing is run together


def test_a_write_that_makes_no_progress_is_an_error_not_an_acknowledgement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = RecordWriter(tmp_path, "s6")
    monkeypatch.setattr(os, "write", lambda fd, data: 0)

    with pytest.raises(RecordError):
        writer.append("one", {})


def test_corruption_before_the_last_line_is_refused_not_skipped(tmp_path: Path) -> None:
    writer = RecordWriter(tmp_path, "s7")
    writer.append("one", {})
    with open(writer.path, "ab") as handle:
        handle.write(b"{not json}\n")
    writer.append("three", {})

    with pytest.raises(RecordError):
        read_records(writer.path)


def test_a_torn_character_in_the_middle_is_corruption_and_at_the_end_is_a_torn_record(tmp_path: Path) -> None:
    writer = RecordWriter(tmp_path, "s8")
    writer.append("one", {})
    with open(writer.path, "ab") as handle:
        handle.write(b'{"seq": 2, "text": "caf\xc3')  # cut inside a UTF-8 character, no newline
    assert [r["type"] for r in read_records(writer.path)] == ["one"]

    with open(writer.path, "ab") as handle:
        handle.write(b'\n{"seq": 3, "type": "later"}\n')
    with pytest.raises(RecordError):
        read_records(writer.path)  # the torn record is no longer last, so it is corruption


def test_a_complete_last_record_missing_only_its_newline_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "sweep-s9.jsonl"
    path.write_bytes(b'{"seq": 1, "type": "one"}\n{"seq": 2, "type": "two"}')

    assert [r["type"] for r in read_records(path)] == ["one", "two"]


def test_a_record_with_a_non_finite_number_is_refused_not_written(tmp_path: Path) -> None:
    writer = RecordWriter(tmp_path, "s4")

    with pytest.raises(ValueError):
        writer.append("bad", {"x": float("nan")})
    assert writer.path.read_bytes() == b""


def test_the_repository_ships_no_record_file() -> None:
    assert not list(REPO_ROOT.rglob("sweep-*.jsonl"))
    assert not os.environ.get("SENTRA_RUN_RECORDS_DIR", "").startswith(str(REPO_ROOT))


# ---------------------------------------------------------------------------
# The guarded HTTP surface and the stream capture
# ---------------------------------------------------------------------------


def frames(*items: tuple[str, Any]) -> bytes:
    return "".join(f"event: {t}\r\ndata: {json.dumps(d)}\r\n\r\n" for t, d in items).encode()


def http_with(handler: Any) -> GuardedHttp:
    clock = iter(range(0, 100000))
    return GuardedHttp(
        httpx.Client(base_url="http://backend", transport=httpx.MockTransport(handler)), lambda: next(clock) / 1000
    )


def test_the_http_surface_has_no_way_to_decide_or_inject_anything() -> None:
    surface = {n for n in dir(GuardedHttp) if not n.startswith("_")}

    assert surface == {"login", "create_incident", "stream_investigation"}


def test_every_request_the_harness_makes_is_on_the_short_list() -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/api/auth/register":
            return httpx.Response(201, json={"access_token": "t"})
        if request.url.path == "/api/incidents":
            return httpx.Response(201, json={"id": "00000000-0000-0000-0000-000000000001"})
        return httpx.Response(200, content=frames(("done", {})))

    http = http_with(handler)
    http.login()
    incident = http.create_incident("t", "d")
    http.stream_investigation(incident, timeout_seconds=5)

    assert [p for _, p in seen] == [
        "/api/auth/register",
        "/api/incidents",
        f"/api/incidents/{incident}/investigate",
    ]
    assert not any("/actions" in p or "/scenarios" in p for _, p in seen)


def test_the_stream_is_captured_with_timings_and_a_malformed_frame_is_counted() -> None:
    body = (
        frames(("tool_call", {"tool_name": "x"}), ("hypothesis", {"summary": "s"}))
        + b"event: done\r\ndata: {oops\r\n\r\n"
    )
    http = http_with(lambda request: httpx.Response(200, content=body))

    capture = http.stream_investigation("00000000-0000-0000-0000-000000000001", timeout_seconds=60)

    assert [e["type"] for e in capture.events] == ["tool_call", "hypothesis", "done"]
    assert capture.parse_errors == 1 and capture.events[2]["data"] is None
    assert capture.first_event_ms is not None and capture.total_ms is not None
    assert [e["t_ms"] for e in capture.events] == sorted(e["t_ms"] for e in capture.events)
    assert not capture.timed_out and capture.http_status == 200


def test_error_events_a_bad_status_a_timeout_and_a_dropped_connection_are_recorded_not_raised() -> None:
    incident = "00000000-0000-0000-0000-000000000001"
    errors = http_with(lambda r: httpx.Response(200, content=frames(("error", {"message": "LLM error"}), ("done", {}))))
    capture = errors.stream_investigation(incident, timeout_seconds=5)
    assert [e["type"] for e in capture.events] == ["error", "done"]

    rejected = http_with(lambda r: httpx.Response(429, text="slow down"))
    assert rejected.stream_investigation(incident, timeout_seconds=5).http_status == 429

    def times_out(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    assert http_with(times_out).stream_investigation(incident, timeout_seconds=5).timed_out is True

    def drops(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    dropped = http_with(drops).stream_investigation(incident, timeout_seconds=5)
    assert dropped.transport_error == "ConnectError" and dropped.events == []


def test_a_stream_that_outlasts_the_deadline_is_cut_off_and_marked_timed_out() -> None:
    ticks = iter(range(0, 1000000, 10))  # 10 seconds per reading
    http = GuardedHttp(
        httpx.Client(
            base_url="http://backend",
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, content=frames(("tool_call", {}), ("done", {})))
            ),
        ),
        lambda: next(ticks),
    )

    capture = http.stream_investigation("00000000-0000-0000-0000-000000000001", timeout_seconds=5)

    assert capture.timed_out is True


# ---------------------------------------------------------------------------
# retry_failed: the selection is refused before any runtime module or backend is touched
# ---------------------------------------------------------------------------


def write_failed_sweep(tmp_path: Path, scenario_id: str) -> Path:
    writer = RecordWriter(tmp_path, "old")
    writer.append("sweep_started", {"config": run_config()})
    writer.append(
        "attempt_started", {"attempt_id": "a1", "scenario_id": scenario_id, "repeat": 1, "config": run_config()}
    )
    writer.append("attempt_finished", {"attempt_id": "a1", "status": "investigation_failed"})
    writer.close()
    return writer.path


def test_a_held_back_rerun_is_refused_before_the_records_file_is_opened_or_any_runtime_module_imported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    from evaluation import retry_failed

    source = write_failed_sweep(tmp_path, HELD_BACK[0])

    class Tripwire:
        def __getattr__(self, name: str) -> Any:
            pytest.fail(f"a runtime module was used after a refused selection ({name})")

    for module in ("evaluation.collection", "app.db", "app.ingestion.sim_client", "httpx"):
        monkeypatch.setitem(__import__("sys").modules, module, Tripwire())
    opened: list[object] = []
    real_read = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: opened.append(self) or real_read(self))

    assert retry_failed.main(["--scenarios", HELD_BACK[0], "--from-records", str(source)]) == 2
    out = capsys.readouterr().out
    assert "REFUSED" in out and HELD_BACK[0] not in out
    assert opened == []  # the file holding earlier output was never read


def test_a_rerun_only_takes_the_named_scenarios_from_the_file(tmp_path: Path, capsys: Any) -> None:
    from evaluation import retry_failed

    writer = RecordWriter(tmp_path, "old2")
    writer.append("sweep_started", {"config": run_config()})
    for number, scenario in enumerate(DEVELOPMENT[:2]):
        start = {"attempt_id": f"a{number}", "scenario_id": scenario, "repeat": 1, "config": run_config()}
        writer.append("attempt_started", start)
        writer.append("attempt_finished", {"attempt_id": f"a{number}", "status": "investigation_failed"})
    writer.close()

    code = retry_failed.main(["--scenarios", DEVELOPMENT[1], "--from-records", str(writer.path), "--dry-run"])

    out = capsys.readouterr().out
    assert code == 0 and DEVELOPMENT[1] in out and DEVELOPMENT[0] not in out


def test_a_development_rerun_is_planned_and_a_dry_run_touches_nothing(tmp_path: Path, capsys: Any) -> None:
    from evaluation import retry_failed

    source = write_failed_sweep(tmp_path, DEVELOPMENT[0])

    code = retry_failed.main(["--scenarios", DEVELOPMENT[0], "--from-records", str(source), "--dry-run"])

    assert code == 0 and DEVELOPMENT[0] in capsys.readouterr().out
    assert len(list(tmp_path.iterdir())) == 1  # no new sweep file
