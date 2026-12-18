"""Tests for the Claude adapter in app/agent/provider.py.

Everything here is mocked: no API key, no network, no real model. The fake
client records what the adapter sends so request translation can be checked,
and hands back Claude SDK message objects built from synthetic content.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from anthropic.types import Message, TextBlock, ThinkingBlock, ToolUseBlock, Usage
from app.agent import provider
from app.agent.orchestrator import ErrorEvent, HypothesisEvent, ToolCallEvent, run_investigation
from app.agent.provider import ClaudeRequestError, ProviderResponse, call_claude, call_llm
from app.config import Settings
from app.models import AuditLog, Hypothesis, Incident, ToolCall, User
from app.seed import seed_services
from sqlalchemy.orm import Session

# ---------------------------------------------------------------------------
# Helpers: fake Claude responses and a fake client
# ---------------------------------------------------------------------------

GOOD_HYPOTHESIS = (
    "HYPOTHESIS:\nThe error spike followed deploy a1b2c3 by three minutes.\n\n"
    "CONFIDENCE: high\n"
    "REASONING: Strong temporal correlation."
)


def _usage(**overrides: Any) -> Usage:
    values: dict[str, Any] = {"input_tokens": 100, "output_tokens": 20}
    values.update(overrides)
    return Usage(**values)


def _message(content: list[Any], stop_reason: str = "end_turn", usage: Usage | None = None, **extra: Any) -> Message:
    return Message(
        id="msg_test",
        content=content,
        model=extra.pop("model", "claude-test-model"),
        role="assistant",
        stop_reason=stop_reason,
        type="message",
        usage=usage if usage is not None else _usage(),
        **extra,
    )


def _text(text: str) -> TextBlock:
    return TextBlock(type="text", text=text)


def _tool_use(name: str, args: dict[str, Any], tool_id: str | None = None) -> ToolUseBlock:
    return ToolUseBlock(type="tool_use", id=tool_id or f"toolu_{uuid.uuid4().hex[:8]}", name=name, input=args)


class FakeClaudeClient:
    """Stands in for anthropic.Anthropic. Records constructor args and every create() call."""

    instances: list[FakeClaudeClient] = []
    responses: list[Any] = []

    def __init__(self, **kwargs: Any) -> None:
        self.init_kwargs = kwargs
        self.create_calls: list[dict[str, Any]] = []
        self.messages = SimpleNamespace(create=self._create)
        FakeClaudeClient.instances.append(self)

    def _create(self, **kwargs: Any) -> Any:
        self.create_calls.append(kwargs)
        item = FakeClaudeClient.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    @classmethod
    def reset(cls, responses: list[Any]) -> None:
        cls.instances = []
        cls.responses = list(responses)

    @classmethod
    def all_create_calls(cls) -> list[dict[str, Any]]:
        return [call for instance in cls.instances for call in instance.create_calls]


@pytest.fixture
def fake_claude(monkeypatch: pytest.MonkeyPatch) -> type[FakeClaudeClient]:
    import anthropic

    monkeypatch.setattr(anthropic, "Anthropic", FakeClaudeClient)
    FakeClaudeClient.reset([])
    return FakeClaudeClient


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "llm_provider": "anthropic",
        "anthropic_api_key": "test-key-not-real",
        "anthropic_model": "claude-configured-model",
        "_env_file": None,
    }
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def claude_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    settings = _settings()
    monkeypatch.setattr(provider, "get_settings", lambda: settings)
    return settings


SCHEMAS = [
    {
        "name": "get_service_status",
        "description": "Current status of a service",
        "parameters": {"type": "object", "properties": {"service": {"type": "string"}}, "required": ["service"]},
    },
    {
        "name": "search_runbooks",
        "description": "Search runbooks",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    },
]

BASE_MESSAGES: list[dict[str, Any]] = [
    {"role": "system", "content": "You are an incident investigator."},
    {"role": "user", "content": "Incident: synthetic outage"},
]


def _assistant_with_calls(calls: list[tuple[str, str, dict[str, Any]]], **extra: Any) -> dict[str, Any]:
    """An assistant message the way the orchestrator builds it: content None, tool_calls with JSON-string args."""
    tool_calls = []
    for index, (call_id, name, args) in enumerate(calls):
        entry: dict[str, Any] = {
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
            "provider_metadata": extra.get("first_metadata") if index == 0 else None,
        }
        tool_calls.append(entry)
    return {"role": "assistant", "content": extra.get("content"), "tool_calls": tool_calls}


# ---------------------------------------------------------------------------
# Request translation
# ---------------------------------------------------------------------------


def test_system_message_becomes_system_param_and_user_stays_user() -> None:
    system, out = provider._build_claude_messages(BASE_MESSAGES)

    assert system == "You are an incident investigator."
    assert out == [{"role": "user", "content": "Incident: synthetic outage"}]


def test_multiple_tool_calls_and_results_keep_matching_ids_in_one_user_message() -> None:
    messages = [
        *BASE_MESSAGES,
        _assistant_with_calls(
            [
                ("call_a", "get_service_status", {"service": "svc-one"}),
                ("call_b", "search_runbooks", {"query": "slow"}),
            ]
        ),
        {"role": "tool", "tool_call_id": "call_a", "content": "status result"},
        {"role": "tool", "tool_call_id": "call_b", "content": "runbook result"},
    ]

    _, out = provider._build_claude_messages(messages)

    assert [m["role"] for m in out] == ["user", "assistant", "user"]
    tool_uses = [b for b in out[1]["content"] if b["type"] == "tool_use"]
    assert [(b["id"], b["name"], b["input"]) for b in tool_uses] == [
        ("call_a", "get_service_status", {"service": "svc-one"}),
        ("call_b", "search_runbooks", {"query": "slow"}),
    ]
    results = out[2]["content"]
    assert [(b["type"], b["tool_use_id"], b["content"]) for b in results] == [
        ("tool_result", "call_a", "status result"),
        ("tool_result", "call_b", "runbook result"),
    ]


def test_results_may_arrive_in_any_order_as_long_as_ids_match() -> None:
    messages = [
        *BASE_MESSAGES,
        _assistant_with_calls([("call_a", "get_service_status", {"service": "x"}), ("call_b", "search_runbooks", {})]),
        {"role": "tool", "tool_call_id": "call_b", "content": "second first"},
        {"role": "tool", "tool_call_id": "call_a", "content": "first second"},
    ]

    _, out = provider._build_claude_messages(messages)

    assert [b["tool_use_id"] for b in out[2]["content"]] == ["call_b", "call_a"]


def test_recorded_content_is_replayed_in_its_original_order() -> None:
    recorded = [
        {"type": "thinking", "thinking": "", "signature": "synthetic-signature"},
        {"type": "text", "text": "Checking the service first."},
        {"type": "tool_use", "id": "call_a", "name": "get_service_status", "input": {"service": "x"}},
        {"type": "text", "text": "Now the runbooks."},
        {"type": "tool_use", "id": "call_b", "name": "search_runbooks", "input": {"query": "q"}},
    ]
    messages = [
        *BASE_MESSAGES,
        _assistant_with_calls(
            [("call_a", "get_service_status", {"service": "x"}), ("call_b", "search_runbooks", {"query": "q"})],
            first_metadata={"anthropic_content_blocks": recorded},
        ),
        {"role": "tool", "tool_call_id": "call_a", "content": "ok"},
        {"role": "tool", "tool_call_id": "call_b", "content": "ok too"},
    ]

    _, out = provider._build_claude_messages(messages)

    assert out[1]["content"] == recorded


def test_interleaved_response_survives_a_full_round_trip() -> None:
    """Claude's own blocks -> normalise -> orchestrator-shaped history -> translate: order unchanged."""
    original = _message(
        [
            ThinkingBlock(type="thinking", thinking="", signature="synthetic-signature"),
            _text("First, status."),
            _tool_use("get_service_status", {"service": "x"}, "toolu_1"),
            _text("Then runbooks."),
            _tool_use("search_runbooks", {"query": "q"}, "toolu_2"),
        ],
        stop_reason="tool_use",
    )
    normalised = provider._normalise_claude_response(original)
    history_assistant = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
                "provider_metadata": tc.provider_metadata,
            }
            for tc in normalised.tool_calls
        ],
    }
    messages = [
        *BASE_MESSAGES,
        history_assistant,
        {"role": "tool", "tool_call_id": "toolu_1", "content": "a"},
        {"role": "tool", "tool_call_id": "toolu_2", "content": "b"},
    ]

    _, out = provider._build_claude_messages(messages)

    expected = [b.model_dump(mode="json", exclude_none=True) for b in original.content]
    assert out[1]["content"] == expected
    assert [b["type"] for b in out[1]["content"]] == ["thinking", "text", "tool_use", "text", "tool_use"]


