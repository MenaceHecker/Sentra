"""Collection harness: runs sweeps of fresh investigations through the real user-facing path and keeps
everything about each attempt, scored later by someone else.

This module collects. It does not grade, load any answer key, approve or reject an action, or invoke
remediation. The backend it talks to is the real one, over HTTP; the investigation is the real
streaming endpoint. Around each investigation it does the work a benchmark needs:

  prepare   a verified reset (prepare_evaluation_run, always, for every attempt). For the six existing
            scenarios it then injects the fault, ticks the frozen clock and ingests, all under the one
            shared lock. A fixture scenario is loaded by id and is never ticked.
  check     the backend's stored state and the simulator must be the run, generation and state hash
            this attempt prepared, immediately before the investigation and again after it.
  run       a fresh incident with a neutral symptom-only intake, then the investigation stream, timed.
  record    everything the investigation produced, and exactly what the model was sent, appended to an
            external file that is never rewritten.

A failed attempt is kept as a failed attempt. A rerun is a new attempt that names the one it follows.
"""

from __future__ import annotations

import argparse
import json
import time
import traceback
import uuid
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from app.agent import pacing
from app.agent.budget import MODEL_CALL_CEILING
from app.agent.orchestrator import MAX_TOOL_ITERATIONS
from app.agent.provider import GEMINI_GENERATION
from app.config import get_settings
from app.ingestion.evaluation import (
    EvaluationExpectation,
    get_state,
    invalidate_readiness,
    run_evaluation_ingestion_cycle,
    telemetry_counts,
)
from app.ingestion.locking import AdvisoryLock
from app.ingestion.setup import EvaluationSetupError, SetupReceipt, SetupRequest, prepare_evaluation_run
from app.models import AuditLog, Evidence, Hypothesis, Incident, ToolCall
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from evaluation.intake import intake_for
from evaluation.records import VERSION_TAG, RecordWriter, all_configured_as, failed_attempts  # noqa: F401
from evaluation.selection import PlannedAttempt

HARNESS_VERSION = "8"
RETRY_PROVENANCE_VERSION = 1
BASELINE_TICKS = 60
FAULT_TICKS = 30
TICK_SECONDS = 60.0
DEPLOYS_PER_SERVICE = 6
EVAL_EMAIL = "evaluation-harness@example.com"
EVAL_PASSWORD = "evaluation-harness-password"  # a local harness account on a local backend, not a secret


# ---------------------------------------------------------------------------
# Failures that decide what happens to the sweep
# ---------------------------------------------------------------------------


def declared_version(value: str) -> str:
    """A version given on the command line. It is recorded as given; only the scorer, which holds the frozen keys,
    can say whether it is the right one."""
    if not VERSION_TAG.fullmatch(value):
        raise argparse.ArgumentTypeError("must be 1 to 64 letters, digits, dots, underscores or hyphens")
    return value


class HarnessStop(Exception):
    """An attempt could not be trusted, and the sweep must not go on past it."""

    status = "stopped"


class SetupFailed(HarnessStop):
    status = "setup_failed"


class Drift(HarnessStop):
    status = "drift"


class IntegrityViolation(HarnessStop):
    status = "integrity_violation"


class TerminationUnverified(HarnessStop):
    """The stream ended without a result and the backend's investigation was not shown to have stopped, so a
    worker might still be reading the next attempt's data."""

    status = "termination_unverified"


# ---------------------------------------------------------------------------
# The only HTTP the harness can do
# ---------------------------------------------------------------------------


@dataclass
class SseCapture:
    http_status: int | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    timed_out: bool = False
    transport_error: str | None = None
    parse_errors: int = 0
    first_event_ms: int | None = None
    total_ms: int | None = None
    # Time the backend announced it was waiting for the model's rate limit. It is left out of the timings above.
    pacing_wait_ms: int = 0
    pending_wait: tuple[int, int] | None = None  # (announced at, length), until the next frame arrives

    def settle_wait(self, elapsed_ms: int) -> None:
        """Counts an announced wait as far as it really passed."""
        if self.pending_wait:
            at, length = self.pending_wait
            self.pacing_wait_ms += max(min(length, elapsed_ms - at), 0)
            self.pending_wait = None

    def allowed_wait_ms(self) -> int:
        return self.pacing_wait_ms + (self.pending_wait[1] if self.pending_wait else 0)

    def of_type(self, event_type: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["type"] == event_type]


