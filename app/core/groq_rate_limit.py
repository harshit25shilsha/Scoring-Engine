import time
from uuid import uuid4

from redis import Redis
from redis.exceptions import RedisError

from app.config import settings
from app.config.logging import logger

# Sync client: GroqClient.extract_json() runs in worker threads.
_sync_redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
_ACQUIRE_SLOT_SCRIPT = """
local redis_time = redis.call('TIME')
local now_ms = tonumber(redis_time[1]) * 1000
    + math.floor(tonumber(redis_time[2]) / 1000)
local window_ms = 60000
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now_ms - window_ms)
local count = redis.call('ZCARD', KEYS[1])
if count < tonumber(ARGV[1]) then
    redis.call('ZADD', KEYS[1], now_ms, ARGV[2])
    redis.call('EXPIRE', KEYS[1], 120)
    return {1, 0}
end
local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
return {0, math.max(1, tonumber(oldest[2]) + window_ms - now_ms)}
"""


def wait_for_groq_slot() -> None:
    """Block until Redis grants a slot in the shared rolling one-minute window."""
    limit = settings.GROQ_MAX_REQUESTS_PER_MINUTE
    if limit <= 0:
        return
    key = "groq_requests:rolling_window"
    member = uuid4().hex
    while True:
        try:
            allowed, wait_ms = _sync_redis.eval(
                _ACQUIRE_SLOT_SCRIPT, 1, key, limit, member
            )
        except RedisError as e:
            logger.error(f"[groq-rate-limit] unavailable, not enforcing: {e}")
            return
        if int(allowed):
            return
        time.sleep(max(int(wait_ms), 1) / 1000 + 0.01)