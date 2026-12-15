import asyncio
import inspect
import uuid
from collections.abc import Awaitable, Callable
from typing import TypeVar

from redis.exceptions import RedisError

from app.config import settings
from app.config.logging import logger
from app.core.redis_client import redis_client

T = TypeVar("T")

_RENEW_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("pexpire", KEYS[1], ARGV[2])
end
return 0
"""

_RELEASE_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""


class ExecutionLockBusy(Exception):
    """Raised when another workflow currently holds the execution lock."""


class ExecutionLockUnavailable(Exception):
    """Raised when Redis cannot provide execution-lock coordination."""


class ExecutionLockLost(Exception):
    """Raised when the workflow no longer owns its execution lock."""


async def _renew_lock(key: str, token: str, ttl_ms: int) -> None:
    interval = ttl_ms / 3000
    while True:
        await asyncio.sleep(interval)
        try:
            renewed = await redis_client.eval(_RENEW_SCRIPT, 1, key, token, ttl_ms)
        except RedisError as exc:
            raise ExecutionLockLost("Redis failed while renewing the workflow lock") from exc
        if not renewed:
            raise ExecutionLockLost("Workflow lock ownership was lost")


async def run_with_execution_lock(
    operation: Callable[[], Awaitable[T] | T],
    *,
    lock_name: str = "workflow_execution",
) -> T:
    key = f"execution_lock:{lock_name}"
    token = str(uuid.uuid4())
    ttl_ms = max(settings.RESCORE_LOCK_TTL_SECONDS, 30) * 1000

    try:
        acquired = await redis_client.set(key, token, nx=True, px=ttl_ms)
    except RedisError as exc:
        raise ExecutionLockUnavailable("Redis is unavailable for workflow coordination") from exc

    if not acquired:
        raise ExecutionLockBusy(f"Workflow lock '{lock_name}' is already held")

    operation_task = asyncio.create_task(_invoke(operation))
    renewal_task = asyncio.create_task(_renew_lock(key, token, ttl_ms))

    try:
        done, _ = await asyncio.wait(
            (operation_task, renewal_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if renewal_task in done:
            try:
                await renewal_task
            except Exception:
                operation_task.cancel()
                await asyncio.gather(operation_task, return_exceptions=True)
                raise
        return await operation_task
    finally:
        if not operation_task.done():
            operation_task.cancel()
            await asyncio.gather(operation_task, return_exceptions=True)
        renewal_task.cancel()
        await asyncio.gather(renewal_task, return_exceptions=True)
        try:
            await redis_client.eval(_RELEASE_SCRIPT, 1, key, token)
        except RedisError:
            logger.exception("[execution-lock] failed to release workflow lock; it will expire")


async def _invoke(operation: Callable[[], Awaitable[T] | T]) -> T:
    result = operation()
    if inspect.isawaitable(result):
        return await result
    return result