def _parse_frame(frame: str) -> tuple[str, str] | None:
    event_type, data_lines = "message", []
    for line in frame.split("\n"):
        if line.startswith("event:"):
            event_type = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].strip())
    return (event_type, "\n".join(data_lines)) if data_lines else None


# One wait is never longer than the pacing window, so anything larger is not believed.
MAX_ANNOUNCED_WAIT_SECONDS = 120


class GuardedHttp:
    """The harness's whole HTTP surface: log in, create an incident, stream its investigation, read it.

    There is no generic request method and no path for an action, so it has no way to approve, reject
    or run a remediation. `calls` lists every request made, for tests to inspect."""

    def __init__(self, client: httpx.Client, clock: Callable[[], float] = time.monotonic) -> None:
        self._client = client
        self._clock = clock
        self._headers: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []

    def _json(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        self.calls.append((method, path))
        return self._client.request(method, path, headers=self._headers, timeout=30, **kwargs)

    def login(self, email: str = EVAL_EMAIL, password: str = EVAL_PASSWORD) -> None:
        body = {"email": email, "password": password}
        response = self._json("POST", "/api/auth/register", json=body)
        if response.status_code == 409:
            response = self._json("POST", "/api/auth/login", json=body)
        response.raise_for_status()
        self._headers = {"Authorization": f"Bearer {response.json()['access_token']}"}

    def create_incident(self, title: str, description: str) -> str:
        response = self._json("POST", "/api/incidents", json={"title": title, "description": description})
        response.raise_for_status()
        return response.json()["id"]

    def stream_investigation(self, incident_id: str, *, timeout_seconds: float) -> SseCapture:
        """Runs the investigation and records each event with the time it arrived. A timeout, a transport
        failure or a bad frame is recorded in the capture; it never raises."""
        path = f"/api/incidents/{uuid.UUID(incident_id)}/investigate"
        self.calls.append(("POST", path))
        capture = SseCapture()
        started = self._clock()
        deadline = started + timeout_seconds
        timeout = httpx.Timeout(connect=10, read=timeout_seconds, write=30, pool=10)
        try:
            with self._client.stream("POST", path, headers=self._headers, timeout=timeout) as response:
                capture.http_status = response.status_code
                if response.status_code != 200:
                    response.read()
                else:
                    buffer = ""
                    for chunk in response.iter_text():
                        buffer = (buffer + chunk).replace("\r\n", "\n")
                        while "\n\n" in buffer:
                            frame, buffer = buffer.split("\n\n", 1)
                            self._add_frame(capture, frame, started)
                        if self._clock() > deadline + capture.allowed_wait_ms() / 1000:
                            capture.timed_out = True
                            break
                    if buffer.strip():
                        self._add_frame(capture, buffer, started)
        except httpx.TimeoutException:
            capture.timed_out = True
        except httpx.HTTPError as exc:
            capture.transport_error = type(exc).__name__
        elapsed_ms = round((self._clock() - started) * 1000)
        capture.settle_wait(elapsed_ms)
        capture.total_ms = elapsed_ms - capture.pacing_wait_ms
        return capture

    def _add_frame(self, capture: SseCapture, frame: str, started: float) -> None:
        parsed = _parse_frame(frame)
        if parsed is None:
            return
        event_type, raw = parsed
        elapsed_ms = round((self._clock() - started) * 1000)
        capture.settle_wait(elapsed_ms)
        t_ms = elapsed_ms - capture.pacing_wait_ms
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            capture.parse_errors += 1
            data = None
        if event_type == "pacing":
            seconds = data.get("wait_seconds") if isinstance(data, dict) else None
            if isinstance(seconds, int | float) and 0 < seconds <= MAX_ANNOUNCED_WAIT_SECONDS:
                capture.pending_wait = (elapsed_ms, round(seconds * 1000))
        elif capture.first_event_ms is None:
            capture.first_event_ms = t_ms
        capture.events.append({"type": event_type, "t_ms": t_ms, "data": data})


# ---------------------------------------------------------------------------
# State checks
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Prepared:
    receipt: SetupReceipt
    prepared_hash: str  # the simulator's state hash after the attempt's own preparation
    counts: dict[str, dict[str, int]]
    inject: dict[str, Any] | None


def check_state(engine: Engine, sim: Any, prepared: Prepared, moment: str) -> dict[str, Any]:
    """The backend's stored state and the simulator are still this attempt's. Raises Drift, naming only
    which check failed. Returns what was observed."""
    receipt = prepared.receipt
    with Session(bind=engine) as db:
        state = get_state(db)
        counts = telemetry_counts(db)
        if state is None or state.ready is not True:
            raise Drift(f"{moment}: the backend's evaluation state is not ready")
        if state.run_id != receipt.run_id:
            raise Drift(f"{moment}: the backend's evaluation state belongs to another run")
        if state.generation != receipt.generation:
            raise Drift(f"{moment}: the backend's generation changed")
        if state.baseline_hash != receipt.baseline_hash:
            raise Drift(f"{moment}: the backend's baseline hash changed")
    if counts != prepared.counts:
        raise Drift(f"{moment}: the backend's telemetry counts changed")
    status = sim.get_eval_status()
    if status.get("ready") is not True:
        raise Drift(f"{moment}: the simulator is not ready")
    if status.get("generation") != receipt.generation:
        raise Drift(f"{moment}: the simulator's generation changed")
    if status.get("snapshot_hash") != prepared.prepared_hash:
        raise Drift(f"{moment}: the simulator's state hash changed")
    return {"generation": status["generation"], "snapshot_hash": status["snapshot_hash"], "counts": counts}


# ---------------------------------------------------------------------------
# Preparation
# ---------------------------------------------------------------------------


def _invalidate(engine: Engine, reason: str, receipt: SetupReceipt) -> None:
    """Marks the stored batch not ready, under the shared lock, after a step that left it in doubt. Only if the
    stored state is still this attempt's run and generation: a newer run's readiness is never withdrawn."""
    try:
        with AdvisoryLock(engine), Session(bind=engine) as db:
            state = get_state(db)
            if state is not None and state.run_id == receipt.run_id and state.generation == receipt.generation:
                invalidate_readiness(db, reason[:200])
            db.commit()
    except Exception:
        pass  # the attempt is already failing, and the exception that matters is the original one


def prepare_attempt(env: Harness, attempt: PlannedAttempt) -> Prepared:
    scenario = attempt.scenario
    reference = env.now().replace(second=0, microsecond=0)
    fixture = scenario.kind == "fixture"
    if not fixture:
        # The fault is injected and ticked after setup, so the data ends 30 ticks later: start early enough
        # that it ends at about the wall clock, where the incident's own timestamp will be.
        reference -= timedelta(seconds=FAULT_TICKS * TICK_SECONDS)
    request = SetupRequest(
        seed=zlib.crc32(scenario.scenario_id.encode()) & 0x7FFFFFFF,
        reference_time=reference,
        baseline_ticks=BASELINE_TICKS,
        tick_interval_seconds=TICK_SECONDS,
        deploys_per_service=DEPLOYS_PER_SERVICE,
        fixture_id=scenario.scenario_id if fixture else None,
    )
    try:
        receipt = prepare_evaluation_run(env.engine, env.sim, request)
    except EvaluationSetupError as exc:
        raise SetupFailed(f"setup failed at {exc.stage}") from None

    inject: dict[str, Any] | None = None
    box: dict[str, Any] = {}

    def checkpoint() -> None:
        # Runs with the shared lock held, so the hash and counts taken here are this attempt's own and no
        # other change can slip in before they are recorded as the expected state.
        box["checkpoint"] = _take_checkpoint(env, receipt)

    try:
        if not fixture:
            outcome: dict[str, Any] = {}

            def inject_and_tick() -> None:
                outcome["inject"] = env.sim.inject_scenario(scenario.scenario_id)
                env.sim.eval_tick(FAULT_TICKS)

            expected = EvaluationExpectation(run_id=receipt.run_id, generation=receipt.generation)
            with Session(bind=env.engine) as db:
                run_evaluation_ingestion_cycle(
                    db, env.sim, expected, while_locked=inject_and_tick, after_commit=checkpoint
                )
            inject = outcome.get("inject")
        else:
            with AdvisoryLock(env.engine):
                checkpoint()
            _confirm_fixture_checkpoint(receipt, box["checkpoint"])
    except Exception as exc:
        # The simulator may have been changed without the backend following, or the prepared state could not
        # be confirmed, so nothing is ready.
        _invalidate(env.engine, "preparation could not be confirmed", receipt)
        raise SetupFailed(f"preparation failed: {type(exc).__name__}") from None
    prepared_hash, counts = box["checkpoint"]
    return Prepared(receipt, prepared_hash, counts, inject)


def _take_checkpoint(env: Harness, receipt: SetupReceipt) -> tuple[str, dict[str, dict[str, int]]]:
    """The simulator's state hash and the backend's telemetry counts, once the stored state and the
    simulator are confirmed to still be this run's. The caller holds the shared lock."""
    with Session(bind=env.engine) as db:
        state = get_state(db)
        if state is None or state.ready is not True or state.run_id != receipt.run_id:
            raise Drift("the backend's evaluation state is not this run's")
        if state.generation != receipt.generation:
            raise Drift("the backend's generation changed during preparation")
        counts = telemetry_counts(db)
    status = env.sim.get_eval_status()
    if status.get("ready") is not True or status.get("generation") != receipt.generation:
        raise Drift("the simulator is not this run's during preparation")
    snapshot = status.get("snapshot_hash")
    if not isinstance(snapshot, str):
        raise Drift("the simulator did not report a state hash during preparation")
    return snapshot, counts


def _confirm_fixture_checkpoint(receipt: SetupReceipt, checkpoint: tuple[str, dict[str, dict[str, int]]]) -> None:
    """A fixture is never ticked, so its prepared state is exactly what setup reported."""
    snapshot, counts = checkpoint
    if snapshot != receipt.baseline_hash:
        raise Drift("the simulator's state is not the fixture baseline")
    reported = {c.service: {"logs": c.logs, "metrics": c.metrics, "deploys": c.deploys} for c in receipt.counts}
    if counts != reported:
        raise Drift("the backend's telemetry is not what setup reported")


# ---------------------------------------------------------------------------
# What an investigation left behind
# ---------------------------------------------------------------------------


def _loads(text: str | None) -> Any:
    if text is None:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"unparsed": text}


