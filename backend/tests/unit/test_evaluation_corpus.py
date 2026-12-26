"""The generic evaluation runbook corpus (backend/evaluation_runbooks/).

The demo runbooks spell out symptom-to-cause "known issues" for the seeded
scenarios. In evaluation mode the model must not be able to retrieve those, so
evaluation reads a generic corpus instead. These tests check the demo is
unchanged, that the generic corpus carries nothing scenario-specific (with the
demo runbooks as the positive control for the detector), and that switching
modes leaves no demo content behind.
"""

import importlib.util
import re
from pathlib import Path

import pytest
from app.config import get_settings
from app.embeddings import FakeEmbeddingProvider
from app.models import RunbookChunk, RunbookDocument
from app.runbooks import (
    EVALUATION_RUNBOOKS_DIR,
    RUNBOOKS_DIR,
    active_runbooks_dir,
    ingest_all_runbooks,
)
from sqlalchemy.orm import Session

SIMULATOR_SCENARIOS = Path(__file__).resolve().parents[3] / "simulated-system" / "app" / "scenarios.py"


def _scenarios() -> dict:
    spec = importlib.util.spec_from_file_location("simulator_scenarios_for_corpus_check", SIMULATOR_SCENARIOS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SCENARIOS


def _needles() -> dict[str, list[str]]:
    """Per scenario, the exact phrases that identify it: log message templates and the deploy message."""
    result: dict[str, list[str]] = {}
    for scenario_id, scenario in _scenarios().items():
        phrases = [message.split("{order_id}")[0].strip(" :,") for message in scenario.error_log_messages]
        if scenario.deploy_message:
            phrases.append(scenario.deploy_message)
        result[scenario_id] = [p.lower() for p in phrases if len(p) >= 12]
    return result


def _text(directory: Path) -> str:
    return "\n".join(path.read_text() for path in sorted(directory.glob("*.md"))).lower()


def _hits(text: str) -> dict[str, list[str]]:
    # Runbooks wrap lines, so a message can be split across them; compare with whitespace collapsed.
    flat = re.sub(r"\s+", " ", text)
    return {sid: [n for n in needles if re.sub(r"\s+", " ", n) in flat] for sid, needles in _needles().items()}


@pytest.fixture
def evaluation_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "evaluation_mode", True)


def test_demo_behaviour_is_unchanged_outside_evaluation_mode(db_session: Session) -> None:
    assert get_settings().evaluation_mode is False
    assert active_runbooks_dir() == RUNBOOKS_DIR

    documents = ingest_all_runbooks(db_session, FakeEmbeddingProvider())

    assert {d.title for d in documents} == {"Checkout Service", "Payments Service", "Inventory Service"}
    assert "Known issues" in "".join(d.content for d in documents)


def test_the_detector_finds_scenario_specific_content_in_the_demo_runbooks() -> None:
    """Positive control: for every existing scenario, the demo runbooks contain at least one of its phrases."""
    hits = _hits(_text(RUNBOOKS_DIR))

    assert hits and all(found for found in hits.values()), {sid: found for sid, found in hits.items() if not found}


def test_the_generic_corpus_has_no_scenario_specific_content() -> None:
    hits = _hits(_text(EVALUATION_RUNBOOKS_DIR))

    assert {sid: found for sid, found in hits.items() if found} == {}


def test_the_generic_corpus_has_no_symptom_to_cause_known_issues() -> None:
    text = _text(EVALUATION_RUNBOOKS_DIR)

    for banned in ("known issues", "root cause", "symptom:", "the fix is", "check deploy history for"):
        assert banned not in text, banned
    # And no section that maps a message to an explanation, in any form.
    assert not re.search(r"^###\s", text, re.MULTILINE)


def test_the_generic_corpus_covers_the_same_services_and_titles_as_the_demo() -> None:
    assert sorted(p.name for p in EVALUATION_RUNBOOKS_DIR.glob("*.md")) == sorted(
        p.name for p in RUNBOOKS_DIR.glob("*.md")
    )


def test_evaluation_mode_ingests_only_the_generic_corpus(db_session: Session, evaluation_mode: None) -> None:
    assert active_runbooks_dir() == EVALUATION_RUNBOOKS_DIR

    documents = ingest_all_runbooks(db_session, FakeEmbeddingProvider())

    assert {d.title for d in documents} == {"Checkout Service", "Payments Service", "Inventory Service"}
    stored = "\n".join(d.content for d in db_session.query(RunbookDocument)).lower()
    assert {sid: found for sid, found in _hits(stored).items() if found} == {}


def test_switching_to_evaluation_mode_replaces_demo_content_and_drops_leftovers(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    ingest_all_runbooks(db_session, FakeEmbeddingProvider())  # demo mode first, as a shared database might have it
    db_session.add(RunbookDocument(title="Some Old Demo Doc", content="Root cause: shipping_method is missing."))
    db_session.commit()
    assert any(found for found in _hits(_all_runbook_text(db_session)).values())

    monkeypatch.setattr(get_settings(), "evaluation_mode", True)
    ingest_all_runbooks(db_session, FakeEmbeddingProvider())

    assert {d.title for d in db_session.query(RunbookDocument)} == {
        "Checkout Service",
        "Payments Service",
        "Inventory Service",
    }
    assert {sid: found for sid, found in _hits(_all_runbook_text(db_session)).items() if found} == {}
    chunk_text = "\n".join(c.content for c in db_session.query(RunbookChunk)).lower()
    assert {sid: found for sid, found in _hits(chunk_text).items() if found} == {}


def _all_runbook_text(db: Session) -> str:
    documents = "\n".join(d.content for d in db.query(RunbookDocument))
    chunks = "\n".join(c.content for c in db.query(RunbookChunk))
    return (documents + "\n" + chunks).lower()


def test_a_missing_generic_corpus_is_an_error_in_evaluation_mode_not_a_silent_fallback(
    db_session: Session, evaluation_mode: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("app.runbooks.EVALUATION_RUNBOOKS_DIR", tmp_path / "does-not-exist")

    with pytest.raises(RuntimeError, match="generic evaluation runbook corpus"):
        ingest_all_runbooks(db_session, FakeEmbeddingProvider())


def test_a_missing_demo_directory_is_still_quietly_empty_outside_evaluation_mode(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("app.runbooks.RUNBOOKS_DIR", tmp_path / "does-not-exist")

    assert ingest_all_runbooks(db_session, FakeEmbeddingProvider()) == []


def test_payment_failures_search_returns_a_section_naming_both_provider_and_credential_causes(
    db_session: Session, evaluation_mode: None
) -> None:
    """Fixed assertion 3 of the conflicting-signals design, checked through the real search."""
    from app.search import search_runbooks

    provider = FakeEmbeddingProvider()
    ingest_all_runbooks(db_session, provider)

    results = search_runbooks(db_session, provider, "payment failures", top_k=5)

    texts = [r.chunk.content.lower() for r in results]
    assert any("provider" in t and ("credential" in t or "configuration" in t) for t in texts)
    # It lists possible sources without tying any symptom to one of them.
    section = next(t for t in texts if "payment failures" in t)
    assert "known issue" not in section and "###" not in section
