import pytest
from redis.exceptions import RedisError
import asyncio

from app.core import execution_lock
from app.core.execution_lock import (
    ExecutionLockBusy,
    ExecutionLockUnavailable,
    run_with_execution_lock,
)


class FakeRedis:
    def __init__(self):
        self.value = None

    async def set(self, key, value, *, nx, px):
        if nx and self.value is not None:
            return None
        self.value = value
        return True

    async def eval(self, script, key_count, key, token, *args):
        if self.value != token:
            return 0
        if "pexpire" in script:
            return 1
        self.value = None
        return 1


@pytest.mark.asyncio
async def test_execution_lock_runs_operation_and_releases_owned_lock(monkeypatch):
    fake_redis = FakeRedis()
    monkeypatch.setattr(execution_lock, "redis_client", fake_redis)

    result = await run_with_execution_lock(lambda: _return_value("done"))

    assert result == "done"
    assert fake_redis.value is None


@pytest.mark.asyncio
async def test_execution_lock_does_not_run_when_already_held(monkeypatch):
    fake_redis = FakeRedis()
    fake_redis.value = "other-owner"
    monkeypatch.setattr(execution_lock, "redis_client", fake_redis)
    invoked = False

    async def operation():
        nonlocal invoked
        invoked = True

    with pytest.raises(ExecutionLockBusy):
        await run_with_execution_lock(operation)

    assert not invoked
    assert fake_redis.value == "other-owner"


@pytest.mark.asyncio
async def test_execution_lock_fails_closed_when_redis_is_unavailable(monkeypatch):
    class UnavailableRedis:
        async def set(self, *args, **kwargs):
            raise RedisError("offline")

    monkeypatch.setattr(execution_lock, "redis_client", UnavailableRedis())

    with pytest.raises(ExecutionLockUnavailable):
        await run_with_execution_lock(lambda: _return_value("must not run"))


@pytest.mark.asyncio
async def test_cancelled_operation_is_stopped_before_lock_release(monkeypatch):
    fake_redis = FakeRedis()
    monkeypatch.setattr(execution_lock, "redis_client", fake_redis)
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def operation():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    task = asyncio.create_task(run_with_execution_lock(operation))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert stopped.is_set()
    assert fake_redis.value is None


async def _return_value(value):
    return value