def collect_investigation(engine: Engine, incident_id: str) -> dict[str, Any]:
    """Reads everything the investigation wrote, without changing any of it."""
    key = uuid.UUID(incident_id)
    with Session(bind=engine) as db:
        incident = db.get(Incident, key)
        if incident is None:
            return {"found": False}
        tool_calls = db.scalars(select(ToolCall).where(ToolCall.incident_id == key).order_by(ToolCall.requested_at))
        evidence = db.scalars(select(Evidence).where(Evidence.incident_id == key)).all()
        hypotheses = db.scalars(select(Hypothesis).where(Hypothesis.incident_id == key)).all()
        audit = db.scalars(select(AuditLog).where(AuditLog.incident_id == key).order_by(AuditLog.created_at)).all()

        rows = [(a.action, _loads(a.detail_json) or {}) for a in audit]
        tool_rows = [
            {
                "id": str(t.id),
                "name": t.tool_name,
                "input": _loads(t.tool_input_json),
                "output": _loads(t.tool_output_json),
                "status": t.status,
                "is_side_effecting": t.is_side_effecting,
                "decided_at": t.decided_at,
                "executed_at": t.executed_at,
            }
            for t in tool_calls
        ]
        attempts = {d["attempt_no"]: d for action, d in rows if action == "llm_attempt"}
        contexts = {d["attempt_no"]: d for action, d in rows if action == "llm_request"}
        usage = [d for action, d in rows if action == "llm_call"]
        usage_by_attempt = {d["attempt_no"]: d for d in usage if "attempt_no" in d}
        model_calls = []
        for number in sorted(set(attempts) | set(contexts)):
            attempt = attempts.get(number, {})
            call = usage_by_attempt.get(number)
            model_calls.append(
                {
                    "attempt_no": number,
                    "outcome": attempt.get("outcome", "no_outcome_recorded"),
                    "counted": attempt.get("counted"),
                    "elapsed_ms": attempt.get("elapsed_ms"),
                    "error_kind": attempt.get("error_kind"),
                    "usage": call,
                    "context_sent": contexts.get(number),
                    "provenance": attempt.get("provenance"),
                }
            )
        outcome_rows = sum(1 for action, _ in rows if action == "llm_attempt")
        covered = (
            bool(model_calls)
            and outcome_rows == len(model_calls)
            and all(isinstance(c["provenance"], dict) for c in model_calls)
        )
        hypothesis_events = [d for action, d in rows if action == "hypothesis_generated"]
        # Evidence reached the model only if a later request was really sent after the call that gathered it.
        # A request recorded for an attempt that failed before sending (a preflight failure) was not sent.
        sent = {n for n in contexts if attempts.get(n, {}).get("counted") is True}
        delivered_tool_calls = {
            d["tool_call_id"]
            for action, d in rows
            if action == "tool_call" and d.get("status") == "executed" and (d.get("attempt_no", 0) + 1) in sent
        }
        evidence_rows = [
            {"id": str(e.id), "tool_call_id": str(e.tool_call_id), "type": e.evidence_type, "summary": e.summary}
            for e in evidence
        ]
        delivered_ids = [e["id"] for e in evidence_rows if e["tool_call_id"] in delivered_tool_calls]
        hypothesis_rows = [
            {
                "id": str(h.id),
                "summary": h.summary,
                "confidence": h.confidence,
                "reasoning": h.reasoning,
                "citations": [str(c.evidence_id) for c in h.citations],
            }
            for h in hypotheses
        ]
        return {
            "found": True,
            "incident": {
                "id": incident_id,
                "title": incident.title,
                "description": incident.description,
                "status": incident.status,
            },
            "tool_calls": tool_rows,
            "evidence": evidence_rows,
            "delivered_evidence_ids": delivered_ids,
            "hypotheses": hypothesis_rows,
            "proposals": [t for t in tool_rows if t["is_side_effecting"]],
            "model_calls": model_calls,
            "retry_provenance": {
                "version": RETRY_PROVENANCE_VERSION,
                "coverage": "complete" if covered else "incomplete",
            },
            "counted_model_calls": sum(1 for c in model_calls if c["counted"]),
            "final_text": next((d.get("final_text") for d in hypothesis_events if "final_text" in d), None),
            "confidence_stated": next((d.get("confidence_stated") for d in hypothesis_events), None),
            "errors": [d for action, d in rows if action == "llm_error"],
            "usage_totals": _usage_totals(
                [n for n, a in attempts.items() if a.get("counted") is True], usage_by_attempt
            ),
        }


