"""LLM provider abstraction layer.

The orchestrator talks only to this module, never directly to the openai
client.  Swapping providers means writing a new ProviderResponse-returning
function and pointing get_provider() at it, no agent logic changes.

Supported providers (LLM_PROVIDER env var):
  openai  uses the OpenAI chat-completions API with native tool-calling
  gemini  uses the Gemini API (google-genai) with native tool-calling
  anthropic  uses the Claude Messages API with native tool-calling
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from app.agent import pacing
from app.config import get_settings

logger = logging.getLogger(__name__)


class PreflightError(Exception):
    """Something failed before any request was sent to the model.

    Nothing was billed and nothing reached the provider, so the benchmark does not count it as a model
    call. Anything that fails once a request may have left (a timeout, an API error, an unusable answer)
    is not a preflight error and is counted.
    """


class QuotaExhausted(PreflightError):
    """The pacing ledger has no room left, so the request was not sent."""


class QuotaRejected(Exception):
    """Gemini answered 429. The request was sent and counts, and it is never retried. It says nothing about
    the agent, so it is recorded as a quota failure."""

    def __init__(self, message: str, quota: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.quota = quota or {"violations": [], "retry_delay": None}


# One format per field, so nothing but a quota name, a number, a model or a delay can be recorded.
_QUOTA_FORMATS = {
    "quota_id": re.compile(r"(?=[A-Za-z]*Per)[A-Z][A-Za-z]{0,150}(-[A-Za-z]{1,20}){0,2}"),
    "quota_metric": re.compile(r"generativelanguage\.googleapis\.com/[a-z_]{1,100}"),
    "quota_value": re.compile(r"[0-9]{1,15}"),
    "model": re.compile(r"gemini-[a-z0-9.-]{1,60}"),
    "retry_delay": re.compile(r"[0-9]{1,9}(\.[0-9]{1,9})?s"),
}
_QUOTA_FAILURE = "type.googleapis.com/google.rpc.QuotaFailure"
_RETRY_INFO = "type.googleapis.com/google.rpc.RetryInfo"


def _quota_details(body: Any) -> dict[str, Any]:
    """Which limit a 429 named, picked field by field so the error message and the rest of the body are
    never kept. Empty when Google said nothing in the expected shape."""

    def clean(field: str, value: Any) -> str | None:
        return value if isinstance(value, str) and _QUOTA_FORMATS[field].fullmatch(value) else None

    def dicts(value: Any) -> list[dict[str, Any]]:
        return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []

    error = body.get("error") if isinstance(body, dict) else None
    violations: list[dict[str, str | None]] = []
    retry_delay = None
    for detail in dicts(error.get("details") if isinstance(error, dict) else None):
        if detail.get("@type") == _RETRY_INFO:
            retry_delay = clean("retry_delay", detail.get("retryDelay")) or retry_delay
        if detail.get("@type") != _QUOTA_FAILURE:
            continue
        for v in dicts(detail.get("violations")):
            dimensions = v.get("quotaDimensions")
            violations.append(
                {
                    "quota_id": clean("quota_id", v.get("quotaId")),
                    "quota_metric": clean("quota_metric", v.get("quotaMetric")),
                    "quota_value": clean("quota_value", v.get("quotaValue")),
                    "model": clean("model", dimensions.get("model")) if isinstance(dimensions, dict) else None,
                }
            )
    return {"violations": violations, "retry_delay": retry_delay}


# Time the adapter itself spent waiting for room, so it can be kept out of the call's latency.
_pacing_wait: ContextVar[float] = ContextVar("pacing_wait", default=0.0)


def pacing_wait() -> float:
    return _pacing_wait.get()


# What the client that is about to send a request was actually set to do, read from the client object itself.
# Recorded per call so a run can show whether the SDK could have repeated a request on its own. The Claude and
# Gemini adapters report it; a call with nothing here has unknown retry behaviour.
_client_evidence: ContextVar[dict[str, Any] | None] = ContextVar("client_evidence", default=None)


def reset_client_evidence() -> None:
    _client_evidence.set(None)
    _pacing_wait.set(0.0)


def client_evidence() -> dict[str, Any] | None:
    return _client_evidence.get()


@dataclass
class ToolCallRequest:
    """A single tool-call the model wants to make.

    provider_metadata is an opaque bag a provider can stash extra data in
    that it'll need back if this call gets replayed into a later request
    (e.g. Gemini's thought_signature). Providers that don't need this
    leave it None; the orchestrator never looks inside it, just carries it
    along in the message history.
    """

    id: str
    name: str
    arguments: dict[str, Any]
    provider_metadata: dict[str, Any] | None = None


@dataclass
class ProviderResponse:
    """Normalised response from any LLM provider.

    Either content is set (the model is done) or tool_calls is non-empty
    (the model wants to call tools before finishing).
    """

    content: str | None
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    finish_reason: str = "stop"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    # The fields below are only filled in by providers that report them (the
    # Claude and Gemini adapters). usage_known is set by all three.
    #
    # provider/model: what actually answered, so the audit log records the
    # real model rather than whatever the settings say.
    provider: str | None = None
    model: str | None = None
    # usage_raw: the provider's usage object as reported, every category
    # kept (cache reads, cache writes, anything new), because the benchmark
    # prices them separately. usage_known is False when the provider sent no
    # usage at all, so a missing count is never mistaken for zero.
    usage_raw: dict[str, Any] | None = None
    usage_known: bool = True
    # True when usage was reported but an input category (a cache count) was
    # missing, so prompt_tokens is a floor rather than an exact total.
    usage_lower_bound: bool = False
    # error_kind/error: set when the response is not a usable answer
    # (refusal, truncation, empty, malformed tool arguments, unsupported
    # stop reason). The orchestrator stops on these instead of treating the
    # text as a final hypothesis.
    error_kind: str | None = None
    error: str | None = None


# ---------------------------------------------------------------------------
# OpenAI implementation
# ---------------------------------------------------------------------------


def _build_openai_tools(tool_schemas: list[dict]) -> list[dict]:
    """Convert our internal tool-schema list to the OpenAI function-calling format."""
    return [
        {
            "type": "function",
            "function": {
                "name": schema["name"],
                "description": schema["description"],
                "parameters": schema["parameters"],
            },
        }
        for schema in tool_schemas
    ]


def call_openai(
    messages: list[dict],
    tool_schemas: list[dict],
    *,
    model: str | None = None,
) -> ProviderResponse:
    """Call OpenAI chat-completions with tool-calling enabled."""
    from openai import OpenAI  # lazy import so missing key never breaks startup

    settings = get_settings()
    # No hidden SDK retries: the benchmark counts every model call, and a silent retry would be an uncounted one.
    client = OpenAI(api_key=settings.openai_api_key, max_retries=0)
    model = model or settings.llm_model

    kwargs: dict[str, Any] = {
        "model": model,
        "messages": messages,
    }
    if tool_schemas:
        kwargs["tools"] = _build_openai_tools(tool_schemas)
        kwargs["tool_choice"] = "auto"

    logger.debug("LLM request | model=%s messages=%d tools=%d", model, len(messages), len(tool_schemas))
    resp = client.chat.completions.create(**kwargs)

    choice = resp.choices[0]
    msg = choice.message

    tool_calls: list[ToolCallRequest] = []
    if msg.tool_calls:
        for tc in msg.tool_calls:
            try:
                args = json.loads(tc.function.arguments)
            except json.JSONDecodeError:
                args = {}
            tool_calls.append(ToolCallRequest(id=tc.id, name=tc.function.name, arguments=args))

    usage = resp.usage
    return ProviderResponse(
        content=msg.content,
        tool_calls=tool_calls,
        finish_reason=choice.finish_reason or "stop",
        prompt_tokens=usage.prompt_tokens if usage else 0,
        completion_tokens=usage.completion_tokens if usage else 0,
        usage_known=usage is not None
        and isinstance(usage.prompt_tokens, int)
        and isinstance(usage.completion_tokens, int),
    )


# ---------------------------------------------------------------------------
# Gemini implementation
# ---------------------------------------------------------------------------
#
# Unlike OpenAI's flat message list, Gemini wants a `contents` list of
# Content(role, parts) plus a separate system_instruction. call_gemini gets
# the *entire* conversation so far as our own OpenAI-shape `messages` on
# every call (the orchestrator doesn't keep a Gemini-native history around),
# so _build_gemini_contents rebuilds the Gemini shape from scratch each time.


def _build_gemini_contents(messages: list[dict]) -> tuple[str | None, list[Any]]:
    from google.genai import types

    system_instruction: str | None = None
    contents: list[Any] = []
    # Gemini's function_response part needs the function's *name*, but our
    # "tool" messages only carry a tool_call_id. Track the mapping from the
    # preceding assistant turn so we can look the name back up.
    tool_call_id_to_name: dict[str, str] = {}

    for msg in messages:
        role = msg["role"]

        if role == "system":
            system_instruction = msg["content"]
        elif role == "user":
            contents.append(types.Content(role="user", parts=[types.Part.from_text(text=msg["content"])]))
        elif role == "assistant":
            if msg.get("tool_calls"):
                parts = []
                for tc in msg["tool_calls"]:
                    name = tc["function"]["name"]
                    args = json.loads(tc["function"]["arguments"])
                    tool_call_id_to_name[tc["id"]] = name
                    signature = (tc.get("provider_metadata") or {}).get("thought_signature")
                    if signature is not None:
                        # Gemini 2.5+/3.x "thinking" models require this
                        # exact opaque blob to be replayed back on a later
                        # turn (confirmed live: it 400s without it), which
                        # from_function_call doesn't have a slot for.
                        parts.append(
                            types.Part(
                                function_call=types.FunctionCall(name=name, args=args), thought_signature=signature
                            )
                        )
                    else:
                        parts.append(types.Part.from_function_call(name=name, args=args))
                contents.append(types.Content(role="model", parts=parts))
            else:
                contents.append(
                    types.Content(role="model", parts=[types.Part.from_text(text=msg.get("content") or "")])
                )
        elif role == "tool":
            # The Gemini API rejects role="tool" outright ("not supported,
            # use SYSTEM/USER/ASSISTANT/.../MODEL"), despite some SDK docs
            # showing it. Confirmed live: function responses go back as
            # role="user", same as a normal user turn.
            name = tool_call_id_to_name.get(msg["tool_call_id"], "unknown_tool")
            contents.append(
                types.Content(
                    role="user",
                    parts=[types.Part.from_function_response(name=name, response={"result": msg["content"]})],
                )
            )

    return system_instruction, contents


# The generation settings the benchmark asks Gemini for, used both to build the request and to record the run,
# so the two cannot drift. None means the setting is not sent and the API's own default applies.
GEMINI_GENERATION: dict[str, Any] = {
    "temperature": None,
    "top_p": None,
    "top_k": None,
    "max_output_tokens": None,
    "thinking_config": None,
}


def _gemini_usage(usage: Any) -> tuple[int, int, dict[str, Any] | None, bool, bool]:
    """(prompt_tokens, output_tokens, raw split, known, lower_bound) from Gemini usage metadata.

    Gemini's candidates and thoughts counts are disjoint output components; total_token_count also includes
    tool_use_prompt_token_count. The output total is exact when candidates and thoughts are both present, or
    when thoughts are absent and the SDK reports total_token_count equal to prompt + candidates. Otherwise the
    candidate count is only a lower bound, never an exact-looking output total.
    """
    if usage is None:
        return 0, 0, None, False, False
    prompt = usage.prompt_token_count
    candidates = usage.candidates_token_count
    thoughts = usage.thoughts_token_count
    total = usage.total_token_count
    raw = usage.model_dump(mode="json", exclude_none=True) if hasattr(usage, "model_dump") else None
    prompt_known = type(prompt) is int
    candidates_known = type(candidates) is int
    thoughts_known = type(thoughts) is int
    # With no thoughts field, an equal reported total proves there were no unreported output categories.
    no_thoughts_proven = (
        thoughts is None and prompt_known and candidates_known and type(total) is int and total == prompt + candidates
    )
    known = prompt_known and candidates_known and (thoughts_known or no_thoughts_proven)
    lower_bound = prompt_known and candidates_known and not known
    output = candidates + thoughts if known and thoughts_known else (candidates if candidates_known else 0)
    return prompt if prompt_known else 0, output, raw, known, lower_bound


def _normalise_gemini_response(response: Any, model: str) -> ProviderResponse:
    """Turn a Gemini response into a usable answer/tool turn or an explicit provider error."""
    candidates = getattr(response, "candidates", None) or []
    candidate = candidates[0] if candidates else None
    finish = getattr(candidate, "finish_reason", None) if candidate else None
    finish_name = getattr(finish, "name", str(finish) if finish is not None else "")
    prompt_feedback = getattr(response, "prompt_feedback", None)
    block_reason = getattr(prompt_feedback, "block_reason", None) if prompt_feedback else None
    block_name = getattr(block_reason, "name", str(block_reason) if block_reason is not None else "")
    usage = getattr(response, "usage_metadata", None)
    prompt, output, raw, known, lower_bound = _gemini_usage(usage)
    actual_model = getattr(response, "model_version", None) or model

    def fail(kind: str, message: str) -> ProviderResponse:
        return ProviderResponse(
            content=None,
            finish_reason=finish_name or "error",
            prompt_tokens=prompt,
            completion_tokens=output,
            provider="gemini",
            model=actual_model,
            usage_raw=raw,
            usage_known=known,
            usage_lower_bound=lower_bound,
            error_kind=kind,
            error=message,
        )

    if block_name and block_name != "BLOCKED_REASON_UNSPECIFIED":
        return fail("refusal", f"Gemini blocked the prompt: {block_name}")
    if finish_name == "MAX_TOKENS":
        return fail("truncated", "Gemini's response was cut off at the output token limit")
    if finish_name in {
        "SAFETY",
        "IMAGE_SAFETY",
        "RECITATION",
        "SPII",
        "PROHIBITED_CONTENT",
        "BLOCKLIST",
        "MODEL_ARMOR",
    }:
        return fail("refusal", f"Gemini stopped the response: {finish_name}")
    if finish_name in {"MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL", "TOO_MANY_TOOL_CALLS"}:
        return fail("malformed_tool_arguments", f"Gemini could not produce a valid tool call: {finish_name}")
    # Only a normal stop is usable. A missing or unspecified reason does not show the answer is complete.
    if finish_name != "STOP":
        return fail("unsupported_stop_reason", f"Unsupported Gemini finish reason: {finish_name!r}")

    parts = candidate.content.parts if candidate and candidate.content and candidate.content.parts else []
    tool_calls: list[ToolCallRequest] = []
    text_chunks: list[str] = []
    for part in parts:
        function_call = getattr(part, "function_call", None)
        if function_call is not None:
            name = getattr(function_call, "name", None)
            call_id = getattr(function_call, "id", None)
            args = getattr(function_call, "args", None)
            # Every tool has a required argument, so a call without an arguments object is malformed. The id is
            # optional in Gemini's API and one is made up below when it is left out.
            if not isinstance(name, str) or not name or not isinstance(args, dict):
                return fail("malformed_tool_arguments", "Gemini returned a malformed tool call")
            provider_metadata = {"thought_signature": part.thought_signature} if part.thought_signature else None
            tool_calls.append(
                ToolCallRequest(
                    id=call_id or str(uuid.uuid4()), name=name, arguments=args, provider_metadata=provider_metadata
                )
            )
        elif not getattr(part, "thought", False):  # a thought summary is never part of the answer
            text = getattr(part, "text", None)
            if isinstance(text, str) and text:
                text_chunks.append(text)
    # Text that comes with tool calls is intermediate narration and must never be promoted to a final answer.
    content = "\n".join(text_chunks) if text_chunks and not tool_calls else None
    if not tool_calls and not (content and content.strip()):
        return fail("empty_response", "Gemini returned no text and no tool calls")
    return ProviderResponse(
        content=content,
        tool_calls=tool_calls,
        finish_reason=finish_name,
        prompt_tokens=prompt,
        completion_tokens=output,
        provider="gemini",
        model=actual_model,
        usage_raw=raw,
        usage_known=known,
        usage_lower_bound=lower_bound,
    )


def _gemini_retry_limit(client: Any) -> int | None:
    """How many times this client would resend a request, read from the client that will actually send it.

    A number is given only when nothing under the SDK's retry policy can resend: redirects are not followed
    and every HTTP transport is the stock one with connection retries off. None means that cannot be told,
    including when the SDK's internals are not the shape we know, or the client sends through Vertex or
    google-auth, which can resend on its own to refresh credentials.
    """
    try:
        import httpx
        import tenacity

        api = client._api_client
        stop = api._retry.stop
        if api.vertexai or api._use_google_auth_sync() or type(stop) is not tenacity.stop_after_attempt:
            return None
        http = api._httpx_client
        if http.follow_redirects is not False:
            return None
        # Mounts are the per-address transports (proxies). A None entry falls back to the default one.
        for transport in (http._transport, *(t for t in http._mounts.values() if t is not None)):
            if type(transport) is not httpx.HTTPTransport or transport._pool._retries != 0:
                return None
        attempts = stop.max_attempt_number
        return attempts - 1 if type(attempts) is int and attempts >= 1 else None
    except Exception:
        return None


def call_gemini(
    messages: list[dict],
    tool_schemas: list[dict],
    *,
    model: str | None = None,
) -> ProviderResponse:
    """Call Gemini with tool-calling enabled."""
    settings = get_settings()
    # As with Claude: a failure up to the request itself sent nothing, so it is not a model call.
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(
            api_key=settings.gemini_api_key,
            # One attempt, and no following redirects, which would send the request a second time.
            http_options=types.HttpOptions(
                retry_options=types.HttpRetryOptions(attempts=1), client_args={"follow_redirects": False}
            ),
        )
        model = model or settings.gemini_model

        system_instruction, contents = _build_gemini_contents(messages)

        config_kwargs: dict[str, Any] = {k: v for k, v in GEMINI_GENERATION.items() if v is not None}
        if system_instruction:
            config_kwargs["system_instruction"] = system_instruction
        if tool_schemas:
            declarations = [
                types.FunctionDeclaration(
                    name=schema["name"],
                    description=schema["description"],
                    parameters_json_schema=schema["parameters"],
                )
                for schema in tool_schemas
            ]
            config_kwargs["tools"] = [types.Tool(function_declarations=declarations)]
        config = types.GenerateContentConfig(**config_kwargs)
    except PreflightError:
        raise
    except Exception as exc:
        raise PreflightError(f"could not prepare the Gemini request: {exc}") from exc

    logger.debug("LLM request | model=%s messages=%d tools=%d", model, len(contents), len(tool_schemas))
    # Recorded before sending, so a rate limit or API error still carries it.
    _client_evidence.set(
        {
            "provider": "gemini",
            "sdk": "google-genai",
            "sdk_version": getattr(genai, "__version__", None),
            "max_retries": _gemini_retry_limit(client),
        }
    )
    # The one place a Gemini request leaves from, so every mode is paced and counted the same way.
    try:
        slot, waited = pacing.acquire(pacing.estimate_tokens(messages, tool_schemas))
    except pacing.DailyLimitReached as exc:
        raise QuotaExhausted(str(exc)) from exc
    except pacing.PacingError as exc:
        raise PreflightError(str(exc)) from exc
    _pacing_wait.set(waited)
    try:
        response = client.models.generate_content(model=model, contents=contents, config=config)
    except Exception as exc:
        if getattr(exc, "code", None) == 429:
            quota = _quota_details(getattr(exc, "details", None))
            raise QuotaRejected("Gemini answered 429: a quota limit was reached", quota) from exc
        raise
    used = getattr(getattr(response, "usage_metadata", None), "prompt_token_count", None)
    if type(used) is int:
        try:
            pacing.settle(slot, used)
        except pacing.LedgerError:
            logger.warning("Gemini quota ledger not updated, the estimate stands")

    return _normalise_gemini_response(response, model)


# ---------------------------------------------------------------------------
# Claude (Anthropic Messages API) implementation
# ---------------------------------------------------------------------------
#
# Same story as Gemini: the orchestrator keeps one OpenAI-shaped message list
# and every call rebuilds the provider's own shape from it. For Claude that
# means a separate `system` string, tool calls as `tool_use` blocks, and all
# the tool results for one assistant turn grouped into a single user message
# of `tool_result` blocks (Claude rejects them split across messages).
#
# Claude can put thinking or text blocks ahead of its tool calls, and the API
# wants thinking blocks handed back untouched. The orchestrator's history has
# no slot for those, so the assistant turn's full ordered content (thinking,
# text and tool_use blocks, exactly as Claude sent them) rides along in the
# first tool call's provider_metadata, which the orchestrator already carries
# through untouched. Replay uses that, so block order is never rearranged.

CLAUDE_PROVIDER = "anthropic"


class ClaudeRequestError(PreflightError, ValueError):
    """The conversation history can't be translated into a valid Claude request."""


def _build_claude_tools(tool_schemas: list[dict]) -> list[dict]:
    return [
        {
            "name": schema["name"],
            "description": schema["description"],
            "input_schema": schema["parameters"],
        }
        for schema in tool_schemas
    ]


def _parse_tool_arguments(raw: Any, tool_name: str) -> dict[str, Any]:
    """Arguments from our history are a JSON string; anything else is a bug upstream."""
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ClaudeRequestError(f"Tool call {tool_name!r} in history has malformed JSON arguments") from exc
    if not isinstance(parsed, dict):
        raise ClaudeRequestError(f"Tool call {tool_name!r} in history has arguments that are not a JSON object")
    return parsed


def _replay_recorded_blocks(recorded: list[dict[str, Any]], tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Use the assistant turn exactly as Claude sent it, after checking it still matches the history.

    The recorded tool_use blocks must be the same calls (ids, names and
    arguments) as the history's tool_calls, and the history's arguments must
    still parse. If someone edited the history, replaying stale
    blocks would send Claude a conversation that never happened, so fail.
    """
    recorded_calls = [(b.get("id"), b.get("name"), b.get("input")) for b in recorded if b.get("type") == "tool_use"]
    history_calls = [
        (tc["id"], tc["function"]["name"], _parse_tool_arguments(tc["function"]["arguments"], tc["function"]["name"]))
        for tc in tool_calls
    ]
    if recorded_calls != history_calls:
        raise ClaudeRequestError("Recorded Claude content does not match the tool calls in the history")
    return list(recorded)


def _build_claude_messages(messages: list[dict]) -> tuple[str | None, list[dict[str, Any]]]:
    """Turn our OpenAI-shaped history into (system, Claude messages).

    Raises ClaudeRequestError rather than sending a request Claude would
    reject, so a bad history fails loudly here instead of as a vague 400.
    """
    system_parts: list[str] = []
    out: list[dict[str, Any]] = []
    # tool_use ids from the last assistant turn that still need a result.
    pending_ids: list[str] = []
    result_blocks: list[dict[str, Any]] = []

    def flush_results() -> None:
        nonlocal result_blocks
        if result_blocks:
            out.append({"role": "user", "content": result_blocks})
            result_blocks = []

    for msg in messages:
        role = msg["role"]

        if role == "tool":
            tool_call_id = msg["tool_call_id"]
            if tool_call_id not in pending_ids:
                raise ClaudeRequestError(f"Tool result {tool_call_id!r} has no matching tool call in the history")
            pending_ids.remove(tool_call_id)
            result_blocks.append(
                {"type": "tool_result", "tool_use_id": tool_call_id, "content": msg.get("content") or ""}
            )
            continue

        # Any non-tool message ends the run of tool results.
        if pending_ids:
            raise ClaudeRequestError(f"Tool calls {pending_ids!r} have no results before the next message")
        flush_results()

        if role == "system":
            system_parts.append(msg["content"])
        elif role == "user":
            out.append({"role": "user", "content": msg["content"]})
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            tool_calls = msg.get("tool_calls") or []
            if tool_calls:
                recorded = (tool_calls[0].get("provider_metadata") or {}).get("anthropic_content_blocks")
                if recorded:
                    blocks.extend(_replay_recorded_blocks(recorded, tool_calls))
                else:
                    if msg.get("content"):
                        blocks.append({"type": "text", "text": msg["content"]})
                    for tc in tool_calls:
                        name = tc["function"]["name"]
                        blocks.append(
                            {
                                "type": "tool_use",
                                "id": tc["id"],
                                "name": name,
                                "input": _parse_tool_arguments(tc["function"]["arguments"], name),
                            }
                        )
                pending_ids.extend(tc["id"] for tc in tool_calls)
            else:
                if not (msg.get("content") or "").strip():
                    raise ClaudeRequestError("Assistant message in history is empty")
                blocks.append({"type": "text", "text": msg["content"]})
            out.append({"role": "assistant", "content": blocks})
        else:
            raise ClaudeRequestError(f"Unknown message role {role!r} in history")

    if pending_ids:
        raise ClaudeRequestError(f"Tool calls {pending_ids!r} have no results")
    flush_results()

    return ("\n\n".join(system_parts) if system_parts else None), out


def _claude_usage(usage: Any) -> tuple[int, int, dict[str, Any] | None, bool, bool]:
    """(prompt_tokens, completion_tokens, usage_raw, usage_known, lower_bound) from a Claude usage object.

    Claude reports uncached input, cache writes and cache reads separately.
    prompt_tokens is their sum, so it is comparable with providers that
    count cached tokens as input; usage_raw keeps the split for pricing.

    - usage_known is False when the input or output count is missing: the
      call's usage can't be trusted at all, and callers must record null.
    - lower_bound is True when usage is known but a cache count is missing,
      so prompt_tokens is "at least" that many.
    """
    if usage is None:
        return 0, 0, None, False, False
    raw = usage.model_dump(mode="json") if hasattr(usage, "model_dump") else dict(usage)
    input_tokens = raw.get("input_tokens")
    output_tokens = raw.get("output_tokens")
    cache_write = raw.get("cache_creation_input_tokens")
    cache_read = raw.get("cache_read_input_tokens")
    known = isinstance(input_tokens, int) and isinstance(output_tokens, int)
    lower_bound = known and not (isinstance(cache_write, int) and isinstance(cache_read, int))
    prompt = sum(v for v in (input_tokens, cache_write, cache_read) if isinstance(v, int))
    completion = output_tokens if isinstance(output_tokens, int) else 0
    return prompt, completion, raw, known, lower_bound


def _claude_error_response(
    kind: str, message: str, *, stop_reason: str | None, model: str | None, usage: Any
) -> ProviderResponse:
    prompt, completion, raw, known, lower_bound = _claude_usage(usage)
    return ProviderResponse(
        content=None,
        tool_calls=[],
        finish_reason=stop_reason or "error",
        prompt_tokens=prompt,
        completion_tokens=completion,
        provider=CLAUDE_PROVIDER,
        model=model,
        usage_raw=raw,
        usage_known=known,
        usage_lower_bound=lower_bound,
        error_kind=kind,
        error=message,
    )


def _normalise_claude_response(resp: Any) -> ProviderResponse:
    """Turn a Claude Message into a ProviderResponse, or an explicit error one.

    A response only counts as usable if it ended normally with text (the
    final hypothesis) or with complete tool calls. Refusals, truncation,
    empty output, unknown stop reasons and tool calls with bad arguments are
    surfaced as errors, never passed on as a quiet success.
    """
    stop_reason = resp.stop_reason
    model = getattr(resp, "model", None)
    usage = getattr(resp, "usage", None)

    def fail(kind: str, message: str) -> ProviderResponse:
        return _claude_error_response(kind, message, stop_reason=stop_reason, model=model, usage=usage)

    if stop_reason == "refusal":
        details = getattr(resp, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        explanation = getattr(details, "explanation", None) if details else None
        suffix = f" (category: {category})" if category else ""
        if explanation:
            suffix += f": {explanation}"
        return fail("refusal", f"Claude declined the request{suffix}")
    if stop_reason == "max_tokens":
        return fail("truncated", "Claude's response was cut off at the output token limit")
    if stop_reason == "model_context_window_exceeded":
        return fail("truncated", "Claude's response was cut off by the context window limit")
    if stop_reason not in ("end_turn", "stop_sequence", "tool_use"):
        return fail("unsupported_stop_reason", f"Unsupported Claude stop reason: {stop_reason!r}")

    text_chunks: list[str] = []
    ordered_blocks: list[dict[str, Any]] = []
    tool_calls: list[ToolCallRequest] = []
    for block in resp.content or []:
        if block.type == "tool_use":
            if not block.name or not isinstance(block.id, str) or not block.id:
                return fail("malformed_tool_arguments", "Claude returned a tool call with no name or id")
            if not isinstance(block.input, dict):
                return fail(
                    "malformed_tool_arguments",
                    f"Claude returned non-object arguments for tool {block.name!r}",
                )
            tool_calls.append(ToolCallRequest(id=block.id, name=block.name, arguments=block.input))
        elif block.type == "text" and block.text:
            text_chunks.append(block.text)
        # Every block is kept in order, exactly as sent, so the turn can be
        # replayed unmodified (thinking blocks must be; text and tool_use
        # order is preserved too rather than regrouped).
        ordered_blocks.append(block.model_dump(mode="json", exclude_none=True))

    if stop_reason == "tool_use" and not tool_calls:
        return fail("malformed_tool_arguments", "Claude stopped for tool use but sent no tool call")
    if tool_calls:
        tool_calls[0].provider_metadata = {"anthropic_content_blocks": ordered_blocks}

    # Text that comes with tool calls is intermediate narration, kept in the
    # recorded blocks for replay. It is not an answer: leaving it in content
    # would let the orchestrator persist it as the final hypothesis if the
    # loop ran out of iterations while Claude was still calling tools.
    content = "\n".join(text_chunks) if text_chunks and not tool_calls else None
    if not tool_calls and not (content and content.strip()):
        return fail("empty_response", "Claude returned no text and no tool calls")

    prompt, completion, raw, known, lower_bound = _claude_usage(usage)
    return ProviderResponse(
        content=content,
        tool_calls=tool_calls,
        finish_reason=stop_reason,
        prompt_tokens=prompt,
        completion_tokens=completion,
        provider=CLAUDE_PROVIDER,
        model=model,
        usage_raw=raw,
        usage_known=known,
        usage_lower_bound=lower_bound,
    )


def call_claude(
    messages: list[dict],
    tool_schemas: list[dict],
    *,
    model: str | None = None,
) -> ProviderResponse:
    """Call Claude with tool-calling enabled.

    SDK retries are off (max_retries=0): the benchmark counts every model
    call, so a hidden retry would be an uncounted, unpriced one. Failures
    raise and the orchestrator reports them.
    """
    settings = get_settings()
    # Everything up to the request itself can fail without anything having been sent. Those failures are
    # preflight errors: not a model call, not billed, not counted.
    try:
        import anthropic  # lazy import so a missing key or package never breaks startup

        client = anthropic.Anthropic(
            api_key=settings.anthropic_api_key or None,
            max_retries=0,
            timeout=settings.anthropic_timeout_seconds,
        )
        model = model or settings.anthropic_model

        system, claude_messages = _build_claude_messages(messages)

        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": settings.anthropic_max_output_tokens,
            "messages": claude_messages,
        }
        if system:
            kwargs["system"] = system
        if tool_schemas:
            kwargs["tools"] = _build_claude_tools(tool_schemas)
        if settings.anthropic_effort:
            kwargs["output_config"] = {"effort": settings.anthropic_effort}
    except PreflightError:
        raise
    except Exception as exc:
        raise PreflightError(f"could not prepare the Claude request: {exc}") from exc

    logger.debug("LLM request | model=%s messages=%d tools=%d", model, len(claude_messages), len(tool_schemas))
    _client_evidence.set(
        {
            "provider": "anthropic",
            "sdk": "anthropic",
            "sdk_version": getattr(anthropic, "__version__", None),
            "max_retries": getattr(client, "max_retries", None),
        }
    )
    resp = client.messages.create(**kwargs)
    return _normalise_claude_response(resp)


# ---------------------------------------------------------------------------
# Provider dispatch
# ---------------------------------------------------------------------------


def call_llm(
    messages: list[dict],
    tool_schemas: list[dict],
    *,
    model: str | None = None,
) -> ProviderResponse:
    """Route a single LLM call through whichever provider is configured."""
    settings = get_settings()
    provider = settings.llm_provider.lower()

    if provider == "openai":
        return call_openai(messages, tool_schemas, model=model)
    if provider == "gemini":
        return call_gemini(messages, tool_schemas, model=model)
    if provider == "anthropic":
        return call_claude(messages, tool_schemas, model=model)

    raise ValueError(f"Unknown LLM provider: {provider!r}.  Set LLM_PROVIDER=openai, gemini or anthropic in .env")