def test_recorded_content_that_no_longer_matches_the_history_is_rejected() -> None:
    recorded = [{"type": "tool_use", "id": "call_other", "name": "get_service_status", "input": {}}]
    messages = [
        *BASE_MESSAGES,
        _assistant_with_calls(
            [("call_a", "get_service_status", {"service": "x"})],
            first_metadata={"anthropic_content_blocks": recorded},
        ),
        {"role": "tool", "tool_call_id": "call_a", "content": "ok"},
    ]

    with pytest.raises(ClaudeRequestError, match="does not match"):
        provider._build_claude_messages(messages)


def test_recorded_content_with_changed_arguments_is_rejected() -> None:
    recorded = [{"type": "tool_use", "id": "call_a", "name": "get_service_status", "input": {"service": "old"}}]
    messages = [
        *BASE_MESSAGES,
        _assistant_with_calls(
            [("call_a", "get_service_status", {"service": "edited"})],
            first_metadata={"anthropic_content_blocks": recorded},
        ),
        {"role": "tool", "tool_call_id": "call_a", "content": "ok"},
    ]

    with pytest.raises(ClaudeRequestError, match="does not match"):
        provider._build_claude_messages(messages)


@pytest.mark.parametrize("bad_arguments", ["{not json", "[1, 2, 3]"])
def test_recorded_content_with_malformed_history_arguments_is_rejected(bad_arguments: str) -> None:
    recorded = [{"type": "tool_use", "id": "call_a", "name": "get_service_status", "input": {}}]
    assistant = _assistant_with_calls(
        [("call_a", "get_service_status", {})],
        first_metadata={"anthropic_content_blocks": recorded},
    )
    assistant["tool_calls"][0]["function"]["arguments"] = bad_arguments

    with pytest.raises(ClaudeRequestError, match="arguments"):
        provider._build_claude_messages([*BASE_MESSAGES, assistant])