def _usage_totals(counted: list[int], usage_by_attempt: dict[int, dict[str, Any]]) -> dict[str, Any]:
    """Token totals over every counted model call, not only those that reported usage. A call with no usage,
    or whose usage is only a lower bound, makes the exact total unknown; the sum of what is known is kept as a
    lower bound so nothing looks cheaper than it was."""
    numbers = sorted(counted)
    exact: list[int] = []
    missing: list[int] = []
    lower: list[int] = []
    prompt_known = completion_known = 0
    for number in numbers:
        row = usage_by_attempt.get(number)
        prompt = row.get("prompt_tokens") if row else None
        completion = row.get("completion_tokens") if row else None
        if isinstance(prompt, int):
            prompt_known += prompt
        if isinstance(completion, int):
            completion_known += completion
        if row is None or not isinstance(prompt, int) or not isinstance(completion, int):
            missing.append(number)
        elif row.get("usage_lower_bound"):
            lower.append(number)
        else:
            exact.append(number)
    complete = bool(numbers) and not missing and not lower
    rows = list(usage_by_attempt.values())
    return {
        "counted_calls": len(numbers),
        "calls_with_exact_usage": len(exact),
        "calls_without_usage": missing,
        "calls_with_lower_bound_usage": lower,
        "complete": complete,
        "prompt_tokens": prompt_known if complete else None,
        "completion_tokens": completion_known if complete else None,
        "prompt_tokens_lower_bound": prompt_known,
        "completion_tokens_lower_bound": completion_known,
        "model": next((u.get("model") for u in rows if u.get("model")), None),
        "provider": next((u.get("provider") for u in rows if u.get("provider")), None),
    }


