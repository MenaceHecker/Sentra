import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import get_settings
from app.generator import tick
from app.routers import deploys, eval_setup, logs, metrics, scenarios, services
from app.seed import seed_deploy_history
from app.state import store

settings = get_settings()


async def _tick_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        # tick() takes the store lock, which an evaluation setup can hold, so
        # run it in a worker thread: waiting on that lock must never block the
        # event loop and every request handler with it.
        await asyncio.to_thread(tick, store)
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.tick_interval_seconds)
        except TimeoutError:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    seed_deploy_history(store)
    tick(store)  # so the API has data to serve immediately, not just after the first interval
    stop = asyncio.Event()
    task = asyncio.create_task(_tick_loop(stop))
    try:
        yield
    finally:
        # Stop the loop by flag, not by cancelling it: cancelling would leave a
        # tick that is already running in its worker thread, free to touch the
        # store after shutdown. Setting the flag lets that tick finish first.
        # In a finally so an exception thrown through the lifespan still stops
        # the loop.
        stop.set()
        await task


app = FastAPI(
    title="Sentra Simulated System",
    version="0.1.0",
    description="A small demo microservice stack that emits logs, metrics, and deploy "
    "history for Sentra to investigate. Not a real system, purely for the demo.",
    lifespan=lifespan,
)

app.include_router(services.router)
app.include_router(logs.router)
app.include_router(metrics.router)
app.include_router(deploys.router)
app.include_router(scenarios.router)
app.include_router(eval_setup.router)


@app.get("/health")
def health() -> dict:
    """Liveness check: process is up."""
    return {"status": "ok"}
