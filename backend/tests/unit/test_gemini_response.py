"""Gemini usage accounting and response safety; these tests use only SDK response objects."""

from types import SimpleNamespace
from typing import Any

import pytest
from app.agent.provider import _gemini_usage, _normalise_gemini_response
from google.genai import types


def usage(**kwargs: Any) -> Any:
    return types.GenerateContentResponseUsageMetadata(**kwargs)


@pytest.mark.parametrize(
    ("data", "output", "known", "lower"),
    [
        ({"prompt_token_count": 10, "candidates_token_count": 4, "thoughts_token_count": 3}, 7, True, False),
        ({"prompt_token_count": 10, "candidates_token_count": 4, "thoughts_token_count": 0}, 4, True, False),
        # SDK total is prompt + candidates + tool-use prompt + thoughts. Equality proves thoughts are zero.
        ({"prompt_token_count": 10, "candidates_token_count": 4, "total_token_count": 14}, 4, True, False),
        # Missing thoughts with an unexplained total can hide output tokens, so candidates are only a lower bound.
        (
            {
                "prompt_token_count": 10,
                "candidates_token_count": 4,
                "tool_use_prompt_token_count": 2,
                "total_token_count": 20,
            },
            4,
            False,
            True,
        ),
        ({"prompt_token_count": 10, "candidates_token_count": 4}, 4, False, True),
        ({"prompt_token_count": 10}, 0, False, False),
    ],
)
def test_gemini_usage_keeps_output_split_and_never_understates_an_exact_total(
    data: dict[str, int], output: int, known: bool, lower: bool
) -> None:
    prompt, completion, raw, is_known, is_lower = _gemini_usage(usage(**data))
    assert prompt == data.get("prompt_token_count", 0)
    assert completion == output
    assert raw == usage(**data).model_dump(mode="json", exclude_none=True)
    assert (is_known, is_lower) == (known, lower)


def response(finish: str, *, text: str | None = "partial answer", parts: list[Any] | None = None) -> Any:
    if parts is None:
        parts = [types.Part.from_text(text=text)] if text else []
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=parts),
                finish_reason=finish,
            )
        ],
        usage_metadata=usage(prompt_token_count=5, candidates_token_count=2, thoughts_token_count=1),
    )


@pytest.mark.parametrize(
    ("finish", "kind"),
    [
        ("MAX_TOKENS", "truncated"),
        ("SAFETY", "refusal"),
        ("RECITATION", "refusal"),
        ("BLOCKLIST", "refusal"),
        ("MALFORMED_FUNCTION_CALL", "malformed_tool_arguments"),
        ("UNEXPECTED_TOOL_CALL", "malformed_tool_arguments"),
        ("TOO_MANY_TOOL_CALLS", "malformed_tool_arguments"),
        ("OTHER", "unsupported_stop_reason"),
        ("FINISH_REASON_UNSPECIFIED", "unsupported_stop_reason"),
    ],
)
def test_cutoff_and_safety_stops_are_errors_even_with_partial_text(finish: str, kind: str) -> None:
    result = _normalise_gemini_response(response(finish), "gemini-test")
    assert result.error_kind == kind and result.content is None
    assert result.prompt_tokens == 5 and result.completion_tokens == 3


def test_blocked_prompt_without_candidates_is_a_refusal() -> None:
    blocked = types.GenerateContentResponse(
        candidates=None,
        prompt_feedback=types.GenerateContentResponsePromptFeedback(block_reason="SAFETY"),
        usage_metadata=None,
    )
    result = _normalise_gemini_response(blocked, "gemini-test")
    assert result.error_kind == "refusal" and result.content is None
    assert result.usage_known is False


def test_empty_output_is_an_error_and_a_thought_summary_does_not_fill_it() -> None:
    assert _normalise_gemini_response(response("STOP", text=None), "m").error_kind == "empty_response"
    thought = types.Part(text="thinking it over", thought=True)
    assert _normalise_gemini_response(response("STOP", parts=[thought]), "m").error_kind == "empty_response"
    answer = [thought, types.Part.from_text(text="the answer")]
    assert _normalise_gemini_response(response("STOP", parts=answer), "m").content == "the answer"


@pytest.mark.parametrize("args", [None, "bad", []])
def test_malformed_function_arguments_are_errors(args: Any) -> None:
    # The SDK types refuse these values, so the response is built from plain objects.
    part = SimpleNamespace(function_call=SimpleNamespace(name="get_metrics", id=None, args=args), text=None)
    candidate = SimpleNamespace(finish_reason="STOP", content=SimpleNamespace(parts=[part]))
    result = _normalise_gemini_response(SimpleNamespace(candidates=[candidate]), "m")
    assert result.error_kind == "malformed_tool_arguments" and result.tool_calls == []


def test_a_function_call_is_kept_as_a_tool_turn_with_or_without_an_id() -> None:
    def part(**extra: str) -> Any:
        call = types.FunctionCall(name="get_metrics", args={"service": "checkout-service"}, **extra)
        return types.Part(function_call=call)

    result = _normalise_gemini_response(response("STOP", parts=[part(), part(), part(id="given")]), "m")

    assert result.error_kind is None and result.content is None
    ids = [c.id for c in result.tool_calls]
    assert ids[2] == "given" and all(ids) and len(set(ids)) == 3