def undelivered_citations(collected: dict[str, Any]) -> list[str]:
    """Citations to evidence that was not delivered to this investigation's model. A scorer must not count
    these: the citation points at something the model never saw."""
    delivered = set(collected.get("delivered_evidence_ids", []))
    return sorted({c for h in collected.get("hypotheses", []) for c in h["citations"] if c not in delivered})


def run_config() -> dict[str, Any]:
    s = get_settings()
    return {
        "provider": s.llm_provider,
        "anthropic_model": s.anthropic_model,
        "anthropic_effort": s.anthropic_effort or None,
        "anthropic_max_output_tokens": s.anthropic_max_output_tokens,
        "anthropic_timeout_seconds": s.anthropic_timeout_seconds,
        "gemini_model": s.gemini_model,
        "gemini_generation": dict(GEMINI_GENERATION),
        "model_call_ceiling": MODEL_CALL_CEILING,
        "max_tool_iterations": MAX_TOOL_ITERATIONS,
        "hidden_sdk_retries": 0,
        "gemini_limits": {
            "requests_per_minute": pacing.REQUESTS_PER_MINUTE,
            "input_tokens_per_minute": pacing.INPUT_TOKENS_PER_MINUTE,
            "requests_per_day": pacing.REQUESTS_PER_DAY,
        },
        "evaluation_mode": s.evaluation_mode,
        "harness_version": HARNESS_VERSION,
        "baseline_ticks": BASELINE_TICKS,
        "fault_ticks": FAULT_TICKS,
        "tick_seconds": TICK_SECONDS,
    }


