"""Drive the real FastAPI app (routes + auth + dependencies) on ONE event loop, against a ``World``.

No thread, no real server: ``httpx.ASGITransport`` calls the ASGI app in-process, so the interleavings with the sync
tasks are decided by the test (gates, ``spin``), not by timing. The Gmail side is always the ``FakeGmail`` transport.
"""
import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy.orm import Session

from app.api.deps import set_gmail_sync_service
from app.core.database import get_db
from app.main import app

from .sync_helpers import World

TOKEN = "test-api-token-" + "a1b2c3d4" * 4  # same fake token as tests/conftest.py
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BASE = "/api/v1/gmail/sync"


@contextmanager
def installed(world: World, application: FastAPI = app) -> Iterator[None]:
    def override_get_db() -> Iterator[Session]:
        session = world.factory()
        try:
            yield session
        finally:
            session.close()

    application.dependency_overrides[get_db] = override_get_db
    set_gmail_sync_service(world.service)  # the lifespan and the requests share this very instance
    try:
        yield
    finally:
        application.dependency_overrides.pop(get_db, None)
        set_gmail_sync_service(None)


@asynccontextmanager
async def api_client(world: World, *, auth: bool = True, application: FastAPI = app) -> AsyncIterator[httpx.AsyncClient]:
    with installed(world, application):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://localhost:8000", headers=AUTH if auth else {}
        ) as client:
            yield client


async def spin(n: int = 8) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


async def post(client: httpx.AsyncClient, body: Any = None) -> httpx.Response:
    return await client.post(BASE, json=body) if body is not None else await client.post(BASE)


async def poll_until_done(client: httpx.AsyncClient, run_id: str, *, limit: int = 200) -> dict[str, Any]:
    for _ in range(limit):
        data = (await client.get(f"{BASE}/runs/{run_id}")).json()
        if data["status"] in ("completed", "failed", "partial"):
            return data
        await asyncio.sleep(0)
    raise AssertionError("the run never finished")
