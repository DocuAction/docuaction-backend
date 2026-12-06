"""One OS process acting as one application worker for the shared USPS budget.

Run by tests/test_usps_shared_quota_db_2026_12_05.py, never collected by pytest
(the name does not start with `test_`). It builds its OWN engine and connection
pool from DATABASE_URL, waits until an agreed wall-clock instant so that every
process starts together, makes `attempts` concurrent `acquire()` calls on the
real PostgreSQL limiter, and prints one JSON line of counts.

It makes no network call other than to the database. It never calls USPS.

    python tests/usps_quota_process_worker.py <product> <limit> <attempts> <start_epoch>
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


async def main(product: str, limit: int, attempts: int, start_at: float) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core.database import _normalize_url
    from app.tefca_registry.usps_quota import PostgresQuotaLimiter, PostgresQuotaStore

    engine = create_async_engine(_normalize_url(os.environ["DATABASE_URL"]),
                                 pool_size=3, max_overflow=attempts)
    async with engine.connect():                  # the pool is warm before the start line
        pass
    limiter = PostgresQuotaLimiter(
        product, limit, timeout_s=30.0,
        store=PostgresQuotaStore(engine_factory=lambda: engine, statement_timeout_s=20.0))
    await asyncio.sleep(max(0.0, start_at - time.time()))
    decisions = await asyncio.gather(*[limiter.acquire() for _ in range(attempts)])
    await engine.dispose()
    counts: dict = {}
    for decision in decisions:
        counts[decision.state] = counts.get(decision.state, 0) + 1
    print(json.dumps({"pid": os.getpid(), "counts": counts}))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), float(sys.argv[4])))