def ran_under_current_config(records: list[dict[str, Any]]) -> bool:
    """Whether an earlier sweep can be continued or rerun now without mixing configurations."""
    # Through JSON and back, so it compares the way the records were written.
    return all_configured_as(records, json.loads(json.dumps(run_config())))


# ---------------------------------------------------------------------------
# One attempt, and a sweep of them
# ---------------------------------------------------------------------------


@dataclass
class Harness:
    engine: Engine
    sim: Any  # SimSystemClient, or a fake with the same calls
    http: GuardedHttp
    writer: RecordWriter
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    sse_timeout_seconds: float = 600.0
    # How long the audit trail must stay quiet, and how long to wait for it to, before an investigation whose
    # stream ended without a result is accepted as stopped.
    settle_seconds: float = 3.0
    termination_wait_seconds: float = 180.0
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    # Declared by whoever launches the sweep. The runtime has no source of its own: the rubric belongs to the
    # evaluator, whose files the harness does not read. None stays None in the records.
    rubric_version: str | None = None
    # Whether today's quota still covers a whole investigation; asked before anything is set up.
    quota_room: Callable[[], bool] = lambda: _quota_room()


def _quota_room() -> bool:
    if get_settings().llm_provider.lower() != "gemini":
        return True
    try:
        return pacing.remaining_today() >= MODEL_CALL_CEILING
    except pacing.LedgerError:
        return False


