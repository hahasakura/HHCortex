"""Run evaluation MySQL tests gated on a real MySQL DSN."""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import secrets

import pytest

from hhcortex import repo
from hhcortex.domain import constants, models


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _dsn() -> str:
    dsn = os.environ.get("AGENTFLOW_TEST_MYSQL_DSN", "").strip()
    if not dsn:
        pytest.skip("AGENTFLOW_TEST_MYSQL_DSN is not set")
    return dsn


async def _open_pair() -> list[repo.MysqlStore]:
    """Two stores share only the database, like two API replicas."""
    stores: list[repo.MysqlStore] = []
    for _ in range(2):
        store = await repo.open_store(_dsn())
        if not store.is_mysql():
            raise AssertionError("run eval acceptance requires the real MySQL dialect")
        stores.append(store)
    return stores


def _live(record: models.RunEvalRecord) -> bool:
    created = record.created_at or _now()
    return dt.datetime.now(dt.UTC).replace(tzinfo=None) - created < dt.timedelta(minutes=1)


async def test_mysql_concurrent_run_eval_starts_keep_one() -> None:
    stores = await _open_pair()
    prefix = "eval-race-" + secrets.token_hex(6)
    try:
        for round_index in range(10):
            run_id = f"{prefix}-{round_index}"
            await stores[0].runs.put_run(
                models.Run(id=run_id, status="succeeded", nodes={})
            )
            try:
                # A row whose process stopped must not block the next start.
                stale = models.RunEvalRecord(
                    id=run_id + "-stale",
                    run_id=run_id,
                    status=constants.RunEvalRunning,
                    created_at=_now() - dt.timedelta(hours=1),
                )
                await stores[0].runs.put_run_eval(stale)
                records = [
                    models.RunEvalRecord(
                        id=f"{run_id}-{index}",
                        run_id=run_id,
                        status=constants.RunEvalRunning,
                        created_at=_now(),
                    )
                    for index in range(8)
                ]
                started = await asyncio.gather(
                    *(
                        stores[index % len(stores)].runs.start_run_eval(
                            record, _live, "interrupted"
                        )
                        for index, record in enumerate(records)
                    )
                )
                assert sum(1 for flag in started if flag) == 1
                rows = await stores[0].runs.list_run_evals(run_id)
                assert len(rows) == 2
                failed = await stores[0].runs.run_eval(stale.id)
                assert failed is not None
                assert failed.status == constants.RunEvalFailed
                assert failed.error == "interrupted"
                assert failed.finished_at is not None
            finally:
                await stores[0].runs.delete_run(run_id)
    finally:
        for store in stores:
            await store.close()