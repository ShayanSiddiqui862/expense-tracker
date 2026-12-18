from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

import app.database as database
from app.api import simulator, webhook
from app.services import scheduler, whatsapp


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize database and start/stop APScheduler around application lifespan."""
    database.init_db()
    scheduler.start_scheduler()
    try:
        yield
    finally:
        scheduler.shutdown_scheduler()
        await whatsapp.close_http_client()


app = FastAPI(
    title="WhatsApp AI Monthly Expense Tracker",
    lifespan=lifespan,
)

app.include_router(webhook.router)
app.include_router(simulator.router)


@app.get("/health")
async def health() -> dict[str, str]:
    """Lightweight liveness check endpoint."""
    return {"status": "ok"}
