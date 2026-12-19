"""Schemas for the evaluator-only artifacts.

Strict on purpose: unknown fields are errors, types are not coerced (so a bool
is not an int and a string is not a number), and lists that must say something
cannot be empty. Nothing in an error message may repeat a value from the file,
because the values are private; see loader.sanitize_errors.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

SERVICES = ("checkout-service", "payments-service", "inventory-service")

KEYS_SCHEMA = "sentra-answer-keys/1"
DECISIONS_SCHEMA = "sentra-development-decisions/1"

_Text = Field(min_length=1, max_length=500)
# A public identifier (a version tag), never free text, so it is safe to show in checks and reports.
_Identifier = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, populate_by_name=False)


def _non_blank(values: list[str]) -> list[str]:
    if any(not value.strip() for value in values):
        raise ValueError("blank entry")
    return values


class Cause(_Strict):
    """A cause and the phrases that count as asserting it (docs/benchmark-method.md sections 2 and 3)."""

    label: str = _Text
    match: list[str] = Field(min_length=1, max_length=50)

    _no_blank = field_validator("match")(_non_blank)


class AnswerKey(_Strict):
    scenario_id: str = _Text
    key_version: int = Field(ge=1)
    rubric_version: str = _Text
    # The version of the fixture this key grades. For a new development scenario it must equal the
    # decisions_version the fixture was built from; later artifact versions are checked against it too.
    fixture_version: str = _Identifier
    true_cause: Cause
    forbidden_causes: list[Cause] = Field(min_length=1, max_length=50)
    # Words that make a hypothesis "the right area, not the cause" (partial credit).
    area_terms: list[str] = Field(min_length=1, max_length=50)
    # Where the fault starts, as opposed to the services that only show symptoms.
    origin_service: Literal["checkout-service", "payments-service", "inventory-service"]
    symptom_services: list[Literal["checkout-service", "payments-service", "inventory-service"]]
    # Phrases for deploys that are unrelated to the cause, so naming one as the cause is a false cause.
    unrelated_deploy_phrases: list[str] = Field(max_length=50)
    rubric_requirements: list[str] = Field(min_length=1, max_length=50)

    _no_blank_area = field_validator("area_terms", "unrelated_deploy_phrases", "rubric_requirements")(_non_blank)


class KeySet(_Strict):
    schema_id: Literal["sentra-answer-keys/1"] = Field(alias="schema")
    keys_version: str = _Text
    rubric_version: str = _Text
    manifest_version: int = Field(ge=1)
    frozen: bool
    keys: list[AnswerKey]


class DevelopmentDecision(_Strict):
    scenario_id: str = _Text
    realised_candidate: Literal["A", "B", "C"]
    # Candidates the human rules out as causes; must not include the realised one.
    forbidden_candidates: list[Literal["A", "B", "C"]]
    # Needed for the two-service scenario: which service the fault starts in.
    origin_service: Literal["checkout-service", "payments-service", "inventory-service"] | None = None
    # Needed where a near-onset deploy or warning may or may not be related.
    deploy_related: bool | None = None
    unrelated_deploys: list[str] = Field(default_factory=list, max_length=50)


class DevelopmentDecisions(_Strict):
    schema_id: Literal["sentra-development-decisions/1"] = Field(alias="schema")
    decisions_version: str = _Identifier
    manifest_version: int = Field(ge=1)
    frozen: bool
    decisions: list[DevelopmentDecision]