def test_assistant_text_content_is_kept_next_to_tool_use_when_history_has_it() -> None:
    messages = [
        *BASE_MESSAGES,
        _assistant_with_calls([("call_a", "get_service_status", {"service": "x"})], content="Looking now."),
        {"role": "tool", "tool_call_id": "call_a", "content": "ok"},
    ]

    _, out = provider._build_claude_messages(messages)

    assert out[1]["content"][0] == {"type": "text", "text": "Looking now."}
    assert out[1]["content"][1]["type"] == "tool_use"


def test_tool_result_without_matching_call_is_rejected() -> None:
    messages = [*BASE_MESSAGES, {"role": "tool", "tool_call_id": "call_missing", "content": "orphan"}]

    with pytest.raises(ClaudeRequestError, match="no matching tool call"):
        provider._build_claude_messages(messages)


def test_tool_call_without_result_is_rejected() -> None:
    messages = [
        *BASE_MESSAGES,
        _assistant_with_calls([("call_a", "get_service_status", {"service": "x"})]),
        {"role": "user", "content": "carry on"},
    ]

    with pytest.raises(ClaudeRequestError, match="no results"):
        provider._build_claude_messages(messages)


def test_trailing_tool_call_without_result_is_rejected() -> None:
    messages = [*BASE_MESSAGES, _assistant_with_calls([("call_a", "get_service_status", {"service": "x"})])]

    with pytest.raises(ClaudeRequestError, match="no results"):
        provider._build_claude_messages(messages)


@pytest.mark.parametrize("bad_arguments", ["{not json", "[1, 2, 3]", "null"])
def test_malformed_arguments_in_history_are_rejected(bad_arguments: str) -> None:
    assistant = _assistant_with_calls([("call_a", "get_service_status", {})])
    assistant["tool_calls"][0]["function"]["arguments"] = bad_arguments

    with pytest.raises(ClaudeRequestError, match="arguments"):
        provider._build_claude_messages([*BASE_MESSAGES, assistant])


