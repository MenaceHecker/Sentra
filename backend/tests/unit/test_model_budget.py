"""Model-call accounting: every invocation counts, including failures and retries; only a failure before
a request is sent does not; the ceiling is a stop, never a result; no SDK retries hide a call."""

import json
import sys
import types
from typing import Any

import pytest
from app import agent
from app.agent import orchestrator
from app.agent.budget import MODEL_CALL_CEILING, ModelCallBudget
from app.agent.orchestrator import ErrorEvent, HypothesisEvent, run_investigation
from app.agent.provider import PreflightError, ProviderResponse
from app.config import get_settings
from app.models import AuditLog, Hypothesis
from app.seed import seed_services
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.unit.test_orchestrator import GOOD_HYPOTHESIS, _make_incident, _make_tool_call_req

STATUS = {"service": "checkout-service"}


def tool_turn() -> ProviderResponse:
    return ProviderResponse(content=None, tool_calls=[_make_tool_call_req("get_service_status", STATUS)])


def scripted(monkeypatch: pytest.MonkeyPatch, steps: list[Any]) -> list[int]:
    """call_llm that plays steps in order (a response, or an exception to raise) and counts its calls."""
    calls: list[int] = []

    def call(messages: list[dict], schemas: list[dict], **_kw: Any) -> ProviderResponse:
        calls.append(len(calls) + 1)
        step = steps[min(len(calls) - 1, len(steps) - 1)]
        if isinstance(step, BaseException):
            raise step
        return step

    monkeypatch.setattr("app.agent.orchestrator.call_llm", call)
    return calls


def audit(db: Session, incident_id: Any, action: str) -> list[dict[str, Any]]:
    rows = db.scalars(select(AuditLog).where(AuditLog.incident_id == incident_id, AuditLog.action == action))
    # The query has no order and rows from one transaction share a timestamp, so sort by attempt number.
    return sorted((json.loads(r.detail_json) for r in rows), key=lambda d: d.get("attempt_no") or 0)


@pytest.fixture
def incident(db_session: Session):
    seed_services(db_session)
    return _make_incident(db_session)


