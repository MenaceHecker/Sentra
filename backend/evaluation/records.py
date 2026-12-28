"""Durable, append-only attempt records, kept outside the repository.

One JSON object per line in a file the sweep creates exclusively and never rewrites. Each line is
flushed and synced before the harness moves on, so a crash loses at most the line being written, and
a sweep that never wrote its `sweep_finished` line is visibly incomplete. Nothing is ever replaced:
a rerun is a new attempt in a new file that names the attempt it follows.

The directory must be absolute, existing, resolved outside this repository, so held-back material and
model outputs never land in a tracked folder.
"""

import errno
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
ENV_VAR = "SENTRA_RUN_RECORDS_DIR"
# The form of a version declared at launch. Collection refuses anything else, and the scorer never verifies it.
VERSION_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class RecordError(Exception):
    """The records location is not acceptable or a record could not be written."""


def resolve_records_dir(raw: str | os.PathLike[str] | None = None) -> Path:
    raw = raw or os.environ.get(ENV_VAR)
    if not raw:
        raise RecordError(f"no records directory configured (set {ENV_VAR} or pass one); there is no default")
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise RecordError("the records directory must be an absolute path")
    resolved: Path | None = None
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        pass
    if resolved is None:
        raise RecordError("the records directory does not exist or cannot be resolved")
    if resolved.is_relative_to(REPO_ROOT):
        raise RecordError("the records directory resolves to a location inside the repository; it must be outside")
    if not resolved.is_dir():
        raise RecordError("the records path is not a directory")
    return resolved


class RecordWriter:
    """Appends records to one sweep file. Creating it fails if the file exists."""

    def __init__(self, directory: Path, sweep_id: str | None = None) -> None:
        self.sweep_id = sweep_id or uuid.uuid4().hex
        self.path = directory / f"sweep-{self.sweep_id}.jsonl"
        self._seq = 0
        try:
            self._fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            raise RecordError(f"could not create the sweep record file: {exc.strerror}") from None

    def append(self, record_type: str, payload: dict[str, Any]) -> None:
        self._seq += 1
        line = {"seq": self._seq, "type": record_type, "sweep_id": self.sweep_id, "at": time.time(), **payload}
        data = (json.dumps(line, sort_keys=True, default=str, allow_nan=False) + "\n").encode("utf-8")
        try:
            view = memoryview(data)
            while view:  # a short write is finished, never acknowledged half-done
                written = os.write(self._fd, view)
                if written <= 0:
                    raise OSError(errno.EIO, "no progress writing a record")
                view = view[written:]
            os.fsync(self._fd)
        except OSError as exc:
            raise RecordError(f"could not write a record: {exc.strerror}") from None

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1


def read_records(path: Path) -> list[dict[str, Any]]:
    """Every record of a sweep file, as `parse_records` reads its bytes."""
    return parse_records(path.read_bytes())


def parse_records(data: bytes) -> list[dict[str, Any]]:
    """Every record in the bytes of a sweep file, so a caller can hash exactly what was parsed. Only an
    incomplete last record (a crash mid-write: no newline, or cut inside a character or the JSON) is skipped.
    Anything wrong before the last line is corruption and raises, so a lost failure is never silent."""
    chunks = data.split(b"\n")
    last = len(chunks) - 1
    records: list[dict[str, Any]] = []
    for number, chunk in enumerate(chunks):
        if number == last and chunk == b"":
            break  # the file ends with a newline
        record: Any = None
        try:
            record = json.loads(chunk.decode("utf-8"))
        except (ValueError, RecursionError):
            pass
        if isinstance(record, dict) and number < last:
            records.append(record)
        elif isinstance(record, dict) and number == last:
            records.append(record)  # complete content, only the newline was lost
        elif number == last:
            break  # a torn final record
        else:
            raise RecordError(f"record {number + 1} is corrupt; the file cannot be trusted")
    return records


def all_configured_as(records: list[dict[str, Any]], config: Any) -> bool:
    """Whether the sweep and every attempt in it were recorded under exactly this configuration. A record
    without one never matches, not even another record without one."""
    if not isinstance(config, dict) or not config:
        return False
    return all(r.get("config") == config for r in records if r.get("type") in ("sweep_started", "attempt_started"))


def failed_attempts(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attempts in a sweep's records that did not complete and have no completed rerun yet in the same records."""
    started = {r["attempt_id"]: r for r in records if r["type"] == "attempt_started"}
    finished = {r["attempt_id"]: r for r in records if r["type"] == "attempt_finished"}
    failed = []
    for attempt_id, start in started.items():
        end = finished.get(attempt_id)
        if end is None or end["status"] != "completed":
            failed.append(
                {
                    "attempt_id": attempt_id,
                    "scenario_id": start["scenario_id"],
                    "repeat": start["repeat"],
                    "status": end["status"] if end else "no_finish_record",
                }
            )
    return failed


def unfinished_slots(records: list[dict[str, Any]]) -> list[tuple[str, int, dict[str, str] | None]]:
    """The planned attempts of a sweep that still have no result: those never started, stopped by quota, or
    cut off before finishing. Each is (scenario, repeat, the attempt it would be a rerun of). Attempts that
    finished any other way, failures included, have their result and are not run again."""
    sweep = next((r for r in records if r["type"] == "sweep_started"), None)
    if sweep is None:
        raise RecordError("the records hold no sweep to resume")
    finished = {r["attempt_id"]: r for r in records if r["type"] == "attempt_finished"}
    started = {(r["scenario_id"], r["repeat"]): r["attempt_id"] for r in records if r["type"] == "attempt_started"}
    pending = []
    for item in sweep["plan"]:
        slot = (item["scenario_id"], item["repeat"])
        attempt_id = started.get(slot)
        end = finished.get(attempt_id) if attempt_id else None
        if end is not None and end["status"] != "quota_failed":
            continue
        link = {"sweep_id": sweep["sweep_id"], "attempt_id": attempt_id} if attempt_id else item.get("rerun_of")
        pending.append((*slot, link))
    return pending


def resumed_by(directories: set[Path], sweep_id: str) -> str | None:
    """The sweep that already resumed this one, if any. Resuming it again would run the same slots twice."""
    for directory in directories:
        for path in sorted(directory.glob("sweep-*.jsonl")):
            for record in read_records(path):
                if record.get("type") == "sweep_started" and record.get("resumed_from") == sweep_id:
                    return record["sweep_id"]
    return None