def test_empty_assistant_message_is_rejected() -> None:
    with pytest.raises(ClaudeRequestError, match="empty"):
        provider._build_claude_messages([*BASE_MESSAGES, {"role": "assistant", "content": "   "}])


def test_tool_schemas_are_translated_to_input_schema() -> None:
    tools = provider._build_claude_tools(SCHEMAS)

    assert tools[0] == {
        "name": "get_service_status",
        "description": "Current status of a service",
        "input_schema": SCHEMAS[0]["parameters"],
    }
    assert [t["name"] for t in tools] == ["get_service_status", "search_runbooks"]


# ---------------------------------------------------------------------------
# Dispatch, configuration and model override
# ---------------------------------------------------------------------------


def test_call_llm_dispatches_to_claude(
    fake_claude: type[FakeClaudeClient], claude_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.reset([_message([_text(GOOD_HYPOTHESIS)])])

    response = call_llm(BASE_MESSAGES, SCHEMAS)

    assert response.provider == "anthropic"
    assert response.content == GOOD_HYPOTHESIS
    assert len(fake_claude.all_create_calls()) == 1


def test_call_llm_still_rejects_unknown_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(provider, "get_settings", lambda: _settings(llm_provider="nonsense"))

    with pytest.raises(ValueError, match="anthropic"):
        call_llm(BASE_MESSAGES, SCHEMAS)


def test_configured_model_is_used_by_default_and_override_wins(
    fake_claude: type[FakeClaudeClient], claude_settings: Settings
) -> None:
    fake_claude.reset([_message([_text("a")]), _message([_text("b")])])

    call_claude(BASE_MESSAGES, SCHEMAS)
    call_claude(BASE_MESSAGES, SCHEMAS, model="claude-override-model")

    models = [c["model"] for c in fake_claude.all_create_calls()]
    assert models == ["claude-configured-model", "claude-override-model"]


def test_client_has_retries_off_and_an_explicit_timeout_and_output_limit(
    fake_claude: type[FakeClaudeClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(anthropic_max_output_tokens=4321, anthropic_timeout_seconds=33.0)
    monkeypatch.setattr(provider, "get_settings", lambda: settings)
    fake_claude.reset([_message([_text("done")])])

    call_claude(BASE_MESSAGES, SCHEMAS)

    instance = fake_claude.instances[0]
    assert instance.init_kwargs["max_retries"] == 0
    assert instance.init_kwargs["timeout"] == 33.0
    assert instance.init_kwargs["api_key"] == "test-key-not-real"
    assert instance.create_calls[0]["max_tokens"] == 4321


def test_request_carries_system_tools_and_no_sampling_params(
    fake_claude: type[FakeClaudeClient], claude_settings: Settings
) -> None:
    fake_claude.reset([_message([_text("done")])])

    call_claude(BASE_MESSAGES, SCHEMAS)

    sent = fake_claude.all_create_calls()[0]
    assert sent["system"] == "You are an incident investigator."
    assert [t["name"] for t in sent["tools"]] == ["get_service_status", "search_runbooks"]
    for name in ("temperature", "top_p", "top_k", "thinking", "output_config"):
        assert name not in sent


def test_effort_is_only_sent_when_configured(
    fake_claude: type[FakeClaudeClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(provider, "get_settings", lambda: _settings(anthropic_effort="low"))
    fake_claude.reset([_message([_text("done")])])

    call_claude(BASE_MESSAGES, SCHEMAS)

    assert fake_claude.all_create_calls()[0]["output_config"] == {"effort": "low"}


def test_no_tools_means_no_tools_param(fake_claude: type[FakeClaudeClient], claude_settings: Settings) -> None:
    fake_claude.reset([_message([_text("done")])])

    call_claude(BASE_MESSAGES, [])

    assert "tools" not in fake_claude.all_create_calls()[0]


def test_api_errors_propagate_and_are_not_retried(
    fake_claude: type[FakeClaudeClient], claude_settings: Settings
) -> None:
    fake_claude.reset([RuntimeError("synthetic upstream failure"), _message([_text("never used")])])

    with pytest.raises(RuntimeError, match="synthetic upstream failure"):
        call_claude(BASE_MESSAGES, SCHEMAS)

    assert len(fake_claude.all_create_calls()) == 1


def test_bad_history_fails_before_any_request_is_made(
    fake_claude: type[FakeClaudeClient], claude_settings: Settings
) -> None:
    fake_claude.reset([_message([_text("never used")])])

    with pytest.raises(ClaudeRequestError):
        call_claude([*BASE_MESSAGES, {"role": "tool", "tool_call_id": "nope", "content": "x"}], SCHEMAS)

    assert fake_claude.all_create_calls() == []


# ---------------------------------------------------------------------------
# Response normalisation and error handling
# ---------------------------------------------------------------------------


def test_final_text_response_is_normalised() -> None:
    result = provider._normalise_claude_response(_message([_text(GOOD_HYPOTHESIS)]))

    assert result.content == GOOD_HYPOTHESIS
    assert result.tool_calls == []
    assert result.finish_reason == "end_turn"
    assert result.error_kind is None
    assert result.model == "claude-test-model"
    assert result.provider == "anthropic"


def test_multiple_tool_calls_are_returned_in_order() -> None:
    result = provider._normalise_claude_response(
        _message(
            [
                _tool_use("get_service_status", {"service": "x"}, "toolu_1"),
                _tool_use("search_runbooks", {"query": "q"}, "toolu_2"),
            ],
            stop_reason="tool_use",
        )
    )

    assert [(c.id, c.name, c.arguments) for c in result.tool_calls] == [
        ("toolu_1", "get_service_status", {"service": "x"}),
        ("toolu_2", "search_runbooks", {"query": "q"}),
    ]
    assert result.error_kind is None


def test_tool_use_response_keeps_ordered_blocks_but_no_answer_text() -> None:
    result = provider._normalise_claude_response(
        _message(
            [
                ThinkingBlock(type="thinking", thinking="", signature="synthetic-signature"),
                _text("Let me check."),
                _tool_use("get_service_status", {"service": "x"}, "toolu_1"),
                _tool_use("search_runbooks", {"query": "q"}, "toolu_2"),
            ],
            stop_reason="tool_use",
        )
    )

    recorded = result.tool_calls[0].provider_metadata["anthropic_content_blocks"]
    assert [b["type"] for b in recorded] == ["thinking", "text", "tool_use", "tool_use"]
    assert recorded[0] == {"type": "thinking", "thinking": "", "signature": "synthetic-signature"}
    assert recorded[1] == {"type": "text", "text": "Let me check."}
    assert result.tool_calls[1].provider_metadata is None
    # Narration alongside tool calls is not an answer.
    assert result.content is None


def test_refusal_is_an_error_not_a_hypothesis() -> None:
    details = SimpleNamespace(category="cyber", explanation="synthetic explanation")
    msg = SimpleNamespace(
        stop_reason="refusal",
        stop_details=details,
        model="claude-test-model",
        usage=_usage(),
        content=[_text("I can't help with that, but here is some text anyway.")],
    )

    result = provider._normalise_claude_response(msg)

    assert result.error_kind == "refusal"
    assert "cyber" in result.error and "synthetic explanation" in result.error
    assert result.content is None
    assert result.tool_calls == []
    assert result.prompt_tokens == 100


def test_truncation_is_an_error_even_when_text_was_produced() -> None:
    result = provider._normalise_claude_response(
        _message([_text("HYPOTHESIS:\nhalf a thought")], stop_reason="max_tokens")
    )

    assert result.error_kind == "truncated"
    assert result.content is None


def test_truncated_tool_call_is_not_returned_for_execution() -> None:
    result = provider._normalise_claude_response(
        _message([_tool_use("get_service_status", {"service": "x"})], stop_reason="max_tokens")
    )

    assert result.error_kind == "truncated"
    assert result.tool_calls == []


def test_context_window_exceeded_is_truncation() -> None:
    result = provider._normalise_claude_response(
        _message([_text("partial")], stop_reason="model_context_window_exceeded")
    )

    assert result.error_kind == "truncated"


@pytest.mark.parametrize("content", [[], [_text("")], [_text("   ")]])
def test_empty_response_is_an_error(content: list[Any]) -> None:
    result = provider._normalise_claude_response(_message(content))

    assert result.error_kind == "empty_response"


def test_thinking_only_response_is_empty() -> None:
    result = provider._normalise_claude_response(_message([ThinkingBlock(type="thinking", thinking="", signature="s")]))

    assert result.error_kind == "empty_response"


def test_pause_turn_is_unsupported() -> None:
    result = provider._normalise_claude_response(_message([_text("paused")], stop_reason="pause_turn"))

    assert result.error_kind == "unsupported_stop_reason"
    assert "pause_turn" in result.error


def test_tool_use_stop_with_no_tool_call_is_malformed() -> None:
    result = provider._normalise_claude_response(_message([_text("I will call a tool")], stop_reason="tool_use"))

    assert result.error_kind == "malformed_tool_arguments"


def test_non_object_tool_arguments_are_malformed() -> None:
    bad_block = SimpleNamespace(type="tool_use", id="toolu_1", name="get_service_status", input="not an object")
    msg = SimpleNamespace(
        stop_reason="tool_use", stop_details=None, model="claude-test-model", usage=_usage(), content=[bad_block]
    )

    result = provider._normalise_claude_response(msg)

    assert result.error_kind == "malformed_tool_arguments"
    assert result.tool_calls == []


def test_tool_call_without_a_name_is_malformed() -> None:
    bad_block = SimpleNamespace(type="tool_use", id="toolu_1", name="", input={})
    msg = SimpleNamespace(
        stop_reason="tool_use", stop_details=None, model="claude-test-model", usage=_usage(), content=[bad_block]
    )

    result = provider._normalise_claude_response(msg)

    assert result.error_kind == "malformed_tool_arguments"


# ---------------------------------------------------------------------------
# Usage
# ---------------------------------------------------------------------------


def test_usage_sums_cache_categories_into_prompt_tokens_and_keeps_the_split() -> None:
    usage = _usage(input_tokens=50, output_tokens=7, cache_creation_input_tokens=200, cache_read_input_tokens=1000)

    result = provider._normalise_claude_response(_message([_text("done")], usage=usage))

    assert result.prompt_tokens == 1250
    assert result.completion_tokens == 7
    assert result.usage_known is True
    assert result.usage_raw["input_tokens"] == 50
    assert result.usage_raw["cache_creation_input_tokens"] == 200
    assert result.usage_raw["cache_read_input_tokens"] == 1000


def test_unreported_cache_categories_stay_none_and_make_the_input_total_a_lower_bound() -> None:
    result = provider._normalise_claude_response(_message([_text("done")]))

    assert result.usage_raw["cache_read_input_tokens"] is None
    assert result.usage_raw["cache_creation_input_tokens"] is None
    assert result.prompt_tokens == 100
    assert result.usage_known is True
    assert result.usage_lower_bound is True


def test_fully_reported_usage_is_exact() -> None:
    usage = _usage(cache_creation_input_tokens=0, cache_read_input_tokens=0)

    result = provider._normalise_claude_response(_message([_text("done")], usage=usage))

    assert result.usage_known is True
    assert result.usage_lower_bound is False


def test_unknown_usage_categories_are_preserved() -> None:
    usage = _usage()
    raw = usage.model_dump(mode="json")
    raw["some_new_category"] = 5
    assert provider._claude_usage(SimpleNamespace(model_dump=lambda mode: raw))[2]["some_new_category"] == 5


def test_missing_usage_is_flagged_unknown_not_zero() -> None:
    msg = SimpleNamespace(
        stop_reason="end_turn", stop_details=None, model="claude-test-model", usage=None, content=[_text("done")]
    )

    result = provider._normalise_claude_response(msg)

    assert result.usage_known is False
    assert result.usage_lower_bound is False
    assert result.usage_raw is None


def test_partial_usage_is_flagged_unknown() -> None:
    usage = SimpleNamespace(
        model_dump=lambda mode: {"input_tokens": 10, "output_tokens": None, "cache_read_input_tokens": 5}
    )
    msg = SimpleNamespace(
        stop_reason="end_turn", stop_details=None, model="claude-test-model", usage=usage, content=[_text("done")]
    )

    result = provider._normalise_claude_response(msg)

    assert result.usage_known is False
    assert result.prompt_tokens == 15
    assert result.usage_lower_bound is False


def test_error_responses_still_carry_usage() -> None:
    result = provider._normalise_claude_response(
        _message([_text("cut")], stop_reason="max_tokens", usage=_usage(cache_read_input_tokens=40))
    )

    assert result.error_kind == "truncated"
    assert result.prompt_tokens == 140
    assert result.usage_raw["cache_read_input_tokens"] == 40


def test_existing_providers_keep_their_defaults() -> None:
    response = ProviderResponse(content="hi")

    assert response.provider is None
    assert response.error_kind is None
    assert response.usage_known is True


# ---------------------------------------------------------------------------
# Adapter -> orchestrator
# ---------------------------------------------------------------------------


def _make_incident(db: Session) -> Incident:
    user = User(email=f"oncall+{uuid.uuid4()}@example.com", hashed_password="x", display_name="On Call")
    db.add(user)
    db.flush()
    incident = Incident(user_id=user.id, title="Synthetic outage", description="synthetic")
    db.add(incident)
    db.flush()
    return incident


def _audit(db: Session, incident: Incident, action: str) -> list[dict[str, Any]]:
    rows = db.query(AuditLog).filter(AuditLog.incident_id == incident.id, AuditLog.action == action).all()
    return [json.loads(r.detail_json) for r in rows]


def test_claude_tool_calls_route_through_orchestrator_and_side_effects_stay_proposed(
    db_session: Session, fake_claude: type[FakeClaudeClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    monkeypatch.setattr(provider, "get_settings", lambda: settings)
    monkeypatch.setattr("app.agent.orchestrator.get_settings", lambda: settings)
    seed_services(db_session)
    incident = _make_incident(db_session)

    fake_claude.reset(
        [
            _message(
                [
                    ThinkingBlock(type="thinking", thinking="", signature="synthetic-signature"),
                    _text("Checking status first."),
                    _tool_use("get_service_status", {"service": "checkout-service"}, "toolu_status"),
                ],
                stop_reason="tool_use",
                usage=_usage(input_tokens=10, output_tokens=5, cache_read_input_tokens=300),
            ),
            _message(
                [
                    _tool_use(
                        "rollback_deploy",
                        {"service": "checkout-service", "target_sha": "a1b2c3", "reason": "deploy caused the spike"},
                        "toolu_rollback",
                    )
                ],
                stop_reason="tool_use",
            ),
            _message([_text(GOOD_HYPOTHESIS)]),
        ]
    )
    monkeypatch.setattr("app.agent.orchestrator.call_llm", provider.call_llm)

    events = list(run_investigation(db_session, incident))

    assert not [e for e in events if isinstance(e, ErrorEvent)]
    tool_events = [e for e in events if isinstance(e, ToolCallEvent)]
    assert [(e.tool_name, e.status) for e in tool_events] == [
        ("get_service_status", "executed"),
        ("rollback_deploy", "proposed"),
    ]
    hyp_events = [e for e in events if isinstance(e, HypothesisEvent)]
    assert len(hyp_events) == 1
    assert [a["tool_name"] for a in hyp_events[0].proposed_actions] == ["rollback_deploy"]

    rollback = db_session.query(ToolCall).filter(ToolCall.tool_name == "rollback_deploy").one()
    assert rollback.status == "proposed"
    assert rollback.executed_at is None

    # Second request replays the first turn: thinking and text kept, tool_result ids matching.
    second = fake_claude.all_create_calls()[1]["messages"]
    assistant_turn = second[1]
    assert [b["type"] for b in assistant_turn["content"]] == ["thinking", "text", "tool_use"]
    assert assistant_turn["content"][0]["signature"] == "synthetic-signature"
    result_turn = second[2]
    assert result_turn["role"] == "user"
    assert result_turn["content"][0]["type"] == "tool_result"
    assert result_turn["content"][0]["tool_use_id"] == "toolu_status"

    # Audit records the model that answered and the full usage split.
    calls = _audit(db_session, incident, "llm_call")
    assert len(calls) == 3
    assert calls[0]["provider"] == "anthropic"
    assert calls[0]["model"] == "claude-test-model"
    assert calls[0]["prompt_tokens"] == 310
    assert calls[0]["usage_raw"]["cache_read_input_tokens"] == 300
    assert calls[0]["usage_known"] is True
    # cache_creation_input_tokens wasn't reported on this call, so 310 is a floor.
    assert calls[0]["usage_lower_bound"] is True


@pytest.mark.parametrize(
    ("message", "kind"),
    [
        (_message([_text("HYPOTHESIS:\nhalf")], stop_reason="max_tokens"), "truncated"),
        (_message([]), "empty_response"),
    ],
)
def test_unusable_claude_response_stops_the_investigation_with_an_error(
    db_session: Session,
    fake_claude: type[FakeClaudeClient],
    monkeypatch: pytest.MonkeyPatch,
    message: Message,
    kind: str,
) -> None:
    settings = _settings()
    monkeypatch.setattr(provider, "get_settings", lambda: settings)
    monkeypatch.setattr("app.agent.orchestrator.get_settings", lambda: settings)
    seed_services(db_session)
    incident = _make_incident(db_session)
    fake_claude.reset([message])
    monkeypatch.setattr("app.agent.orchestrator.call_llm", provider.call_llm)

    events = list(run_investigation(db_session, incident))

    assert [type(e) for e in events] == [ErrorEvent]
    assert db_session.query(Hypothesis).filter(Hypothesis.incident_id == incident.id).count() == 0
    errors = _audit(db_session, incident, "llm_error")
    assert errors[0]["kind"] == kind
    # The wasted call's usage is still on the books.
    assert _audit(db_session, incident, "llm_call")[0]["prompt_tokens"] == 100
    db_session.refresh(incident)
    assert incident.status == "investigating"


def test_refusal_stops_the_investigation_with_an_error(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_services(db_session)
    incident = _make_incident(db_session)
    refusal = ProviderResponse(
        content=None,
        finish_reason="refusal",
        provider="anthropic",
        model="claude-test-model",
        error_kind="refusal",
        error="Claude declined the request (category: cyber)",
    )
    monkeypatch.setattr("app.agent.orchestrator.call_llm", lambda messages, schemas, **kw: refusal)

    events = list(run_investigation(db_session, incident))

    assert len(events) == 1 and isinstance(events[0], ErrorEvent)
    assert "declined" in events[0].message
    assert db_session.query(Hypothesis).filter(Hypothesis.incident_id == incident.id).count() == 0


def test_unknown_usage_is_audited_as_null_not_zero(
    db_session: Session, fake_claude: type[FakeClaudeClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    monkeypatch.setattr(provider, "get_settings", lambda: settings)
    monkeypatch.setattr("app.agent.orchestrator.get_settings", lambda: settings)
    seed_services(db_session)
    incident = _make_incident(db_session)
    no_usage = SimpleNamespace(
        stop_reason="end_turn",
        stop_details=None,
        model="claude-test-model",
        usage=None,
        content=[_text(GOOD_HYPOTHESIS)],
    )
    fake_claude.reset([no_usage])
    monkeypatch.setattr("app.agent.orchestrator.call_llm", provider.call_llm)

    list(run_investigation(db_session, incident))

    call = _audit(db_session, incident, "llm_call")[0]
    assert call["usage_known"] is False
    assert call["prompt_tokens"] is None
    assert call["completion_tokens"] is None
    assert call["usage_raw"] is None


def test_narration_with_tool_calls_is_never_stored_as_the_hypothesis_when_iterations_run_out(
    db_session: Session, fake_claude: type[FakeClaudeClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings()
    monkeypatch.setattr(provider, "get_settings", lambda: settings)
    monkeypatch.setattr("app.agent.orchestrator.get_settings", lambda: settings)
    monkeypatch.setattr("app.agent.orchestrator.MAX_TOOL_ITERATIONS", 1)
    seed_services(db_session)
    incident = _make_incident(db_session)
    fake_claude.reset(
        [
            _message(
                [
                    _text("HYPOTHESIS:\nIt is probably the deploy.\n\nCONFIDENCE: high\nREASONING: Looks like it."),
                    _tool_use("get_service_status", {"service": "checkout-service"}, "toolu_status"),
                ],
                stop_reason="tool_use",
            )
        ]
    )
    monkeypatch.setattr("app.agent.orchestrator.call_llm", provider.call_llm)

    events = list(run_investigation(db_session, incident))

    assert not [e for e in events if isinstance(e, HypothesisEvent)]
    assert db_session.query(Hypothesis).filter(Hypothesis.incident_id == incident.id).count() == 0
    assert any(isinstance(e, ErrorEvent) for e in events)