def run_attempt(
    env: Harness, attempt: PlannedAttempt, *, rerun_of: dict[str, str] | None = None
) -> tuple[str, dict[str, Any]]:
    """Runs and records one attempt. Returns (status, the finished record). Raises HarnessStop only after
    the attempt's own failed record has been written."""
    attempt_id = uuid.uuid4().hex
    scenario = attempt.scenario
    title, description = intake_for(scenario.scenario_id)
    env.writer.append(
        "attempt_started",
        {
            "attempt_id": attempt_id,
            "scenario_id": scenario.scenario_id,
            "split": scenario.split,
            "kind": scenario.kind,
            "repeat": attempt.repeat,
            "rerun_of": rerun_of,
            "rubric_version": env.rubric_version,
            "config": run_config(),
        },
    )
    record: dict[str, Any] = {"attempt_id": attempt_id, "scenario_id": scenario.scenario_id, "repeat": attempt.repeat}
    stop: HarnessStop | None = None
    status = "crashed"
    try:
        prepared = prepare_attempt(env, attempt)
        record["setup"] = {
            "run_id": str(prepared.receipt.run_id),
            "generation": prepared.receipt.generation,
            "baseline_hash": prepared.receipt.baseline_hash,
            "prepared_hash": prepared.prepared_hash,
            "reference_time": prepared.receipt.reference_time,
            "seed": prepared.receipt.seed,
            "fixture_id": prepared.receipt.fixture_id or None,
            "fixture_version": prepared.receipt.fixture_version or None,
            "counts": [vars(c) for c in prepared.receipt.counts],
            "inject": prepared.inject,
        }
        record["before"] = check_state(env.engine, env.sim, prepared, "before the investigation")

        incident_id = env.http.create_incident(title, description)
        record["intake"] = {"title": title, "description": description, "incident_id": incident_id}
        capture = env.http.stream_investigation(incident_id, timeout_seconds=env.sse_timeout_seconds)
        record["sse"] = {
            "http_status": capture.http_status,
            "events": capture.events,
            "timed_out": capture.timed_out,
            "transport_error": capture.transport_error,
            "parse_errors": capture.parse_errors,
            "first_event_ms": capture.first_event_ms,
            "total_ms": capture.total_ms,
            "pacing_wait_ms": capture.pacing_wait_ms,  # not included in any timing above
        }

        termination: dict[str, Any] | None = None
        if not _stream_complete(capture):
            termination = verify_termination(env, incident_id, rejected=_rejected(capture))
            record["termination"] = termination
        # Collected before the final checks, so a drift or violation found afterwards still leaves what the
        # investigation produced in the record.
        collected = collect_investigation(env.engine, incident_id)
        record["investigation"] = collected
        if termination is not None and not termination["verified"] and "retry_provenance" in collected:
            collected["retry_provenance"]["coverage"] = "incomplete"  # more calls may still be made
        record["undelivered_citations"] = undelivered_citations(collected)
        if termination is not None and not termination["verified"]:
            raise TerminationUnverified("the investigation was not shown to have stopped after its stream ended")
        record["after"] = check_state(env.engine, env.sim, prepared, "after the investigation")
        executed = [
            t["name"] for t in collected.get("tool_calls", []) if t["is_side_effecting"] and t["status"] == "executed"
        ]
        if executed:
            raise IntegrityViolation("a side-effecting tool call was executed during an investigation")
        status = _investigation_status(capture, collected)
    except HarnessStop as exc:
        stop, status = exc, exc.status
        record["detail"] = str(exc)
    except Exception as exc:
        status = "crashed"
        record["detail"] = f"{type(exc).__name__}: {exc}"
        record["traceback"] = traceback.format_exc()
    record["status"] = status
    env.writer.append("attempt_finished", record)
    if stop is not None:
        raise stop
    return status, record


TERMINAL_ACTIONS = ("hypothesis_generated", "llm_error")


def _stream_complete(capture: SseCapture) -> bool:
    """The stream reached the backend's own `done` event, which is sent only after the investigation ended."""
    return (
        capture.http_status == 200
        and not capture.timed_out
        and capture.transport_error is None
        and bool(capture.of_type("done"))
    )


def _rejected(capture: SseCapture) -> bool:
    """The backend answered with a client error before streaming, which it does before any investigation work."""
    return capture.http_status is not None and 400 <= capture.http_status < 500


