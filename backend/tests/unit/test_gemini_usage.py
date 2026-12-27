"""What a Gemini run records about its model and token usage: a count that was not reported is null, never zero
(TASKS.md item 10). The real SDK types are used over a fake client, so no model is called."""

import json
from typing import Any

import pytest
from app.agent import provider
from app.agent.budget import ModelCallBudget
from app.agent.orchestrator import run_investigation
from app.config import get_settings
from app.models import AuditLog, Incident
from app.seed import seed_services
from evaluation import collection
from evaluator import score_records as sr
from google import genai
from google.genai import types
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.unit.test_orchestrator import _make_incident

MODEL = "gemini-3.5-flash-lite"
TEXT = "HYPOTHESIS:\nSomething broke.\n\nCONFIDENCE: low"


def reply(text: str | None = TEXT, *, usage: dict[str, int] | None = None, finish: str = "STOP") -> Any:
    parts = [types.Part.from_text(text=text)] if text is not None else []
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=parts), finish_reason=finish)],
        usage_metadata=None if usage is None else types.GenerateContentResponseUsageMetadata(**usage),
    )


BOTH = {"prompt_token_count": 12, "candidates_token_count": 3, "total_token_count": 15}


def use(monkeypatch: pytest.MonkeyPatch, outcome: Any) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    class Client:
        def __init__(self, **_kwargs: Any) -> None:
            self.models = self

        def generate_content(self, **kwargs: Any) -> Any:
            sent.append(kwargs)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

    monkeypatch.setattr(genai, "Client", Client)
    monkeypatch.setattr(get_settings(), "llm_provider", "gemini")
    monkeypatch.setattr(get_settings(), "gemini_model", MODEL)
    return sent


@pytest.fixture
def incident(db_session: Session) -> Incident:
    seed_services(db_session)
    return _make_incident(db_session)


def investigate(db: Session, incident: Incident) -> dict[str, list[dict[str, Any]]]:
    list(run_investigation(db, incident, ModelCallBudget()))
    rows: dict[str, list[dict[str, Any]]] = {}
    for row in db.scalars(select(AuditLog).where(AuditLog.incident_id == incident.id)):
        rows.setdefault(row.action, []).append(json.loads(row.detail_json))
    return rows


@pytest.mark.parametrize(
    ("response", "known"),
    [
        (reply(usage=BOTH), (12, 3)),
        (reply(usage={**BOTH, "candidates_token_count": 0, "total_token_count": 12}), (12, 0)),  # a reported zero stays
        (reply(usage=None), (None, None)),
        (reply(usage={"prompt_token_count": 12}), (None, None)),
        (reply(usage={"candidates_token_count": 3}), (None, None)),
        (reply(None, usage=None, finish="SAFETY"), (None, None)),  # refused, no text
        (reply(None, usage={"prompt_token_count": 12}, finish="SAFETY"), (None, None)),
        (types.GenerateContentResponse(candidates=None, usage_metadata=None), (None, None)),  # blocked prompt
    ],
)
def test_a_call_records_its_model_and_only_the_usage_that_was_reported(
    db_session: Session,
    incident: Incident,
    monkeypatch: pytest.MonkeyPatch,
    response: Any,
    known: tuple[int | None, int | None],
) -> None:
    use(monkeypatch, response)

    rows = investigate(db_session, incident)

    (call,) = rows["llm_call"]
    # Only a normal stop with text is allowed to become a hypothesis.
    candidates = response.candidates or []
    assert ("hypothesis_generated" in rows) is bool(candidates and candidates[0].finish_reason.name == "STOP")

    assert (call["provider"], call["model"]) == ("gemini", MODEL)
    assert (call["prompt_tokens"], call["completion_tokens"]) == known
    assert call["usage_known"] is (None not in known)


def test_a_failed_call_records_no_usage_row(
    db_session: Session, incident: Incident, monkeypatch: pytest.MonkeyPatch
) -> None:
    use(monkeypatch, TimeoutError("provider timed out"))

    rows = investigate(db_session, incident)

    assert "llm_call" not in rows and rows["llm_attempt"][0]["outcome"] == "api_error"


def test_the_run_records_the_model_and_the_settings_actually_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(provider.GEMINI_GENERATION, "temperature", 0.5)
    sent = use(monkeypatch, reply(usage=BOTH))

    provider.call_gemini([{"role": "user", "content": "x"}], [])
    config = collection.run_config()

    assert (sent[0]["model"], config["gemini_model"]) == (MODEL, MODEL)
    assert config["gemini_generation"] == provider.GEMINI_GENERATION
    assert sent[0]["config"].temperature == 0.5 and sent[0]["config"].max_output_tokens is None


def sent_call(n: int, usage: dict[str, Any] | None) -> dict[str, Any]:
    return {"attempt_no": n, "counted": True, "outcome": "ok" if usage else "api_error", "usage": usage}


def test_the_scorer_reports_unknown_usage_as_null_and_leaves_it_out_of_totals() -> None:
    nothing = sr._usage({"model_calls": [sent_call(1, None)]})
    assert (nothing["prompt_tokens_known"], nothing["completion_tokens_known"]) == (None, None)
    assert nothing["tokens_complete"] is False and nothing["calls_without_usage"] == [1]
    assert nothing["calls"][0]["prompt_tokens"] is None

    part = sr._usage({"model_calls": [sent_call(1, {"prompt_tokens": 12, "completion_tokens": 3}), sent_call(2, None)]})
    assert (part["prompt_tokens_known"], part["completion_tokens_known"]) == (12, 3)
    assert part["tokens_are_lower_bounds"] is True

    # No call was sent, so zero is the true count.
    assert sr._usage({"model_calls": []})["prompt_tokens_known"] == 0
