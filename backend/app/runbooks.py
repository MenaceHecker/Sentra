from pathlib import Path

from sqlalchemy.orm import Session

from app.config import get_settings
from app.embeddings import EmbeddingProvider
from app.models import RunbookChunk, RunbookDocument

RUNBOOKS_DIR = Path(__file__).resolve().parent.parent / "runbooks"
# The demo runbooks spell out known issues, symptom by symptom and cause by
# cause, for the seeded scenarios. In evaluation mode that would hand the
# model the diagnosis, so evaluation reads this generic corpus instead: the
# same services, dependencies, normal ranges and a triage approach, with no
# scenario-specific known issues. It is one corpus for every scenario and
# every mode, so it cannot favour any of them.
EVALUATION_RUNBOOKS_DIR = Path(__file__).resolve().parent.parent / "evaluation_runbooks"
CHUNK_SIZE_LINES = 20


def chunk_markdown(content: str, chunk_size: int = CHUNK_SIZE_LINES) -> list[tuple[int, int, str]]:
    """Splits markdown into fixed-size, non-overlapping line windows.
    Returns a list of (start_line, end_line), both 1-indexed and inclusive,
    alongside the chunk's text. Simple on purpose: a real system might chunk
    on headings instead, but line ranges are what the citation format in
    the spec expects (LINES: 12-40), so this keeps that honest."""
    lines = content.splitlines()
    chunks: list[tuple[int, int, str]] = []

    for start in range(0, len(lines), chunk_size):
        end = min(start + chunk_size, len(lines))
        chunk_lines = lines[start:end]
        if not any(line.strip() for line in chunk_lines):
            continue  # skip chunks that are only blank lines
        chunks.append((start + 1, end, "\n".join(chunk_lines)))

    return chunks


def _title_from_filename(path: Path) -> str:
    return path.stem.replace("-", " ").replace("_", " ").title()


def ingest_runbook_file(db: Session, embedding_provider: EmbeddingProvider, path: Path) -> RunbookDocument:
    title = _title_from_filename(path)
    content = path.read_text()

    existing = db.query(RunbookDocument).filter(RunbookDocument.title == title).first()
    if existing is not None and existing.content == content:
        return existing  # nothing changed, don't re-chunk or re-embed

    if existing is not None:
        db.query(RunbookChunk).filter(RunbookChunk.document_id == existing.id).delete()
        existing.content = content
        document = existing
    else:
        document = RunbookDocument(title=title, content=content)
        db.add(document)
        db.flush()  # need document.id before creating chunks

    for index, (start_line, end_line, chunk_text) in enumerate(chunk_markdown(content)):
        db.add(
            RunbookChunk(
                document_id=document.id,
                chunk_index=index,
                start_line=start_line,
                end_line=end_line,
                content=chunk_text,
                embedding=embedding_provider.embed(chunk_text),
            )
        )

    db.commit()
    return document


def active_runbooks_dir() -> Path:
    """The demo runbooks normally, the generic evaluation corpus in evaluation mode."""
    return EVALUATION_RUNBOOKS_DIR if get_settings().evaluation_mode else RUNBOOKS_DIR


def ingest_all_runbooks(db: Session, embedding_provider: EmbeddingProvider) -> list[RunbookDocument]:
    evaluation = get_settings().evaluation_mode
    directory = active_runbooks_dir()
    if not directory.exists():
        if evaluation:
            # Falling back to nothing would leave whatever runbooks the
            # database already has, which may be the scenario-specific ones.
            raise RuntimeError("evaluation mode needs the generic evaluation runbook corpus, and it is missing")
        return []

    documents = [ingest_runbook_file(db, embedding_provider, path) for path in sorted(directory.glob("*.md"))]

    if evaluation:
        # A dedicated evaluation database should hold only the generic corpus.
        # Drop any other runbook left behind, such as one ingested earlier
        # from the demo directory under a different title.
        keep = {document.title for document in documents}
        for stale in db.query(RunbookDocument).filter(RunbookDocument.title.notin_(keep)).all():
            db.query(RunbookChunk).filter(RunbookChunk.document_id == stale.id).delete()
            db.delete(stale)
        db.commit()

    return documents
