"""One PostgreSQL advisory lock shared by ingestion and evaluation setup.

Ingestion takes it before it fetches anything from the simulator and holds it
through commit or rollback. An evaluation setup (session 4b.2) takes the same
lock and holds it across the simulator reset, the readiness invalidation, the
cleanup and the baseline ingestion. So a fetch can never straddle a reset:
whatever ingestion fetched is committed before the cleanup runs, or is
fetched after it finished.

The lock is a session-level advisory lock on its own dedicated connection, so
it survives any number of transactions on other connections and is not
released by a commit or rollback on them. That is what lets one holder run
several transactions (invalidate, clean up, ingest) under one lock. The
connection is owned by this object, closed on every exit path, and dropped
outright if the unlock fails, because a pooled connection would otherwise
keep the lock.

Not re-entrant across instances: two AdvisoryLock objects in one thread are
two sessions and will wait on each other. Code that already holds the lock
calls the *_locked functions and does not acquire it again.
"""

import logging
import time

from sqlalchemy import Engine, text
from sqlalchemy.engine import Connection

from app.config import get_settings

logger = logging.getLogger(__name__)

# Fixed 64-bit key for the lock. Arbitrary, but must be the same everywhere.
INGESTION_LOCK_KEY = 0x53656E747261


class IngestionBusyError(RuntimeError):
    """The shared lock could not be taken in time. Nothing was fetched or changed."""


class AdvisoryLock:
    def __init__(
        self,
        engine: Engine,
        *,
        key: int = INGESTION_LOCK_KEY,
        timeout_seconds: float | None = None,
        poll_interval_seconds: float = 0.05,
    ) -> None:
        self._engine = engine
        self._key = key
        default_timeout = get_settings().ingestion_lock_timeout_seconds
        self._timeout = timeout_seconds if timeout_seconds is not None else default_timeout
        self._poll = poll_interval_seconds
        self._connection: Connection | None = None

    def __enter__(self) -> "AdvisoryLock":
        connection = self._engine.connect().execution_options(isolation_level="AUTOCOMMIT")
        deadline = time.monotonic() + self._timeout
        try:
            while True:
                if connection.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": self._key}).scalar():
                    break
                if time.monotonic() >= deadline:
                    # The last try-lock answered false, so this connection does
                    # not hold the lock and can safely go back to the pool.
                    connection.close()
                    raise IngestionBusyError(f"could not take the ingestion lock within {self._timeout}s")
                time.sleep(self._poll)
        except IngestionBusyError:
            raise
        except BaseException:
            # Anything else (an interrupt, a dropped connection, a driver
            # error) can strike after the server already granted the lock but
            # before we saw the answer. We can't tell, so throw the physical
            # connection away: the server then drops any session lock with it.
            connection.invalidate()
            connection.close()
            raise
        self._connection = connection
        return self

    def __exit__(self, *exc_info: object) -> None:
        connection, self._connection = self._connection, None
        if connection is None:
            return
        try:
            released = connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": self._key}).scalar()
            if not released:
                logger.error("advisory lock %s was not held at release", self._key)
        except BaseException:
            # Could not confirm the unlock. Throw the physical connection away so
            # the server drops the session lock with it.
            connection.invalidate()
            raise
        finally:
            connection.close()

    @property
    def held(self) -> bool:
        return self._connection is not None


def engine_of(bind: object) -> Engine:
    """The Engine behind a Session's bind, which is a Connection in tests."""
    return getattr(bind, "engine", bind)  # type: ignore[return-value]
