"""Requests must not be able to lock up the API by exhausting the database pool."""

import asyncio
import time

import httpx
from fastapi import Depends, FastAPI
from pydantic import BaseModel
from sqlalchemy import create_engine, text
from sqlalchemy.pool import QueuePool

from app.db import engine
from app.middleware import MAX_IN_FLIGHT_REQUESTS, RequestLimitMiddleware


class Item(BaseModel):
    value: int


def _get(app, path, count):
    async def run():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=30) as client:
            return await asyncio.gather(*(client.get(path) for _ in range(count)))

    return asyncio.run(run())


def _database_app(tmp_path):
    # Same shape as production: 15 connections and 40 worker threads.
    pool = create_engine(
        f"sqlite:///{tmp_path}/pool.db",
        poolclass=QueuePool,
        pool_size=5,
        max_overflow=10,
        pool_timeout=0.35,
        connect_args={"check_same_thread": False},
    )
    app = FastAPI()

    def get_lazy_session():
        held = []
        try:
            yield lambda: held.append(pool.connect()) or held[0]
        finally:
            for connection in held:
                connection.close()

    @app.get("/item", response_model=Item)
    def item(connect=Depends(get_lazy_session)):
        value = connect().execute(text("SELECT 1")).scalar_one()
        time.sleep(0.05)
        return {"value": value}

    return app


def test_burst_larger_than_the_pool_succeeds(tmp_path):
    app = _database_app(tmp_path)
    app.add_middleware(RequestLimitMiddleware)
    assert {response.status_code for response in _get(app, "/item", 75)} == {200}


def test_waiting_too_long_returns_503_and_frees_the_slot():
    app = FastAPI()

    @app.get("/slow")
    async def slow():
        await asyncio.sleep(0.2)
        return {}

    app.add_middleware(RequestLimitMiddleware, limit=1, max_wait_seconds=0.05)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            first, second = await asyncio.gather(client.get("/slow"), client.get("/slow"))
            return first, second, await client.get("/slow")

    first, second, later = asyncio.run(run())
    assert sorted([first.status_code, second.status_code]) == [200, 503]
    refused = first if first.status_code == 503 else second
    assert refused.headers["retry-after"] == "5"
    assert later.status_code == 200


def test_health_checks_do_not_wait_for_a_slot():
    app = FastAPI()

    @app.get("/health")
    async def health():
        return {}

    app.add_middleware(RequestLimitMiddleware, limit=0, max_wait_seconds=0.01)
    assert _get(app, "/health", 1)[0].status_code == 200


def test_limit_leaves_connections_for_search_slots():
    assert MAX_IN_FLIGHT_REQUESTS + 2 < engine.pool.size() + engine.pool._max_overflow