def verify_termination(env: Harness, incident_id: str, *, rejected: bool = False) -> dict[str, Any]:
    """Waits until the incident's investigation has demonstrably stopped. That needs positive evidence: a
    terminal audit row, followed by no further row for the settle time, or the backend's own rejection of the
    request. An absence of rows proves nothing, since a queued worker may still start, so it is unverified."""
    key = uuid.UUID(incident_id)
    started = env.clock()
    last_count: int | None = None
    stable_since = started
    while True:
        with Session(bind=env.engine) as db:
            rows = db.execute(select(AuditLog.action, AuditLog.detail_json).where(AuditLog.incident_id == key)).all()
        actions = [action for action, _ in rows]
        # Time spent waiting for the rate limit is not time the investigation failed to finish in.
        allowed = env.termination_wait_seconds + sum(
            (_loads(detail) or {}).get("seconds", 0) for action, detail in rows if action == "pacing_wait"
        )
        now = env.clock()
        if len(actions) != last_count:
            last_count, stable_since = len(actions), now
        ended = any(a in TERMINAL_ACTIONS for a in actions)
        if rejected and not actions:
            return {"verified": True, "rejected": True, "audit_rows": 0, "waited_ms": 0}
        if ended and now - stable_since >= env.settle_seconds:
            return {"verified": True, "audit_rows": len(actions), "waited_ms": round((now - started) * 1000)}
        if now - started >= allowed:
            return {"verified": False, "audit_rows": len(actions), "waited_ms": round((now - started) * 1000)}
        env.sleep(0.25)


QUOTA_ERROR_KINDS = ("quota", "quota_exhausted")


def _investigation_status(capture: SseCapture, collected: dict[str, Any]) -> str:
    # A quota failure says nothing about the agent, so it is not filed with the agent's failures.
    if any(e.get("kind") in QUOTA_ERROR_KINDS for e in collected.get("errors") or []):
        return "quota_failed"
    if capture.timed_out:
        return "sse_timeout"
    if capture.transport_error or capture.http_status != 200:
        return "sse_failed"
    if capture.parse_errors or not capture.of_type("done"):
        return "sse_failed"
    if capture.of_type("error") or not collected.get("hypotheses"):
        return "investigation_failed"
    return "completed"


def run_sweep(
    env: Harness,
    plan: list[PlannedAttempt],
    *,
    manifest_version: int,
    rerun_of: dict[int, dict[str, str]] | None = None,
    resumed_from: str | None = None,
) -> dict[str, Any]:
    """Runs the plan in order. A setup failure, drift, an integrity violation, a crash of the harness
    itself or running out of quota stops the sweep; a failed investigation does not, and is kept as one."""
    env.writer.append(
        "sweep_started",
        {
            "manifest_version": manifest_version,
            "plan": [
                {"scenario_id": a.scenario.scenario_id, "repeat": a.repeat}
                | ({"rerun_of": rerun_of[i]} if rerun_of and i in rerun_of else {})
                for i, a in enumerate(plan)
            ],
            "config": run_config(),
        }
        | ({"resumed_from": resumed_from} if resumed_from else {}),
    )
    results: list[dict[str, str]] = []
    stopped: str | None = None
    try:
        env.http.login()
    except Exception as exc:
        env.writer.append("sweep_finished", {"stopped": f"login failed: {type(exc).__name__}", "results": results})
        return {"stopped": "login", "results": results}
    for index, attempt in enumerate(plan):
        link = (rerun_of or {}).get(index)
        if not env.quota_room():
            stopped = "quota_exhausted"
            break
        try:
            status, record = run_attempt(env, attempt, rerun_of=link)
        except HarnessStop as exc:
            results.append(
                {"scenario_id": attempt.scenario.scenario_id, "repeat": str(attempt.repeat), "status": exc.status}
            )
            stopped = exc.status
            break
        results.append({"scenario_id": attempt.scenario.scenario_id, "repeat": str(attempt.repeat), "status": status})
        if status in ("crashed", "quota_failed"):
            stopped = status
            break
    env.writer.append("sweep_finished", {"stopped": stopped, "results": results})
    return {"stopped": stopped, "results": results}
