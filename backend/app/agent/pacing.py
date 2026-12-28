"""Keeps Gemini requests inside the free tier's limits, for every mode.

Every request is written to a small ledger file before it is sent, so failed calls and calls cut off by a
crash still count, and the count survives restarts. The daily count starts again at midnight Pacific, as
Google's does. The backend sends the requests and the harness reads what is left, so both must use the same
file. The ledger only knows about requests sent through it, not other use of the same Google project.

The limits are constants on purpose: they are not something to tune per run.
"""

import fcntl
import json
import os
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.config import get_settings

# Google allows 15. A sweep at 15 drew a 429 of unrecorded cause, so 12 is a precaution.
REQUESTS_PER_MINUTE = 12
INPUT_TOKENS_PER_MINUTE = 250_000
REQUESTS_PER_DAY = 500
# A second longer than a minute, so a request does not land on the edge of Google's own window.
WINDOW_SECONDS = 61.0
REQUEST_MARGIN_TOKENS = 1024
ITEM_MARGIN_TOKENS = 64
RESET_ZONE = ZoneInfo("America/Los_Angeles")

now = time.time
sleep = time.sleep


class PacingError(Exception):
    """A request cannot be admitted. Nothing was sent."""


class DailyLimitReached(PacingError):
    pass


class RequestTooLarge(PacingError):
    pass


class LedgerError(PacingError):
    """The ledger cannot be trusted or written, so nothing may be sent."""


def estimate_tokens(messages: list[dict], tool_schemas: list[dict]) -> int:
    """A ceiling on a request's input tokens, used until Gemini reports the real count.

    A token covers at least one byte of text, so one token per byte of the JSON cannot fall short of the
    content, and the margin covers the framing Gemini adds around messages and tool declarations. It is far
    above the real count on purpose: requests still in flight must not add up to more than the limit.
    """
    content = len(json.dumps([messages, tool_schemas], default=str).encode("utf-8"))
    return content + REQUEST_MARGIN_TOKENS + ITEM_MARGIN_TOKENS * (len(messages) + len(tool_schemas))


def ledger_path() -> Path:
    configured = get_settings().gemini_quota_file
    return Path(configured) if configured else Path.home() / ".sentra" / "gemini_quota.json"


def _today() -> str:
    return datetime.fromtimestamp(now(), RESET_ZONE).date().isoformat()


def _load(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"day": _today(), "requests": 0, "recent": []}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        day, requests = state["day"], state["requests"]
        recent = [[float(at), int(tokens), str(slot)] for at, tokens, slot in state["recent"]]
        if type(day) is not str or type(requests) is not int or requests < 0:
            raise ValueError("unexpected contents")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise LedgerError("the Gemini quota ledger is unreadable, so nothing is sent") from exc
    # Only ever forward: a clock set back must not hand the day's requests out again.
    if _today() > day:
        day, requests = _today(), 0
    return {"day": day, "requests": requests, "recent": [r for r in recent if r[0] + WINDOW_SECONDS > now()]}


@contextmanager
def _ledger(*, write: bool) -> Generator[dict[str, Any], None, None]:
    path = ledger_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = os.open(f"{path}.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    except OSError as exc:
        raise LedgerError("the Gemini quota ledger cannot be opened") from exc
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = _load(path)
        yield state
        if write:
            temporary = Path(f"{path}.tmp")
            try:
                with temporary.open("w", encoding="utf-8") as handle:
                    json.dump(state, handle)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, path)
            except OSError as exc:
                raise LedgerError("the Gemini quota ledger cannot be written") from exc
    finally:
        os.close(lock)


def _wait_for(state: dict[str, Any], tokens: int) -> float:
    if state["requests"] >= REQUESTS_PER_DAY:
        raise DailyLimitReached(f"all {REQUESTS_PER_DAY} requests for {state['day']} (Pacific) are used")
    if tokens > INPUT_TOKENS_PER_MINUTE:
        raise RequestTooLarge("the request is estimated to be larger than a whole minute's input token limit")
    held = sorted(state["recent"])
    count, total, wait = len(held), sum(r[1] for r in held), 0.0
    for at, used, _ in held:
        if count < REQUESTS_PER_MINUTE and total + tokens <= INPUT_TOKENS_PER_MINUTE:
            break
        count, total, wait = count - 1, total - used, at + WINDOW_SECONDS - now()
    return max(wait, 0.0)


def seconds_until_slot(tokens: int) -> float:
    """How long a request of this size would have to wait now. Reserves nothing."""
    with _ledger(write=False) as state:
        return _wait_for(state, tokens)


def acquire(tokens: int) -> tuple[str, float]:
    """Waits for room, records the request as sent and returns (slot, seconds waited)."""
    waited = 0.0
    while True:
        with _ledger(write=True) as state:
            wait = _wait_for(state, tokens)
            if not wait:
                slot = uuid.uuid4().hex
                state["requests"] += 1
                state["recent"].append([now(), tokens, slot])
                return slot, waited
        sleep(wait)
        waited += wait


def settle(slot: str, tokens: int) -> None:
    """Replaces a request's estimate with the input tokens Gemini reported."""
    with _ledger(write=True) as state:
        for entry in state["recent"]:
            if entry[2] == slot:
                entry[1] = tokens


def remaining_today() -> int:
    with _ledger(write=False) as state:
        return max(REQUESTS_PER_DAY - state["requests"], 0)
