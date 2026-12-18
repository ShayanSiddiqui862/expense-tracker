from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

import app.database as database
from app.api import cron, simulator, webhook
from app.config import settings
from app.services import scheduler, whatsapp


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize database and start/stop APScheduler around application lifespan."""
    database.init_db()
    started_scheduler = not settings.is_serverless
    if started_scheduler:
        scheduler.start_scheduler()
    try:
        yield
    finally:
        if started_scheduler:
            scheduler.shutdown_scheduler()
        await whatsapp.close_http_client()


app = FastAPI(
    title="WhatsApp AI Monthly Expense Tracker",
    lifespan=lifespan,
)

app.include_router(webhook.router)
app.include_router(simulator.router)
app.include_router(cron.router)


@app.get("/")
async def root() -> dict[str, str]:
    """Lightweight root status endpoint."""
    return {"status": "ok", "service": "WhatsApp AI Monthly Expense Tracker"}


@app.get("/health")
async def health() -> dict[str, str]:
    """Lightweight liveness check endpoint."""
    return {"status": "ok"}
