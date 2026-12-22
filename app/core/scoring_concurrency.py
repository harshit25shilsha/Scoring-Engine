import asyncio
from weakref import WeakKeyDictionary

from app.config import settings

_semaphores: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)


def scoring_job_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _semaphores.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(settings.MAX_CONCURRENT_SCORING_JOBS)
        _semaphores[loop] = semaphore
    return semaphore