def test_a_normal_investigation_counts_each_call_and_records_an_attempt_for_it(
    db_session: Session, incident: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripted(monkeypatch, [tool_turn(), ProviderResponse(content=GOOD_HYPOTHESIS)])
    budget = ModelCallBudget()

    events = list(run_investigation(db_session, incident, budget))

    assert any(isinstance(e, HypothesisEvent) for e in events)
    assert budget.sent == 2 and budget.preflight_failures == 0
    attempts = audit(db_session, incident.id, "llm_attempt")
    assert [(a["attempt_no"], a["outcome"], a["counted"]) for a in attempts] == [(1, "ok", True), (2, "ok", True)]
    assert [c["attempt_no"] for c in audit(db_session, incident.id, "llm_call")] == [1, 2]
    assert audit(db_session, incident.id, "tool_call")[0]["attempt_no"] == 1


def test_a_failed_call_is_counted_and_kept_as_a_failure(
    db_session: Session, incident: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripted(monkeypatch, [tool_turn(), TimeoutError("provider timed out")])
    budget = ModelCallBudget()

    events = list(run_investigation(db_session, incident, budget))

    assert isinstance(events[-1], ErrorEvent) and not any(isinstance(e, HypothesisEvent) for e in events)
    assert budget.sent == 2
    assert audit(db_session, incident.id, "llm_attempt")[-1]["outcome"] == "api_error"
    assert audit(db_session, incident.id, "llm_attempt")[-1]["counted"] is True
    assert db_session.scalars(select(Hypothesis)).all() == []


def test_an_unusable_response_is_counted_and_is_not_a_hypothesis(
    db_session: Session, incident: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusal = ProviderResponse(content="HYPOTHESIS:\nx\n\nCONFIDENCE: high", error_kind="refusal", error="declined")
    scripted(monkeypatch, [refusal])
    budget = ModelCallBudget()

    events = list(run_investigation(db_session, incident, budget))

    assert isinstance(events[-1], ErrorEvent) and budget.sent == 1
    assert audit(db_session, incident.id, "llm_attempt")[0]["outcome"] == "unusable"
    assert db_session.scalars(select(Hypothesis)).all() == []


def test_a_preflight_failure_is_not_a_model_call(
    db_session: Session, incident: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = scripted(monkeypatch, [PreflightError("history cannot be translated")])
    budget = ModelCallBudget()

    events = list(run_investigation(db_session, incident, budget))

    assert isinstance(events[-1], ErrorEvent)
    assert (budget.sent, budget.preflight_failures) == (0, 1)
    attempt = audit(db_session, incident.id, "llm_attempt")[0]
    assert (attempt["outcome"], attempt["counted"]) == ("preflight_error", False)
    assert audit(db_session, incident.id, "llm_error")[0]["kind"] == "preflight"
    assert len(calls) == 1


def test_the_ceiling_stops_the_investigation_before_the_next_call_is_sent(
    db_session: Session, incident: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = scripted(monkeypatch, [tool_turn()])  # asks for a tool forever; production limits, nothing patched
    budget = ModelCallBudget()

    events = list(run_investigation(db_session, incident, budget))

    assert orchestrator.MAX_TOOL_ITERATIONS == MODEL_CALL_CEILING == 25  # the loop can use the whole budget
    assert len(calls) == 25 and budget.sent == 25  # all twenty-five were used, and no 26th was sent
    assert isinstance(events[-1], ErrorEvent) and not any(isinstance(e, HypothesisEvent) for e in events)
    assert audit(db_session, incident.id, "llm_error")[-1]["kind"] == "iteration_limit"
    assert db_session.scalars(select(Hypothesis)).all() == []
    assert incident.status == "investigating"  # not a result


def test_the_ceiling_is_shared_with_calls_already_spent(
    db_session: Session, incident: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = scripted(monkeypatch, [tool_turn(), ProviderResponse(content=GOOD_HYPOTHESIS)])
    budget = ModelCallBudget(sent=24)

    events = list(run_investigation(db_session, incident, budget))

    assert len(calls) == 1 and isinstance(events[-1], ErrorEvent)  # the 25th call was allowed, the 26th was not
    assert audit(db_session, incident.id, "llm_error")[-1]["kind"] == "budget_exhausted"
    last = audit(db_session, incident.id, "llm_attempt")[-1]
    assert (last["outcome"], last["counted"]) == ("budget_exhausted", False)
    assert db_session.scalars(select(Hypothesis)).all() == []
    assert incident.status == "investigating"  # not a result


def test_running_out_of_iterations_is_a_failure_even_if_the_last_turn_carried_text(
    db_session: Session, incident: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(orchestrator, "MAX_TOOL_ITERATIONS", 3)
    chatty = ProviderResponse(content=GOOD_HYPOTHESIS, tool_calls=[_make_tool_call_req("get_service_status", STATUS)])
    scripted(monkeypatch, [chatty])

    events = list(run_investigation(db_session, incident, ModelCallBudget()))

    assert isinstance(events[-1], ErrorEvent) and "iteration limit" in events[-1].message
    assert db_session.scalars(select(Hypothesis)).all() == []
    assert audit(db_session, incident.id, "llm_error")[-1]["kind"] == "iteration_limit"


def test_evaluation_mode_records_the_exact_context_and_the_raw_final_text(
    db_session: Session, incident: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "evaluation_mode", True)
    scripted(monkeypatch, [tool_turn(), ProviderResponse(content="HYPOTHESIS:\nA thing.\n\nREASONING: guess")])

    list(run_investigation(db_session, incident, ModelCallBudget()))

    first, second = audit(db_session, incident.id, "llm_request")
    assert first["attempt_no"] == 1 and second["attempt_no"] == 2
    assert [m["role"] for m in first["messages"]] == ["system", "user"]
    assert [m["role"] for m in second["messages"]][-1] == "tool"  # what the model saw after its tool call
    assert {t["name"] for t in first["tool_schemas"]} >= {"query_logs", "get_metrics"}
    generated = audit(db_session, incident.id, "hypothesis_generated")[0]
    assert generated["final_text"].startswith("HYPOTHESIS:") and generated["confidence_stated"] is False


def test_a_stated_confidence_is_marked_stated_and_outside_evaluation_mode_nothing_extra_is_stored(
    db_session: Session, incident: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripted(monkeypatch, [ProviderResponse(content=GOOD_HYPOTHESIS)])

    list(run_investigation(db_session, incident, ModelCallBudget()))

    generated = audit(db_session, incident.id, "hypothesis_generated")[0]
    assert generated["confidence_stated"] is True and "final_text" not in generated
    assert audit(db_session, incident.id, "llm_request") == []


# ---------------------------------------------------------------------------
# No hidden SDK retries, and what counts as preflight in the Claude adapter
# ---------------------------------------------------------------------------


def test_the_openai_adapter_disables_sdk_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            seen.update(kwargs)
            self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=self._create))

        def _create(self, **_kw: Any) -> Any:
            message = types.SimpleNamespace(content="done", tool_calls=None)
            choice = types.SimpleNamespace(message=message, finish_reason="stop")
            return types.SimpleNamespace(choices=[choice], usage=None)

    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(OpenAI=Client))

    agent.provider.call_openai([{"role": "user", "content": "x"}], [])

    assert seen["max_retries"] == 0


def test_the_gemini_adapter_allows_one_attempt_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from google import genai

    seen: dict[str, Any] = {}

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            seen.update(kwargs)
            self.models = types.SimpleNamespace(
                generate_content=lambda **_kw: types.SimpleNamespace(candidates=[], usage_metadata=None)
            )

    monkeypatch.setattr(genai, "Client", Client)

    agent.provider.call_gemini([{"role": "user", "content": "x"}], [])

    assert seen["http_options"].retry_options.attempts == 1


def test_the_claude_adapter_disables_sdk_retries_and_separates_preflight_from_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import anthropic

    built: dict[str, Any] = {}
    sent: list[int] = []

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            built.update(kwargs)
            self.messages = types.SimpleNamespace(create=self._create)

        def _create(self, **_kw: Any) -> Any:
            sent.append(1)
            raise TimeoutError("after the request left")

    monkeypatch.setattr(anthropic, "Anthropic", Client)
    good = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]

    with pytest.raises(TimeoutError):  # sent, so not a preflight failure and counted
        agent.provider.call_claude(good, [])
    assert built["max_retries"] == 0 and sent == [1]

    with pytest.raises(PreflightError):  # a history that cannot be translated: nothing is sent
        agent.provider.call_claude([{"role": "tool", "tool_call_id": "x", "content": "orphan"}], [])
    assert sent == [1]

    class Broken:
        def __init__(self, **_kw: Any) -> None:
            raise RuntimeError("no api key")

    monkeypatch.setattr(anthropic, "Anthropic", Broken)
    with pytest.raises(PreflightError):  # the client could not even be built
        agent.provider.call_claude(good, [])
    assert sent == [1]
